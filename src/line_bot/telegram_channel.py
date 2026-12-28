"""Telegram 串接：每個聊天（或 topic）是一個故事空間；所有段落由同一個 bot 發出，NPC 以粗體名字標示。"""

import asyncio
import html
import io
import logging
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial

import httpx

from .bot import Bot, Picture, Player, Voice, menu, picture_command
from .media import Media, MediaKind
from .script import Beat
from .session import ChannelSession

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
# 上傳檔案：幾秒完全沒有進展算斷線、斷線後最多再試幾次、連同重試最久幾秒（同一個聊天的其他訊息都在等；被限速後重送另計）
WRITE_TIMEOUT = 20
UPLOAD_RETRIES = 2
UPLOAD_LIMIT = 180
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
        # 使用者傳來的檔案在另一個路徑
        self._files = f"https://api.telegram.org/file/bot{token}/"
        self._client = httpx.AsyncClient(
            base_url=f"https://api.telegram.org/bot{token}/",
            timeout=httpx.Timeout(POLL_TIMEOUT + 15, connect=10, write=WRITE_TIMEOUT),
            transport=transport,
        )

    async def call(self, method: str, files: dict | None = None, **params):
        """files 是要上傳的檔案：參數名稱 →（檔名, 內容）。"""
        body = {k: v for k, v in params.items() if v is not None}
        for attempt in range(MAX_FLOOD_RETRIES + 1):
            try:
                async with asyncio.timeout(UPLOAD_LIMIT if files else None):
                    data, status = await self._request(method, body, files)
            except TimeoutError:
                raise TelegramError(0, "UploadLimit") from None
            if data.get("ok"):
                return data["result"]
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if retry_after is None or attempt == MAX_FLOOD_RETRIES:
                raise TelegramError(data.get("error_code", status), data.get("description", ""))
            # 被限速：等 Telegram 指定的秒數再送
            await _sleep(retry_after + 1)

    async def _request(self, method: str, body: dict, files: dict | None) -> tuple[dict, int]:
        """送出一次請求。檔案確定沒有傳完就斷線時重傳；可能已經送達時不重傳，免得聊天室出現兩份、又只收得回一份。"""
        uploaded = False

        async def trace(event: str, _info: dict) -> None:
            nonlocal uploaded
            uploaded = uploaded or event.endswith("send_request_body.complete")

        retries = UPLOAD_RETRIES if files else 0
        while True:
            # 傳 bytes 時 httpx 一次寫完，寫入逾時算的是整個檔案；檔案物件會分塊寫，慢但有進展就不會逾時
            opened = {field: (name, io.BytesIO(data)) for field, (name, data) in (files or {}).items()}
            content = {"data": body, "files": opened, "extensions": {"trace": trace}} if files else {"json": body}
            try:
                response = await self._client.post(method, **content)
                return response.json(), response.status_code
            except (httpx.HTTPError, ValueError) as e:
                # 例外訊息可能帶有含 token 的網址，只留類別名稱
                name = type(e).__name__
                if uploaded or not retries:
                    raise TelegramError(0, name) from None
            retries -= 1
            log.warning("telegram %s upload broken off (%s), trying again", method, name)
            await _sleep(RETRY_DELAY)

    async def download(self, file_id: str) -> bytes:
        """下載使用者傳來的檔案（Bot API 最大 20MB）。"""
        path = (await self.call("getFile", file_id=file_id)).get("file_path")
        if not path:
            raise TelegramError(0, "getFile 沒有給檔案路徑")
        try:
            response = await self._client.get(self._files + path)
            response.raise_for_status()
        except httpx.HTTPError as e:
            raise TelegramError(0, type(e).__name__) from None
        return response.content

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


