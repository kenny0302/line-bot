"""Telegram 串接：每個聊天（或 topic）是一個故事空間；所有段落由同一個 bot 發出，NPC 以粗體名字標示。"""

import asyncio
import html
import logging
import time
from collections import defaultdict
from dataclasses import dataclass

import httpx

from .bot import COMMANDS, Bot, Kind, Player
from .story import Beat

log = logging.getLogger(__name__)
# httpx 在 INFO 會把完整網址寫進日誌，而網址裡有 bot token
logging.getLogger("httpx").setLevel(logging.WARNING)

# Telegram 單則訊息上限 4096 字（解析 HTML 之後）
MAX_TEXT = 4096
MAX_NAME = 80
# long polling 等待秒數、「正在輸入」的有效時間約 5 秒
POLL_TIMEOUT = 50
TYPING_INTERVAL = 4
RETRY_DELAY = 5
MAX_FLOOD_RETRIES = 3
# deleteMessages 一次最多 100 則
DELETE_BATCH = 100
# 送訊間隔：單一聊天約每秒 1 則，群組每分鐘 20 則
PRIVATE_INTERVAL = 1.0
GROUP_INTERVAL = 3.0

_now = time.monotonic
_sleep = asyncio.sleep


class TelegramError(Exception):
    """Bot API 回報的錯誤；code 0 表示連線層失敗。"""

    def __init__(self, code: int, description: str):
        super().__init__(f"{code} {description}")
        self.code = code


class TelegramAPI:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._client = httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{token}/",
            timeout=httpx.Timeout(POLL_TIMEOUT + 15, connect=10),
            transport=transport,
        )

    async def call(self, method: str, **params):
        body = {k: v for k, v in params.items() if v is not None}
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            try:
                response = await self._client.post(method, json=body)
                data = response.json()
            except (httpx.HTTPError, ValueError) as e:
                # 例外訊息可能帶有含 token 的網址，只留類別名稱
                raise TelegramError(0, type(e).__name__) from None
            if data.get("ok"):
                return data["result"]
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if retry_after is None or attempt == MAX_FLOOD_RETRIES:
                raise TelegramError(data.get("error_code", response.status_code), data.get("description", ""))
            # 被限速：等 Telegram 指定的秒數再送
            await _sleep(retry_after + 1)

    async def close(self) -> None:
        await self._client.aclose()


@dataclass(frozen=True)
class Target:
    """訊息要送去的地方：聊天，加上 topic（有的話）。"""

    chat: int
    topic: int | None
    private: bool

    @property
    def cid(self) -> str:
        return f"telegram:{self.chat}" + (f":{self.topic}" if self.topic is not None else "")

    def params(self) -> dict:
        return {"chat_id": self.chat} | ({"message_thread_id": self.topic} if self.topic is not None else {})


def display_name(user: dict) -> str:
    full = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
    return full or user.get("username") or str(user.get("id", ""))


def render(beat: Beat) -> list[dict]:
    """把一段拆成不超過上限的 sendMessage 參數；有說話者時每則都以粗體名字開頭。"""
    if not beat.speaker:
        return [{"text": beat.text[i : i + MAX_TEXT]} for i in range(0, len(beat.text), MAX_TEXT)]
    name = beat.speaker[:MAX_NAME]
    head = f"<b>{html.escape(name, quote=False)}</b>\n"
    room = MAX_TEXT - len(name) - 1
    return [
        {"text": head + html.escape(beat.text[i : i + room], quote=False), "parse_mode": "HTML"}
        for i in range(0, len(beat.text), room)
    ]


