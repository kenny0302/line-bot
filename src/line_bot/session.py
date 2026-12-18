"""平台無關的一輪處理：權限、在工作執行緒跑 Bot、串流段落、依 Reply 收回訊息。

各平台（Discord、Telegram）只提供 Platform：怎麼送、怎麼刪、怎麼顯示「正在輸入」、誰在名單內。
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol

from .bot import (
    MAX_VOICE_BYTES,
    MAX_VOICE_SECONDS,
    Bot,
    Job,
    Kind,
    Player,
    Reply,
    Unheard,
)
from .media import Media
from .story import Beat
from .turn import Turn
from .turn_queue import TurnQueue

log = logging.getLogger(__name__)

# 語音訊息的 content type → 轉文字服務的格式名稱。Telegram 與 Discord 的語音訊息都是 ogg
AUDIO_FORMATS = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/webm": "webm"}


def audio_format(content_type: str | None) -> str:
    return AUDIO_FORMATS.get((content_type or "").split(";")[0].strip(), "ogg")


def check_voice(seconds: float | None, size: int | None) -> None:
    """平台給的長度與檔案大小（不知道就是 None）；超過時丟 Unheard，不用下載。"""
    if (seconds or 0) > MAX_VOICE_SECONDS:
        raise Unheard(f"語音太長了，最長 {MAX_VOICE_SECONDS} 秒")
    if (size or 0) > MAX_VOICE_BYTES:
        raise Unheard(f"語音檔太大了，最大 {MAX_VOICE_BYTES // 1_000_000}MB")


class Platform[Place](Protocol):
    """place 是平台上的一個聊天位置（Discord 頻道、Telegram 聊天加 topic）。"""

    name: str

    def chat_id(self, place: Place) -> str: ...

    def is_private(self, place: Place) -> bool: ...

    def permitted(self, place: Place, player: Player) -> bool: ...

    async def send(self, place: Place, beats: list[Beat], sent: list[Any] | None = None) -> None:
        """依序送出；每送出一則就把之後可以交給 delete 的訊息參照加進 sent，中途失敗時已送出的也在裡面。"""
        ...

    async def send_media(self, place: Place, media: Media, sent: list[Any]) -> None:
        """送出圖片或語音，並把訊息參照加進 sent；送不出去就丟例外。"""
        ...

    async def delete(self, place: Place, sent: list[Any]) -> None:
        """收回訊息；刪不掉時記錄下來，不往外丟例外。"""
        ...

    def typing(self, place: Place) -> AbstractAsyncContextManager: ...


# 記住最近幾輪在畫面上的訊息
SHOWN_TURNS = 200


@dataclass(eq=False)
class _Shown:
    """一輪在畫面上的訊息。said 是玩家那句，平台沒有給就是 None。"""

    turn: Turn
    said: Any | None
    reply: list[Any] = field(default_factory=list)
    # 語音訊息轉成的文字，顯示給玩家確認；收回這一輪時一起收回
    heard: list[Any] = field(default_factory=list)
    withdrawn: bool = False
    # 被 /retry 的新回覆取代了：bot 送出的都要收回，玩家那句留著
    replaced: bool = False


class ChannelSession[Place]:
    def __init__(self, bot: Bot, platform: Platform[Place]):
        self.bot = bot
        self.platform = platform
        # 最近各輪的訊息，/retry 與 /undo 用來收回。只存在記憶體，重啟後就不收回舊訊息。
        # 同一輪 /retry 過會有好幾筆，turn.id 相同
        self._shown: deque[_Shown] = deque(maxlen=SHOWN_TURNS)
        self._queue = TurnQueue()

    async def admit(self, place: Place, player: Player) -> bool:
        """所有入口都先過這裡。不在名單內時私訊回覆對方的 ID，方便本人加進名單；群組裡不出聲。"""
        if self.platform.permitted(place, player):
            return True
        log.info("%s: 拒絕不在名單內的使用者 id=%s", self.platform.name, player.id)
        if self.platform.is_private(place):
            try:
                await self.platform.send(place, [Beat(None, f"這個 bot 只開放給指定的使用者。\n你的 ID：{player.id}")])
            except Exception:
                log.warning("%s refuse failed", self.platform.name, exc_info=True)
        return False

    async def handle(self, place: Place, text: str, player: Player, said: Any | None = None) -> None:
        """處理玩家的一則訊息。said 是那則訊息的參照，收回這一輪時會交給 Platform.delete。"""
        await self._take(place, text, player, said)

    async def hear(
        self, place: Place, record: Callable[[], Awaitable[tuple[bytes, str]]], player: Player, said: Any | None = None
    ) -> None:
        """處理玩家的語音訊息：先排好位置，再轉成文字並顯示聽到的內容，之後和打字一樣。

        record 下載語音，回傳（音檔, audio_format 的格式名稱）；不能用時丟 Unheard。
        """
        await self._take(place, record, player, said)

    async def _take(
        self, place: Place, said_as: str | Callable[[], Awaitable[tuple[bytes, str]]], player: Player, said: Any | None
    ) -> None:
        if not await self.admit(place, player):
            return
        cid = self.platform.chat_id(place)
        loop = asyncio.get_running_loop()
        shown = _Shown(Turn(), said)
        self._shown.append(shown)

        def emit(beats: list[Beat]) -> None:
            # 在工作執行緒裡呼叫：排進 event loop 並等它送完，維持段落順序
            asyncio.run_coroutine_threadsafe(self.platform.send(place, beats, shown.reply), loop).result()

        try:
            if isinstance(said_as, str):
                job = self.bot.receive(said_as, cid, emit, player, shown.turn)
            else:
                job = None
                self.bot.start_hearing(cid, shown.turn)
            # 先排好位置再顯示「正在輸入」與轉文字：都要連網，快慢不一，後到的訊息會插隊
            with self._queue.enter(cid, job.waits if job else True) as run:
                async with self.platform.typing(place):
                    if job is None:
                        job = await self._listen(place, shown, said_as, emit, player)
                    reply = await run(job.run)
                    if reply.rest:
                        reply = await self._queue.make(reply.rest)
            match reply.kind:
                case Kind.CANCELLED:
                    await self._withdraw(place, shown)
                case Kind.FAILED:
                    # 這輪沒有記錄：串流中已送出的半截段落也收回，畫面才和故事一致
                    half, shown.reply = shown.reply, []
                    if not reply.turn:
                        self._drop(shown)
                    await self.platform.delete(place, half)
                    await self.platform.send(place, reply.beats, shown.reply)
                case Kind.NOTICE:
                    self._drop(shown)
                    await self.platform.send(place, reply.beats)
                case Kind.UNDONE:
                    self._drop(shown)
                    await self._withdraw_turn(place, reply.turn)
                    await self.platform.send(place, reply.beats)
                case Kind.STORY | Kind.RETRY | Kind.MEDIA:
                    await self._finish(place, shown, reply)
        except Unheard as e:
            self._drop(shown)
            self.bot.give_up(cid, shown.turn)
            await self._tell(place, f"（{e}）")
        except Exception:
            log.exception("%s handle failed", self.platform.name)
            self.bot.give_up(cid, shown.turn)

    async def _listen(
        self,
        place: Place,
        shown: _Shown,
        record: Callable[[], Awaitable[tuple[bytes, str]]],
        emit: Callable[[list[Beat]], None],
        player: Player,
    ) -> Job:
        """下載並轉成文字（不用等輪到）；回傳的 Job 輪到時先顯示聽到的內容，再和打字一樣回覆。"""
        cid, turn = self.platform.chat_id(place), shown.turn
        audio, kind = await record()
        if turn.cancelled:
            # 轉文字期間被 /undo 或刪除訊息收回了
            self.bot.give_up(cid, turn)
            return Job(lambda: Reply([], Kind.CANCELLED), waits=False)
        text = await self._queue.listen(lambda: self.bot.hear(cid, audio, kind))
        job = self.bot.spoken(text, cid, emit, player, turn)
        loop = asyncio.get_running_loop()

        def run() -> Reply:
            if not turn.cancelled:
                # 只是讓玩家確認，送不出去也照樣回覆
                show = self.platform.send(place, [Beat(None, f"🎤 {text}")], shown.heard)
                try:
                    asyncio.run_coroutine_threadsafe(show, loop).result()
                except Exception:
                    log.warning("%s show heard failed", self.platform.name, exc_info=True)
            return job.run()

        return Job(run)

    async def _tell(self, place: Place, text: str) -> None:
        try:
            await self.platform.send(place, [Beat(None, text)])
        except Exception:
            log.warning("%s notice failed", self.platform.name, exc_info=True)

    async def in_turn[D, T](self, place: Place, load: Callable[[], Awaitable[D]], work: Callable[[D], T]) -> T:
        """先排好位置再 load（例如下載附圖），等這個聊天前面的話都做完才執行 work。"""
        with self._queue.enter(self.platform.chat_id(place)) as run:
            data = await load()
            return await run(lambda: work(data))

    async def said_deleted(self, place: Place, said: Any) -> None:
        """玩家在平台上刪掉自己的訊息：它是最近的一輪就一併收回，不是就不動。"""
        shown = next((s for s in self._shown if s.said is not None and s.said == said), None)
        if not shown:
            return
        shown.said = None
        cid = self.platform.chat_id(place)
        try:
            job = self.bot.withdraw(cid, shown.turn)
            with self._queue.enter(cid, job.waits) as run:
                reply = await run(job.run)
            if reply.kind is Kind.UNDONE:
                await self._withdraw_turn(place, reply.turn)
        except Exception:
            log.exception("%s undo failed", self.platform.name)

    async def _finish(self, place: Place, shown: _Shown, reply: Reply) -> None:
        """這輪已經存檔：送出剩下的段落。送到一半失敗時，畫面上的也算這一輪的，下次 /retry、/undo 會一起收回。"""
        replaced = [s for s in self._same_turn(shown.turn) if s is not shown] if reply.kind is Kind.RETRY else []
        if reply.kind is not Kind.STORY:
            # 這則訊息是「/retry」這類指令，不是玩家在故事裡說的話
            shown.said = None
        try:
            await self.platform.send(place, reply.beats, shown.reply)
            if reply.media:
                await self._send_media(place, reply.media, shown.reply)
        finally:
            # 還在送的時候就被收回或取代了：之後才送出的也要收回
            if shown.withdrawn:
                await self._withdraw(place, shown)
            elif shown.replaced:
                await self._clear(place, shown)
        if shown.withdrawn:
            return
        # 新回覆完整送出後才收回被取代的那段
        for old in replaced:
            old.replaced = True
            await self._clear(place, old)

    async def _clear(self, place: Place, shown: _Shown) -> None:
        refs = shown.reply[:]
        shown.reply.clear()
        await self.platform.delete(place, refs)

    async def _send_media(self, place: Place, media: Media, sent: list[Any]) -> None:
        try:
            await self.platform.send_media(place, media, sent)
        except Exception:
            log.exception("%s send %s failed", self.platform.name, media.filename)
            again = "。修好後再打一次同樣的指令會直接重傳，不會重做" if media.resend else ""
            text = f"（{media.kind.value}做好了，但是傳不出去：請確認 bot 在這裡有傳送檔案的權限{again}）"
            await self.platform.send(place, [Beat(None, text)], sent)
        else:
            media.delivered()

    def _same_turn(self, turn: Turn) -> list[_Shown]:
        return [s for s in self._shown if s.turn is turn or (turn.id is not None and s.turn.id == turn.id)]

    def _drop(self, shown: _Shown) -> None:
        if shown in self._shown:
            self._shown.remove(shown)

    async def _withdraw_turn(self, place: Place, turn: Turn) -> None:
        for shown in self._same_turn(turn):
            await self._withdraw(place, shown)

    async def _withdraw(self, place: Place, shown: _Shown) -> None:
        self._drop(shown)
        shown.withdrawn = True
        refs = shown.reply + shown.heard
        shown.reply.clear()
        shown.heard.clear()
        said, shown.said = shown.said, None
        if refs:
            await self.platform.delete(place, refs)
        if said is not None:
            # 分開刪：沒有權限刪玩家的訊息時，bot 自己的仍要收回
            await self.platform.delete(place, [said])
