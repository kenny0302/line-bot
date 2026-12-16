"""平台無關的一輪處理：權限、在工作執行緒跑 Bot、串流段落、依 Reply 收回訊息。

各平台（Discord、Telegram）只提供 Platform：怎麼送、怎麼刪、怎麼顯示「正在輸入」、誰在名單內。
"""

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from .bot import Bot, Kind, Player
from .story import Beat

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

    async def delete(self, place: Place, sent: list[Any]) -> None:
        """收回訊息；刪不掉時記錄下來，不往外丟例外。"""
        ...

    def typing(self, place: Place) -> AbstractAsyncContextManager: ...


class ChannelSession[Place]:
    def __init__(self, bot: Bot, platform: Platform[Place]):
        self.bot = bot
        self.platform = platform
        # （故事空間、故事 id）→ 最近一段劇情回覆的訊息；/retry 成功時收回。只存在記憶體，重啟後就不收回舊訊息
        self._last_reply: dict[tuple[str, int], list[Any]] = {}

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

    async def handle(self, place: Place, text: str, player: Player) -> None:
        if not await self.admit(place, player):
            return
        cid = self.platform.chat_id(place)
        loop = asyncio.get_running_loop()
        # 這一輪已經送出的訊息
        sent: list[Any] = []

        def emit(beats: list[Beat]) -> None:
            # 在工作執行緒裡呼叫：排進 event loop 並等它送完，維持段落順序
            asyncio.run_coroutine_threadsafe(self.platform.send(place, beats, sent), loop).result()

        try:
            async with self.platform.typing(place):
                reply = await loop.run_in_executor(None, lambda: self.bot.respond(text, cid, emit=emit, player=player))
            if reply.kind is Kind.FAILED:
                # 這輪沒有記錄：串流中已送出的半截段落也收回，畫面才和故事一致
                await self.platform.delete(place, sent)
                await self.platform.send(place, reply.beats)
                return
            if reply.kind is Kind.NOTICE:
                await self.platform.send(place, reply.beats)
                return
            key = (cid, reply.story_id)
            replaced = self._last_reply.get(key, []) if reply.kind is Kind.RETRY else []
            # 這輪已經存檔：後面送到一半失敗，畫面上的也算這一輪的，下次 /retry 要一起收回
            try:
                await self.platform.send(place, reply.beats, sent)
            finally:
                self._last_reply[key] = [*replaced, *sent]
            # 新回覆完整送出後才收回被取代的那段
            await self.platform.delete(place, replaced)
            self._last_reply[key] = sent
        except Exception:
            log.exception("%s handle failed", self.platform.name)