def attached_image(msg: dict) -> dict | None:
    """訊息附的圖：照片取最大的尺寸，或以檔案傳送的圖片。"""
    if photo := msg.get("photo"):
        return max(photo, key=lambda size: size.get("width", 0) * size.get("height", 0))
    document = msg.get("document") or {}
    return document if (document.get("mime_type") or "").startswith("image/") else None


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
    name = "telegram"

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
        self.session = ChannelSession(bot, self)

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
            {"command": c.name, "description": f"{c.menu}（/{c.name} {c.arg}）" if c.arg else c.menu}
            for c in menu("telegram")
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
        voice = msg.get("voice")
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not (text or voice) or not user or user.get("is_bot"):
            return
        chat = msg["chat"]
        private = chat.get("type") == "private"
        # 群組的回覆串也帶 message_thread_id，要有 is_topic_message 才是 topic；私訊沒有回覆串
        topic = msg.get("message_thread_id") if private or msg.get("is_topic_message") else None
        target = Target(chat["id"], topic, private)
        if voice:
            await self.hear(target, voice, user, msg.get("message_id"))
            return
        text = self._own_command(text)
        if text is None:
            return
        if asked := picture_command(text):
            # 從指令選單點選時沒辦法附圖，所以也可以對一張圖回覆指令
            # 有說明文字就是自己附了檔案：不能用時要說，不改用被回覆的那張
            image = attached_image(msg if msg.get("caption") else msg.get("reply_to_message") or {})
            await self.picture(target, *asked, image, user)
            return
        await self.handle(target, text, user, msg.get("message_id"))

    def _own_command(self, text: str) -> str | None:
        """群組裡指令會寫成 /play@botname：去掉自己的名字；指給別的 bot 的回傳 None。"""
        if not text.startswith("/"):
            return text
        head = text.split(None, 1)[0]
        cmd, at, name = head.partition("@")
        if at and name.lower() != self.username:
            return None
        return cmd + text[len(head) :]

    async def handle(self, target: Target, text: str, user: dict, said: int | None = None) -> None:
        await self.session.handle(target, text, Player(str(user["id"]), display_name(user)), said)

    async def hear(self, target: Target, voice: dict, user: dict, said: int | None = None) -> None:
        note = Voice(voice.get("duration"), voice.get("file_size"), voice.get("mime_type"), partial(self.api.download, voice["file_id"]))
        await self.session.handle(target, note, Player(str(user["id"]), display_name(user)), said)

    async def picture(self, target: Target, command: str, name: str, image: dict | None, user: dict) -> None:
        """/portrait：把附的圖設成角色的立繪。"""
        fetch = partial(self.api.download, image["file_id"]) if image else None
        picture = Picture(command, name, (image or {}).get("file_size"), fetch)
        await self.session.handle(target, picture, Player(str(user["id"]), display_name(user)))

    # --- Platform：給 ChannelSession 用 ---

    def chat_id(self, target: Target) -> str:
        return target.cid

    def is_private(self, target: Target) -> bool:
        return target.private

    def permitted(self, target: Target, player: Player) -> bool:
        # 有設定時只有名單內的 Telegram 使用者 ID 能用；空的表示不限制
        return not self.allowed_users or int(player.id) in self.allowed_users

    @asynccontextmanager
    async def typing(self, target: Target):
        task = asyncio.create_task(self._typing(target))
        try:
            yield
        finally:
            task.cancel()

    async def _typing(self, target: Target) -> None:
        try:
            while True:
                await self.api.call("sendChatAction", **target.params(), action="typing")
                await asyncio.sleep(TYPING_INTERVAL)
        except TelegramError:
            pass

    async def send(self, target: Target, beats: list[Beat], sent: list[int] | None = None) -> None:
        """送出段落；有給 sent 時，每送出一則就把訊息 id 記進去。"""
        for beat in beats:
            if not beat.text.strip():
                continue
            for part in render(beat):
                message_id = await self._post(target, part)
                if sent is not None and message_id is not None:
                    sent.append(message_id)

    async def send_media(self, target: Target, media: Media, sent: list[int]) -> None:
        method, field = {
            MediaKind.IMAGE: ("sendPhoto", "photo"),
            MediaKind.SOUND: ("sendVoice", "voice"),
            MediaKind.VIDEO: ("sendVideo", "video"),
        }[media.kind]
        message_id = await self._post(target, {"files": {field: (media.filename, media.data)}}, method)
        if message_id is not None:
            sent.append(message_id)

    def refused(self, error: Exception) -> bool:
        return isinstance(error, TelegramError) and 400 <= error.code < 500 and error.code != 429

    async def delete(self, target: Target, ids: list[int]) -> None:
        """收回訊息。Telegram 只允許刪 48 小時內的訊息，群組裡玩家的訊息還要 bot 是管理員；刪不掉不影響後續。"""
        for i in range(0, len(ids), DELETE_BATCH):
            try:
                await self.api.call("deleteMessages", chat_id=target.chat, message_ids=ids[i : i + DELETE_BATCH])
            except TelegramError as e:
                log.warning("telegram retract failed: %s", e)

    async def _post(self, target: Target, part: dict, method: str = "sendMessage") -> int | None:
        interval = self.private_interval if target.private else self.group_interval
        # 同一個聊天依序送出，並隔開間隔，避免撞到 Telegram 的限速
        async with self._send_locks[target.chat]:
            wait = self._next_send.get(target.chat, 0) - _now()
            if wait > 0:
                await _sleep(wait)
            try:
                sent = await self.api.call(method, **target.params(), **part)
            finally:
                self._next_send[target.chat] = _now() + interval
        return (sent or {}).get("message_id")