class TelegramChannel:
    def __init__(
        self,
        bot: Bot,
        token: str,
        api: TelegramAPI | None = None,
        private_interval: float = PRIVATE_INTERVAL,
        group_interval: float = GROUP_INTERVAL,
        allowed_users: frozenset[int] = frozenset(),
    ):
        self.bot = bot
        self.api = api or TelegramAPI(token)
        # 有設定時只有名單內的 Telegram 使用者 ID 能用；空的表示不限制
        self.allowed_users = allowed_users
        self.private_interval = private_interval
        self.group_interval = group_interval
        self.username = ""
        self._closed = False
        self._tasks: set[asyncio.Task] = set()
        self._send_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._next_send: dict[int, float] = {}
        # 每個故事空間最近一段劇情回覆的訊息 id，/retry 時用來收回；只存在記憶體，重啟後就不收回舊訊息
        self._last_reply: dict[str, list[int]] = {}

    async def start(self) -> None:
        if not await self._connect():
            return
        offset = None
        while not self._closed:
            try:
                updates = await self.api.call(
                    "getUpdates", timeout=POLL_TIMEOUT, offset=offset, allowed_updates=["message"]
                )
            except TelegramError as e:
                if self._closed:
                    return
                if e.code == 401:
                    log.error("Telegram bot token 無效，停止連線")
                    return
                if e.code == 409:
                    log.error("Telegram：同一個 token 有另一個程式在收訊息，或設了 webhook；%s 秒後重試", RETRY_DELAY)
                else:
                    log.warning("telegram getUpdates failed: %s", e)
                await _sleep(RETRY_DELAY)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                self._spawn(self.on_update(update))

    async def _connect(self) -> bool:
        while not self._closed:
            try:
                me = await self.api.call("getMe")
            except TelegramError as e:
                if e.code in (401, 404):
                    log.error("Telegram bot token 無效，停止連線")
                    return False
                log.warning("telegram getMe failed: %s，%s 秒後重試", e, RETRY_DELAY)
                await _sleep(RETRY_DELAY)
                continue
            self.username = (me.get("username") or "").lower()
            log.info("telegram connected as @%s", self.username)
            if not self.allowed_users:
                log.warning("Telegram 未設定 TELEGRAM_ALLOWED_USERS：任何人都能私訊這個 bot 使用")
            if not me.get("can_read_all_group_messages"):
                log.warning("Telegram privacy mode 開啟中：群組裡只收得到指令與對 bot 的回覆，要收一般訊息請在 @BotFather 關閉")
            try:
                await self.register_commands()
            except TelegramError as e:
                log.warning("telegram setMyCommands failed: %s", e)
            return True
        return False

    async def register_commands(self) -> None:
        commands = [
            {"command": name, "description": f"{desc}（/{name} {arg}）" if arg else desc}
            for name, (desc, arg) in COMMANDS.items()
        ]
        await self.api.call("setMyCommands", commands=commands)

    async def close(self) -> None:
        self._closed = True
        for task in self._tasks:
            task.cancel()
        await self.api.close()

    async def idle(self) -> None:
        """等處理中的訊息全部完成。"""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def on_update(self, update: dict) -> None:
        msg = update.get("message")
        if not msg:
            return
        user = msg.get("from") or {}
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text or not user or user.get("is_bot"):
            return
        text = self._own_command(text)
        if text is None:
            return
        chat = msg["chat"]
        private = chat.get("type") == "private"
        # 群組的回覆串也帶 message_thread_id，要有 is_topic_message 才是 topic；私訊沒有回覆串
        topic = msg.get("message_thread_id") if private or msg.get("is_topic_message") else None
        target = Target(chat["id"], topic, private)
        if self.allowed_users and user.get("id") not in self.allowed_users:
            log.info("telegram: 拒絕不在名單內的使用者 id=%s", user.get("id"))
            # 私訊回覆對方的 ID，方便本人加進名單；群組裡不出聲
            if private:
                await self._refuse(target, user)
            return
        await self.handle(target, text, user)

    async def _refuse(self, target: Target, user: dict) -> None:
        try:
            await self.send(target, [Beat(None, f"這個 bot 只開放給指定的使用者。\n你的 ID：{user.get('id')}")])
        except TelegramError as e:
            log.warning("telegram refuse failed: %s", e)

    def _own_command(self, text: str) -> str | None:
        """群組裡指令會寫成 /play@botname：去掉自己的名字；指給別的 bot 的回傳 None。"""
        if not text.startswith("/"):
            return text
        head, sep, rest = text.partition(" ")
        cmd, at, name = head.partition("@")
        if at and name.lower() != self.username:
            return None
        return f"{cmd}{sep}{rest}"

    async def handle(self, target: Target, text: str, user: dict) -> None:
        cmd = text.split(maxsplit=1)[0].lower()
        try:
            if cmd == "/me":
                await self.send(target, [Beat(None, f"名稱：{display_name(user)}\nID：{user['id']}")])
                return
            if cmd == "/avatar":
                await self.send(target, [Beat(None, "Telegram 無法顯示角色頭像，這個指令只在 Discord 有效")])
                return
            if cmd == "/start":
                text = "/help"
            loop = asyncio.get_running_loop()
            # 這一輪送出的劇情訊息 id
            story: list[int] = []

            def emit(beats: list[Beat]) -> None:
                # 在工作執行緒裡呼叫：排進 event loop 並等它送完，維持段落順序
                asyncio.run_coroutine_threadsafe(self.send(target, beats, story), loop).result()

            player = Player(str(user["id"]), display_name(user))
            typing = asyncio.create_task(self._typing(target))
            try:
                reply = await loop.run_in_executor(
                    None, lambda: self.bot.respond(text, target.cid, emit=emit, player=player)
                )
            finally:
                typing.cancel()
            if reply.kind is Kind.FAILED:
                # 這輪沒有記錄：串流中已送出的半截段落也收回，畫面才和故事一致
                await self._delete(target, story)
                await self.send(target, reply.beats)
                return
            await self.send(target, reply.beats, story)
            if reply.kind is Kind.RETRY:
                # 新回覆完整送出後才收回被取代的那段
                await self._delete(target, self._last_reply.pop(target.cid, []))
            if reply.kind in (Kind.STORY, Kind.RETRY):
                self._last_reply[target.cid] = story
        except Exception:
            log.exception("telegram handle failed")

    async def _typing(self, target: Target) -> None:
        try:
            while True:
                await self.api.call("sendChatAction", **target.params(), action="typing")
                await asyncio.sleep(TYPING_INTERVAL)
        except TelegramError:
            pass

    async def send(self, target: Target, beats: list[Beat], story: list[int] | None = None) -> None:
        """送出段落；有給 story 時，把劇情段落（有說話者）的訊息 id 記進去。"""
        for beat in beats:
            if not beat.text.strip():
                continue
            for part in render(beat):
                message_id = await self._post(target, part)
                if story is not None and beat.speaker is not None and message_id is not None:
                    story.append(message_id)

    async def _delete(self, target: Target, ids: list[int]) -> None:
        """收回訊息。Telegram 只允許刪 48 小時內的訊息；刪不掉不影響後續。"""
        for i in range(0, len(ids), DELETE_BATCH):
            try:
                await self.api.call("deleteMessages", chat_id=target.chat, message_ids=ids[i : i + DELETE_BATCH])
            except TelegramError as e:
                log.warning("telegram retract failed: %s", e)

    async def _post(self, target: Target, part: dict) -> int | None:
        interval = self.private_interval if target.private else self.group_interval
        # 同一個聊天依序送出，並隔開間隔，避免撞到 Telegram 的限速
        async with self._send_locks[target.chat]:
            wait = self._next_send.get(target.chat, 0) - _now()
            if wait > 0:
                await _sleep(wait)
            try:
                sent = await self.api.call("sendMessage", **target.params(), **part)
            finally:
                self._next_send[target.chat] = _now() + interval
        return (sent or {}).get("message_id")
