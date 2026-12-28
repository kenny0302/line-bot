import asyncio
import logging
import socket
import struct
import traceback

import httpx
import pytest
from media_support import jpg
from support import fail_on
from support import make_bot as build_bot

from line_bot import telegram_channel as tg
from line_bot.config import Settings
from line_bot.content import Character, Scenario
from line_bot.memory import NullMemory
from line_bot.script import Beat
from line_bot.store import StoryStore
from line_bot.telegram_channel import (
    MAX_TEXT,
    Target,
    TelegramAPI,
    TelegramChannel,
    TelegramError,
)

REPLY = "[旁白] 夜深了。\n[久遠] 「學弟。」\n[凜] 「哼。」"
PRIVATE = Target(42, None, True)
KENNY = {"id": 7, "is_bot": False, "first_name": "kenny"}


class StreamLLM:
    def chat(self, system, history):
        return REPLY

    def stream(self, system, history):
        for i in range(0, len(REPLY), 4):
            yield REPLY[i : i + 4]


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.last_id = 100
        self.fail: dict[str, Exception] = {}

    async def call(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise self.fail[method]
        if method == "sendMessage":
            self.last_id += 1
            return {"message_id": self.last_id}
        return {}

    async def download(self, file_id):
        raise AssertionError("不該下載")

    @property
    def deleted(self):
        return [p for m, p in self.calls if m == "deleteMessages"]

    async def close(self):
        pass

    @property
    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]


def make(tmp_path, **kw):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    bot = build_bot(StreamLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), library=None)
    bot.library.scenarios.append(sc)
    api = FakeAPI()
    ch = TelegramChannel(bot, "token", api=api, private_interval=0, group_interval=0, **kw)
    ch.username = "storybot"
    return ch, api


def message(text, chat_type="private", chat=42, user=KENNY, **extra):
    return {"message": {"message_id": 1, "chat": {"id": chat, "type": chat_type}, "from": user, "text": text, **extra}}


