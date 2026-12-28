"""平台無關的一輪處理：權限、在工作執行緒跑 Bot、串流段落、依 Reply 收回訊息。

各平台（Discord、Telegram）只提供 Platform：怎麼送、怎麼刪、怎麼顯示「正在輸入」、誰在名單內。
"""

import asyncio
import logging
from collections import deque
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol

from .bot import Bot, Job, Kind, Picture, Player, Reply, Voice
from .media import Media
from .script import Beat
from .turn import Turn
from .turn_queue import TurnQueue

log = logging.getLogger(__name__)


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

    def refused(self, error: Exception) -> bool:
        """send_media 丟出的例外是不是平台明確拒絕；不是的話（斷線、逾時、限速、平台故障）檔案可能已經送達。"""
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

    async def handle(self, place: Place, message: str | Voice | Picture, player: Player, said: Any | None = None) -> None:
        """處理玩家的一則訊息：文字、語音或 /avatar、/portrait 附的圖。平台只負責把事件翻成這三種之一。

        said 是那則訊息的參照，收回這一輪時會交給 Platform.delete。
        """
        if not await self.admit(place, player):
            return
        cid = self.platform.chat_id(place)
        loop = asyncio.get_running_loop()
        shown = _Shown(Turn(), said)
        self._shown.append(shown)

        def emit(beats: list[Beat]) -> None:
            # 在工作執行緒裡呼叫：排進 event loop 並等它送完，維持段落順序
            asyncio.run_coroutine_threadsafe(self.platform.send(place, beats, shown.reply), loop).result()

        def start(job: Job) -> Reply:
            if job.heard and not shown.turn.cancelled:
                # 讓玩家確認聽到了什麼；送不出去也照樣回覆
                show = self.platform.send(place, [Beat(None, f"🎤 {job.heard}")], shown.heard)
                try:
                    asyncio.run_coroutine_threadsafe(show, loop).result()
                except Exception:
                    log.warning("%s show heard failed", self.platform.name, exc_info=True)
            return job.run()

        try:
            with self.bot.receive(message, cid, emit, player, shown.turn) as job:
                # 先排好位置再顯示「正在輸入」、下載與轉文字：都要連網，快慢不一，後到的訊息會插隊
                with self._queue.enter(cid, job.waits) as run:
                    async with self.platform.typing(place):
                        reply = await job.prepare(self._queue.listen) if job.prepare else None
                        if reply is None:
                            reply = await run(lambda: start(job))
                        if reply.rest:
                            reply = await self._queue.make(reply.rest)
            match reply.kind:
                case Kind.CANCELLED:
                    await self._withdraw(place, shown)
                    # 收回之後還要讓玩家知道的事（例如製作時存下的外觀讓成人向不再作用）
                    await self.platform.send(place, reply.beats)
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
        except Exception:
            log.exception("%s handle failed", self.platform.name)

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
            try:
                if reply.media:
                    await self._send_media(place, reply.media, shown.reply)
            finally:
                # 成品和附帶的話各送各的：一邊送不出去，另一邊還是要到
                await self.platform.send(place, reply.beats, shown.reply)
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
        except Exception as e:
            log.exception("%s send %s failed", self.platform.name, media.filename)
            if self.platform.refused(e):
                again = "。修好後再打一次同樣的指令會直接重傳，不會重做" if media.resend else ""
                text = f"（{media.kind.value}做好了，但是傳不出去：請確認 bot 在這裡有傳送檔案的權限{again}）"
            else:
                again = "會直接重傳，不會重做" if media.resend else "會重做一份"
                text = f"（{media.kind.value}做好了，但是連線不穩，可能沒有傳到這裡。沒看到的話，請稍後再打一次同樣的指令，{again}）"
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