def test_play_and_chat_stream_as_bold_names(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        api.calls.clear()
        await ch.handle(PRIVATE, "早安", KENNY)

    asyncio.run(run())
    assert [(p["chat_id"], p["text"], p.get("parse_mode")) for p in api.sent] == [
        (42, "<b>旁白</b>\n夜深了。", "HTML"),
        (42, "<b>久遠</b>\n「學弟。」", "HTML"),
        (42, "<b>凜</b>\n「哼。」", "HTML"),
    ]
    assert ("sendChatAction", {"chat_id": 42, "action": "typing"}) in api.calls


def test_system_messages_are_plain_text(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.handle(PRIVATE, "/list", KENNY))
    assert "劇本列表" in api.sent[0]["text"] and "parse_mode" not in api.sent[0]


def test_html_is_escaped(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.send(PRIVATE, [Beat("A&B", "1 < 2 <b>x</b>")]))
    assert api.sent[0]["text"] == "<b>A&amp;B</b>\n1 &lt; 2 &lt;b&gt;x&lt;/b&gt;"


def test_long_text_is_split_within_limit(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.send(PRIVATE, [Beat("久遠", "x" * (MAX_TEXT + 5)), Beat(None, "y" * (MAX_TEXT + 5))]))
    # 上限算的是解析後的文字：名字 + 換行 + 內文
    assert [len(p["text"].replace("<b>", "").replace("</b>", "")) for p in api.sent] == [MAX_TEXT, 3 + 8, MAX_TEXT, 5]
    assert all(p["text"].startswith("<b>久遠</b>\n") for p in api.sent[:2])


def test_me_shows_telegram_user(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.handle(PRIVATE, "/me", {"id": 7, "first_name": "Kenny", "last_name": "Huang"}))
    assert api.sent[0]["text"] == "名稱：Kenny Huang\nID：7"


def test_passes_display_name_and_separates_chats(tmp_path):
    ch, _ = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await ch.handle(PRIVATE, "早安", KENNY)

    asyncio.run(run())
    s = ch.bot.stories.active("telegram:42")
    assert [m.text for _, m in ch.bot.stories.unsummarized(s.id)][-2] == "kenny：早安"
    assert ch.bot.stories.active("telegram:43") is None


def test_update_routes_text_and_strips_bot_mention(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.on_update(message("/list@StoryBot", chat_type="supergroup", chat=-100)))
    assert "劇本列表" in api.sent[0]["text"] and api.sent[0]["chat_id"] == -100


def test_update_ignores_other_bots_commands_bots_and_empty(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.on_update(message("/list@otherbot", chat_type="group"))
        await ch.on_update(message("/list", user={"id": 9, "is_bot": True, "first_name": "b"}))
        await ch.on_update(message("   "))
        await ch.on_update({"edited_message": {"text": "/list"}})

    asyncio.run(run())
    assert api.calls == []


def test_start_shows_help(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.on_update(message("/start")))
    assert "沈浸式小說指令" in api.sent[0]["text"]


def test_topic_is_its_own_story_space(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.on_update(message("/play s", chat_type="supergroup", chat=-100, message_thread_id=5, is_topic_message=True))
        # 一般群組裡的回覆串也會帶 message_thread_id，但不是 topic
        await ch.on_update(message("/stories", chat_type="supergroup", chat=-100, message_thread_id=9))

    asyncio.run(run())
    assert ch.bot.stories.active("telegram:-100:5") is not None
    assert ch.bot.stories.active("telegram:-100") is None
    assert api.sent[0]["message_thread_id"] == 5
    assert "message_thread_id" not in api.sent[-1]


def test_private_topic_uses_thread_id(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.on_update(message("/play s", message_thread_id=3)))
    assert ch.bot.stories.active("telegram:42:3") is not None and api.sent[0]["message_thread_id"] == 3


@pytest.mark.parametrize("photo", [{}, {"photo": [{"file_id": "x"}]}], ids=["text", "photo"])
def test_avatar_is_not_supported(tmp_path, photo):
    ch, api = make(tmp_path)
    asyncio.run(ch.on_update(message("/avatar 凜", **photo)))
    assert [p["text"] for p in api.sent] == ["這個指令只在 Discord 有效"]


SIZES = [
    {"file_id": "small", "width": 90, "height": 120, "file_size": 1_000},
    {"file_id": "large", "width": 960, "height": 1280, "file_size": 90_000},
    {"file_id": "middle", "width": 240, "height": 320, "file_size": 9_000},
]


def upload(ch, api, tmp_path, update, data=None):
    """在開好的故事裡傳 update，回傳（下載了哪些檔案, 有立繪的角色）。"""
    ch.bot.portrait_dir = tmp_path / "portraits"
    downloaded = []

    async def download(file_id):
        downloaded.append(file_id)
        return jpg() if data is None else data

    api.download = download

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        api.calls.clear()
        await ch.on_update(update)

    asyncio.run(run())
    return downloaded, list(ch.bot.stories.active("telegram:42").card.portraits())


def captioned(caption, **extra):
    update = message("", caption=caption, **extra)
    del update["message"]["text"]
    return update


@pytest.mark.parametrize(
    "update, file_id",
    [
        (captioned("/portrait 凜", photo=SIZES), "large"),
        (captioned("/portrait@StoryBot 凜", photo=SIZES), "large"),
        (captioned("/Portrait 凜", photo=SIZES), "large"),
        (captioned("/portrait\n凜", photo=SIZES), "large"),
        (captioned("/portrait\u3000凜", photo=SIZES), "large"),
        (captioned("/portrait@StoryBot\n凜", photo=SIZES), "large"),
        (captioned("/portrait 凜", document={"file_id": "file", "mime_type": "image/png", "file_size": 10}), "file"),
        (message("/portrait 凜", reply_to_message={"message_id": 9, "photo": SIZES}), "large"),
        (captioned("/portrait 凜", photo=SIZES[:1], reply_to_message={"message_id": 9, "photo": SIZES}), "small"),
    ],
    ids=["photo", "mentioned", "capital", "newline", "full-width-space", "mentioned-newline", "file", "reply-to-photo", "own-photo-first"],
)
def test_portrait_takes_the_attached_or_replied_image(tmp_path, update, file_id):
    ch, api = make(tmp_path)
    assert upload(ch, api, tmp_path, update) == ([file_id], ["凜"])
    (told,) = [p["text"] for p in api.sent]
    assert told.startswith("已更新「凜」的立繪\n") and "真人照片" in told


@pytest.mark.parametrize(
    "update, reason",
    [
        (message("/portrait"), "對一張圖片回覆"),
        (message("/portrait 凜"), "對一張圖片回覆"),
        (captioned("/portrait 凜", document={"file_id": "x", "mime_type": "application/pdf"}), "對一張圖片回覆"),
        # 自己附的檔案不能用時要說，不能悄悄改用被回覆的那張
        (
            captioned("/portrait 凜", document={"file_id": "x", "mime_type": "application/pdf"}, reply_to_message={"photo": SIZES}),
            "對一張圖片回覆",
        ),
        (captioned("/portrait 凜", video={"file_id": "x"}, reply_to_message={"photo": SIZES}), "對一張圖片回覆"),
        (captioned("/portrait 凜", photo=[{"file_id": "x", "file_size": 9 * 1024 * 1024}]), "太大"),
    ],
    ids=["menu", "no-image", "not-an-image", "not-an-image-in-a-reply", "video-in-a-reply", "too-big"],
)
def test_portrait_that_cannot_be_used_is_not_downloaded(tmp_path, update, reason):
    ch, api = make(tmp_path)
    assert upload(ch, api, tmp_path, update) == ([], [])
    assert len(api.sent) == 1 and reason in api.sent[0]["text"]


def test_portrait_without_a_reported_size_is_checked_after_download(tmp_path):
    ch, api = make(tmp_path)
    data = jpg() + b"\0" * (8 * 1024 * 1024)
    assert upload(ch, api, tmp_path, captioned("/portrait 凜", photo=[{"file_id": "x"}]), data) == (["x"], [])
    assert len(api.sent) == 1 and "太大" in api.sent[0]["text"]


def test_portrait_in_a_topic_changes_the_story_of_that_topic(tmp_path):
    ch, api = make(tmp_path)
    topic = {"chat_type": "supergroup", "chat": -100, "message_thread_id": 5, "is_topic_message": True}
    asyncio.run(ch.on_update(message("/play s", **topic)))
    assert upload(ch, api, tmp_path, captioned("/portrait 凜", photo=SIZES, **topic)) == (["large"], [])
    assert list(ch.bot.stories.active("telegram:-100:5").card.portraits()) == ["凜"]
    assert [p["message_thread_id"] for p in api.sent] == [5]


def test_portrait_from_someone_not_allowed_is_not_downloaded(tmp_path):
    ch, api = make(tmp_path, allowed_users=frozenset({7}))
    stranger = {"id": 99, "is_bot": False, "first_name": "x"}
    assert upload(ch, api, tmp_path, captioned("/portrait 凜", photo=SIZES, user=stranger)) == ([], [])
    assert len(api.sent) == 1 and "ID：99" in api.sent[0]["text"]


def test_other_captions_are_still_part_of_the_story(tmp_path):
    ch, api = make(tmp_path)
    assert upload(ch, api, tmp_path, captioned("早安", photo=SIZES)) == ([], [])
    assert "夜深了" in api.sent[0]["text"]


def test_name_reset_does_not_mention_discord(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.handle(PRIVATE, "/name 重設", KENNY))
    assert "kenny" in api.sent[0]["text"] and "Discord" not in api.sent[0]["text"]


def test_group_sends_are_spaced_out(tmp_path, monkeypatch):
    ch, api = make(tmp_path)
    ch.group_interval = 3.0
    clock, slept = [100.0], []

    async def fake_sleep(seconds):
        slept.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(tg, "_now", lambda: clock[0])
    monkeypatch.setattr(tg, "_sleep", fake_sleep)
    group = Target(-100, None, False)
    asyncio.run(ch.send(group, [Beat(None, "a"), Beat(None, "b"), Beat(None, "c")]))
    assert slept == [3.0, 3.0] and [p["text"] for p in api.sent] == ["a", "b", "c"]


def test_commands_are_registered(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.register_commands())
    (method, params), = api.calls
    names = [c["command"] for c in params["commands"]]
    assert method == "setMyCommands" and {"play", "new", "continue", "switch", "portrait", "help"} <= set(names)
    assert all(1 <= len(c["description"]) <= 256 for c in params["commands"])


def api_with(handler):
    return TelegramAPI("123:SECRET", transport=httpx.MockTransport(handler))


def test_api_returns_result_and_retries_after_flood_limit(monkeypatch):
    seen, slept = [], []

    def handler(request):
        seen.append(request.url.path)
        if len(seen) == 1:
            return httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 2}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(tg, "_sleep", fake_sleep)

    async def run():
        api = api_with(handler)
        try:
            return await api.call("sendMessage", chat_id=1, text="hi")
        finally:
            await api.close()

    assert asyncio.run(run()) == {"message_id": 1}
    assert seen == ["/bot123:SECRET/sendMessage"] * 2 and slept == [3]


class LocalTelegram(httpx.AsyncHTTPTransport):
    """把請求轉到本機真的 socket server：逾時、分塊寫入、斷線的行為只有真的連線才測得到。

    plan 是各次連線怎麼收檔案；received 記下完整收到的內容。"""

    def __init__(self, *plan):
        super().__init__()
        self.plan, self.connections, self.received = plan, 0, []
        # 存在這裡：只有 coroutine 自己引用時會被回收，連線跟著關掉，測到的就不是卡住
        self.forever = asyncio.Event()

    async def handle_async_request(self, request):
        host, port = self.server.sockets[0].getsockname()
        request.url = request.url.copy_with(scheme="http", host=host, port=port)
        return await super().handle_async_request(request)

    async def serve(self, reader, writer):
        step = self.plan[min(self.connections, len(self.plan) - 1)]
        self.connections += 1
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            size = next(int(line.split(b":")[1]) for line in head.lower().split(b"\r\n") if line.startswith(b"content-length"))
            if step == "stalls":
                await self.forever.wait()
            if step == "breaks off halfway":
                await reader.readexactly(size // 10)
                return self.reset(writer)
            body = b""
            while len(body) < size:
                body += await reader.read(65536)
                if step == "slow":
                    await asyncio.sleep(0.01)
            self.received.append(body)
            if step == "breaks off before answering":
                return self.reset(writer)
            answer = b'{"ok": true, "result": {"message_id": 1}}'
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: %d\r\nconnection: close\r\n\r\n" % len(answer) + answer)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    def reset(self, writer):
        writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        writer.transport.abort()


# 比作業系統的 socket 緩衝區大，寫入才會等對方收
SOUND = b"mp3" * 3_000_000


def post(monkeypatch, *plan):
    """回傳（結果或 TelegramError, server, 等了幾次）。"""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    async def run():
        local = LocalTelegram(*plan)
        local.server = await asyncio.start_server(local.serve, "127.0.0.1", 0, limit=65536)
        api = TelegramAPI("123:SECRET", transport=local)
        try:
            sending = api.call("sendVoice", files={"voice": ("scene.mp3", SOUND)}, chat_id=1)
            return await asyncio.wait_for(sending, 10), local, slept
        except TelegramError as e:
            return e, local, slept
        finally:
            await api.close()
            local.server.close()

    monkeypatch.setattr(tg, "_sleep", fake_sleep)
    monkeypatch.setattr(tg, "WRITE_TIMEOUT", 0.5)
    return asyncio.run(run())


def test_slow_upload_that_keeps_moving_is_not_cut_off(monkeypatch):
    result, local, _ = post(monkeypatch, "slow")
    assert result == {"message_id": 1} and local.connections == 1 and SOUND in local.received[0]


@pytest.mark.parametrize("broken", ["breaks off halfway", "stalls"])
def test_upload_broken_off_is_sent_again_in_full(monkeypatch, broken):
    result, local, slept = post(monkeypatch, broken, broken, "answers")
    assert result == {"message_id": 1} and slept == [tg.RETRY_DELAY] * 2
    assert len(local.received) == 1 and SOUND in local.received[0]


def test_upload_that_may_have_arrived_is_not_sent_twice(monkeypatch):
    result, local, slept = post(monkeypatch, "breaks off before answering")
    assert isinstance(result, TelegramError) and len(local.received) == 1 and slept == []


def test_upload_gives_up_without_leaking_the_token(monkeypatch, caplog):
    result, local, _ = post(monkeypatch, "breaks off halfway")
    assert isinstance(result, TelegramError) and local.connections == 3
    assert "trying again" in caplog.text and "SECRET" not in caplog.text


def test_upload_has_an_overall_limit(monkeypatch):
    monkeypatch.setattr(tg, "UPLOAD_LIMIT", 0.2)
    result, local, _ = post(monkeypatch, "stalls")
    assert isinstance(result, TelegramError) and local.connections == 1


@pytest.mark.parametrize("files", [None, {"voice": ("scene.mp3", b"mp3")}], ids=["message", "file"])
def test_connection_errors_never_carry_the_token(monkeypatch, caplog, files):
    tries, slept = [], []

    def handler(request):
        tries.append(1)
        raise httpx.ConnectError(str(request.url))

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(tg, "_sleep", fake_sleep)
    with pytest.raises(TelegramError) as e:
        asyncio.run(api_with(handler).call("sendVoice", files=files, chat_id=1))
    assert "SECRET" not in "".join(traceback.format_exception(e.value)) + caplog.text
    # 只有檔案會重傳；一般訊息和 long polling 失敗就回報
    assert len(tries) == (3 if files else 1)


@pytest.mark.parametrize(
    "error, refused",
    [
        (TelegramError(400, "not enough rights"), True),
        (TelegramError(403, "bot was blocked"), True),
        (TelegramError(429, "Too Many Requests"), False),
        (TelegramError(502, "Bad Gateway"), False),
        (TelegramError(0, "WriteTimeout"), False),
        (ValueError(), False),
    ],
    ids=lambda value: str(value),
)
def test_only_an_answer_from_telegram_counts_as_refused(tmp_path, error, refused):
    ch, _ = make(tmp_path)
    assert ch.refused(error) is refused


def test_api_raises_telegram_error():
    def handler(request):
        return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})

    async def run():
        api = api_with(handler)
        try:
            await api.call("getMe")
        finally:
            await api.close()

    with pytest.raises(TelegramError) as e:
        asyncio.run(run())
    assert e.value.code == 401 and "SECRET" not in str(e.value)


def test_token_is_not_logged(caplog):
    def handler(request):
        return httpx.Response(200, json={"ok": True, "result": {}})

    async def run():
        api = api_with(handler)
        await api.call("getMe")
        await api.close()

    with caplog.at_level(logging.INFO):
        asyncio.run(run())
    assert "SECRET" not in caplog.text


def test_start_stops_on_invalid_token(tmp_path):
    ch, api = make(tmp_path)

    async def unauthorized(method, **params):
        api.calls.append((method, params))
        raise TelegramError(401, "Unauthorized")

    api.call = unauthorized
    asyncio.run(asyncio.wait_for(ch.start(), 1))
    assert [m for m, _ in api.calls] == ["getMe"]


def test_polling_dispatches_updates_and_advances_offset(tmp_path):
    ch, api = make(tmp_path)
    offsets = []

    async def call(method, **params):
        if method == "getMe":
            return {"username": "StoryBot", "can_read_all_group_messages": True}
        if method == "getUpdates":
            offsets.append(params.get("offset"))
            if len(offsets) == 1:
                return [{"update_id": 10, **message("/list")}]
            await ch.idle()
            raise asyncio.CancelledError
        api.calls.append((method, params))
        return {}

    api.call = call
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(ch.start())
    assert offsets == [None, 11] and ch.username == "storybot"
    assert any("劇本列表" in p["text"] for p in api.sent)


def test_allowlist_lets_listed_users_through(tmp_path):
    ch, api = make(tmp_path, allowed_users=frozenset({7}))
    asyncio.run(ch.on_update(message("/list")))
    assert "劇本列表" in api.sent[0]["text"]


def test_allowlist_refuses_others_in_private_with_their_id(tmp_path):
    ch, api = make(tmp_path, allowed_users=frozenset({7}))
    stranger = {"id": 99, "is_bot": False, "first_name": "x"}

    async def run():
        await ch.on_update(message("/play s", user=stranger, chat=99))
        await ch.on_update(message("早安", user=stranger, chat=99))

    asyncio.run(run())
    assert [p["chat_id"] for p in api.sent] == [99, 99]
    assert all("ID：99" in p["text"] and "劇本" not in p["text"] for p in api.sent)
    assert ch.bot.stories.active("telegram:99") is None
    assert not [m for m, _ in api.calls if m == "sendChatAction"]


def test_allowlist_ignores_others_in_groups(tmp_path):
    ch, api = make(tmp_path, allowed_users=frozenset({7}))
    stranger = {"id": 99, "is_bot": False, "first_name": "x"}

    async def run():
        await ch.on_update(message("/list", chat_type="supergroup", chat=-100, user=stranger))
        await ch.on_update(message("/list", chat_type="supergroup", chat=-100))

    asyncio.run(run())
    assert len(api.sent) == 1 and "劇本列表" in api.sent[0]["text"]


def settings_env(monkeypatch, **env):
    for key in ("DISCORD_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_settings_accept_telegram_only(monkeypatch):
    settings_env(monkeypatch, TELEGRAM_BOT_TOKEN="123:abc")
    s = Settings.from_env()
    assert s.telegram_token == "123:abc" and s.discord_token is None
    assert s.telegram_allowed_users == frozenset()


def test_settings_parse_allowed_users(monkeypatch):
    settings_env(monkeypatch, TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_ALLOWED_USERS=" 7, 8 ,")
    assert Settings.from_env().telegram_allowed_users == frozenset({7, 8})


def test_settings_reject_bad_allowed_users(monkeypatch):
    settings_env(monkeypatch, TELEGRAM_BOT_TOKEN="123:abc", TELEGRAM_ALLOWED_USERS="@kenny")
    with pytest.raises(RuntimeError, match="TELEGRAM_ALLOWED_USERS"):
        Settings.from_env()


def test_settings_require_a_platform_token(monkeypatch):
    settings_env(monkeypatch)
    with pytest.raises(RuntimeError, match="DISCORD_BOT_TOKEN.*TELEGRAM_BOT_TOKEN"):
        Settings.from_env()


# --- /retry：重新生成並收回上一段回覆 ---


async def chat_once(ch, api, text="早安"):
    """送一句話，回傳這輪 bot 送出的訊息 id。"""
    before = api.last_id
    await ch.handle(PRIVATE, text, KENNY)
    return list(range(before + 1, api.last_id + 1))


def test_retry_retracts_the_previous_reply_after_the_new_one_is_sent(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        old = await chat_once(ch, api)
        api.calls.clear()
        new = await chat_once(ch, api, "/retry")
        return old, new

    old, new = asyncio.run(run())
    assert len(old) == 3 and len(new) == 3
    steps = [(m, p.get("message_ids")) for m, p in api.calls if m in ("deleteMessages", "sendMessage")]
    # 新內容完整送出後，才收回舊的三則
    assert steps == [("sendMessage", None), ("sendMessage", None), ("sendMessage", None), ("deleteMessages", old)]
    assert api.deleted == [{"chat_id": 42, "message_ids": old}]


def test_second_retry_retracts_the_regenerated_reply(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await chat_once(ch, api)
        first = await chat_once(ch, api, "/retry")
        await chat_once(ch, api, "/retry")
        return first

    first = asyncio.run(run())
    assert api.deleted[-1]["message_ids"] == first


def test_command_replies_in_between_are_not_retracted(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        old = await chat_once(ch, api)
        await ch.handle(PRIVATE, "/cast", KENNY)
        await ch.handle(PRIVATE, "/retry", KENNY)
        return old

    old = asyncio.run(run())
    # /cast 的回覆是系統訊息，收回的仍是上一段劇情
    assert api.deleted == [{"chat_id": 42, "message_ids": old}]


def test_failed_retry_retracts_nothing(tmp_path):
    ch, api = make(tmp_path)

    class Down:
        def stream(self, system, history):
            raise RuntimeError("upstream down")
            yield  # pragma: no cover

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await chat_once(ch, api)
        ch.bot.replies.llm = Down()
        api.calls.clear()
        await ch.handle(PRIVATE, "/retry", KENNY)

    asyncio.run(run())
    assert api.deleted == []
    assert "暫時無法回應" in api.sent[-2]["text"] and "原本那段回覆保留著" in api.sent[-1]["text"]


class DropsMidStream:
    """送出第一段後斷線。"""

    def stream(self, system, history):
        yield "[旁白] 雨停了。\n[久遠] 「你"
        raise RuntimeError("connection reset")


def test_interrupted_retry_retracts_the_partial_reply_and_keeps_the_old_one(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        old = await chat_once(ch, api)
        ch.bot.replies.llm = DropsMidStream()
        partial = await chat_once(ch, api, "/retry")
        ch.bot.replies.llm = StreamLLM()
        await chat_once(ch, api, "/retry")
        return old, partial

    old, partial = asyncio.run(run())
    # 半截的新段落收回；舊回覆留著，下一次 /retry 成功時才收回它
    assert api.deleted == [{"chat_id": 42, "message_ids": partial[:1]}, {"chat_id": 42, "message_ids": old}]


def test_interrupted_turn_retracts_what_was_already_sent(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        ch.bot.replies.llm = DropsMidStream()
        return await chat_once(ch, api)

    sent = asyncio.run(run())
    assert api.deleted == [{"chat_id": 42, "message_ids": sent[:1]}]
    assert "回覆中斷了" in api.sent[-1]["text"]


def test_retry_with_nothing_to_regenerate_retracts_nothing(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await ch.handle(PRIVATE, "/retry", KENNY)

    asyncio.run(run())
    # 開場白不能重新生成，也不該被收回
    assert api.deleted == [] and "沒有可以重新生成" in api.sent[-1]["text"]


def test_retract_failure_does_not_block_the_new_reply(tmp_path, caplog):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await chat_once(ch, api)
        # 例如超過 48 小時，Telegram 不讓刪
        api.fail["deleteMessages"] = TelegramError(400, "Bad Request: message can't be deleted")
        api.calls.clear()
        return await chat_once(ch, api, "/retry")

    with caplog.at_level(logging.WARNING, logger="line_bot.telegram_channel"):
        new = asyncio.run(run())
    assert len(new) == 3 and "retract failed" in caplog.text


def test_retry_after_restart_still_regenerates(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        await chat_once(ch, api)
        ch.session._shown.clear()  # 重啟後不記得舊訊息的 id
        return await chat_once(ch, api, "/retry")

    new = asyncio.run(run())
    assert api.deleted == [] and len(new) == 3


def test_retract_splits_into_batches_of_100(tmp_path):
    ch, api = make(tmp_path)
    asyncio.run(ch.delete(PRIVATE, list(range(1, 151))))
    assert [len(p["message_ids"]) for p in api.deleted] == [100, 50]


def test_retry_after_switching_stories_retracts_only_that_storys_reply(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        a = await chat_once(ch, api)
        await ch.handle(PRIVATE, "/play s", KENNY)  # 另開故事 B
        await chat_once(ch, api)
        await ch.handle(PRIVATE, "/switch 1", KENNY)
        api.calls.clear()
        await chat_once(ch, api, "/retry")
        return a

    a = asyncio.run(run())
    # 重新生成的是故事 A，收回的也只能是 A 的那段
    assert api.deleted == [{"chat_id": 42, "message_ids": a}]


def test_send_failure_mid_stream_still_retracts_what_went_out(tmp_path):
    ch, api = make(tmp_path)

    class LongFirstBeat(StreamLLM):
        def stream(self, system, history):
            yield "[旁白] " + "長" * (MAX_TEXT + 10) + "\n[久遠] 「"
            yield "學弟。」"

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        api.calls.clear()
        api.last_id = 100
        ch.bot.replies.llm = LongFirstBeat()
        # 第一段拆成兩則，第二則送不出去（例如連線中斷）
        api.call = fail_on(api.call, 2, TelegramError(0, "ConnectError"), when=lambda method, **_: method == "sendMessage")
        await ch.handle(PRIVATE, "早安", KENNY)

    asyncio.run(run())
    # 已送出的那則（101）收回；不重跑一次 LLM 再送一遍，這輪也不記錄
    assert api.deleted == [{"chat_id": 42, "message_ids": [101]}]
    assert "回覆中斷了" in api.sent[-1]["text"] and len(api.sent) == 2
    assert ch.bot.stories.unsummarized(ch.bot.stories.active(PRIVATE.cid).id)[-1][1].text == "[久遠] 開場"


def test_undo_deletes_the_players_message_and_the_reply(tmp_path):
    ch, api = make(tmp_path)

    async def run():
        await ch.handle(PRIVATE, "/play s", KENNY)
        api.calls.clear()
        first = api.last_id + 1
        said = message("早安")
        said["message"]["message_id"] = 900
        await ch.on_update(said)
        await ch.on_update(message("/undo"))
        return first

    first = asyncio.run(run())
    # 分開刪：沒有權限刪玩家的訊息時，bot 自己的仍要收回
    assert [p["message_ids"] for p in api.deleted] == [[first, first + 1, first + 2], [900]]
