import asyncio
from types import SimpleNamespace

import aiohttp
import discord
import pytest
from support import fail_on
from support import make_bot as build_bot

from line_bot.content import Character, Scenario
from line_bot.discord_channel import MAX_TEXT, DiscordChannel
from line_bot.memory import NullMemory
from line_bot.script import Beat
from line_bot.store import StoryStore

REPLY = "[旁白] 夜深了。\n[久遠] 「學弟。」\n[凜] 「哼。」"


class StreamLLM:
    def chat(self, system, history):
        return REPLY

    def stream(self, system, history):
        for i in range(0, len(REPLY), 4):
            yield REPLY[i : i + 4]


class FakeMessage:
    def __init__(self, log, entry):
        self.log, self.entry = log, entry

    async def delete(self):
        self.log.remove(self.entry)
        self.log.deleted.append(self.entry)


class Log(list):
    """送出的訊息；被收回的移到 deleted。"""

    def __init__(self):
        super().__init__()
        self.deleted = []


class FakeWebhook:
    def __init__(self, log):
        self.log = log

    async def send(self, text, username=None, avatar_url=None, wait=False, **kw):
        entry = ("webhook", username, avatar_url, text, "thread" in kw)
        self.log.append(entry)
        return FakeMessage(self.log, entry)


class FakeChannel:
    def __init__(self, cid=42):
        self.id, self.log = cid, Log()

    async def send(self, text):
        entry = ("bot", None, None, text, False)
        self.log.append(entry)
        return FakeMessage(self.log, entry)

    def typing(self):
        class Ctx:
            async def __aenter__(self):
                pass

            async def __aexit__(self, *a):
                pass

        return Ctx()


class FakeUser:
    id, display_name = 7, "kenny"


class FakeGuild:
    def __init__(self, gid):
        self.id = gid


class Stranger:
    id, display_name = 99, "x"


def make(tmp_path, **kw):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x", avatar="k.png"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    bot = build_bot(StreamLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), library=None,
              public_url="https://bot.example.com")
    bot.library.scenarios.append(sc)
    dc = DiscordChannel(bot, "token", **kw)
    ch = FakeChannel()

    async def fake_webhook(channel):
        return FakeWebhook(ch.log)

    dc._webhook = fake_webhook
    return dc, ch


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("speaker", [None, "久遠", "長" * 3000], ids=["narrator", "name", "huge-name"])
@pytest.mark.parametrize("length", [MAX_TEXT - 1, MAX_TEXT, MAX_TEXT * 2 + 500])
def test_long_beats_are_split_without_losing_text(tmp_path, private, speaker, length):
    dc, ch = make(tmp_path)
    if private:
        async def no_webhook(channel):
            return None

        dc._webhook = no_webhook
    text = "".join(chr(0x4E00 + i) for i in range(length))
    sent = []
    asyncio.run(dc.send(ch, [Beat(speaker, text)], sent))
    messages = [entry[3] for entry in ch.log]
    head = f"**{speaker[:80]}**\n" if private and speaker else ""
    assert all(len(m) <= MAX_TEXT and m.startswith(head) for m in messages)
    assert "".join(m.removeprefix(head) for m in messages) == text and len(sent) == len(messages)


def test_play_and_chat_stream_through_webhooks(tmp_path):
    dc, ch = make(tmp_path)

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        ch.log.clear()
        await dc.handle(ch, "早安", FakeUser())

    asyncio.run(run())
    assert [(k, name, text) for k, name, _, text, _ in ch.log] == [
        ("webhook", "旁白", "夜深了。"),
        ("webhook", "久遠", "「學弟。」"),
        ("webhook", "凜", "「哼。」"),
    ]
    assert ch.log[1][2] == "https://bot.example.com/avatars/k.png" and ch.log[2][2] is None


def test_system_messages_come_from_bot_and_me_is_discord_user(tmp_path):
    dc, ch = make(tmp_path)
    asyncio.run(dc.handle(ch, "/list", FakeUser()))
    asyncio.run(dc.handle(ch, "/whoami", FakeUser()))
    assert ch.log[0][0] == "bot" and "劇本列表" in ch.log[0][3]
    assert ch.log[1] == ("bot", None, None, "名稱：kenny\nID：7", False)


def test_dm_falls_back_to_bold_names(tmp_path):
    dc, ch = make(tmp_path)

    async def no_webhook(channel):
        return None

    dc._webhook = no_webhook
    asyncio.run(dc.send(ch, [Beat("久遠", "「嗨」")]))
    assert ch.log == [("bot", None, None, "**久遠**\n「嗨」", False)]


def test_slash_commands_registered(tmp_path):
    dc, _ = make(tmp_path)
    names = {c.name for c in dc.tree.get_commands()}
    assert {"play", "new", "continue", "switch", "help"} <= names
    # 不帶編號是列表，所以編號可以不填；構想一定要填
    parameters = {n: [(p.display_name, p.required) for p in dc.tree.get_command(n).parameters] for n in ("play", "switch", "new")}
    assert parameters == {"play": [("編號", False)], "switch": [("編號", False)], "new": [("構想", True)]}


class FakeInteraction:
    def __init__(self, channel):
        self.channel, self.user, self.response = channel, FakeUser(), self

    async def defer(self, **kw):
        pass

    async def delete_original_response(self):
        pass


def test_slash_commands_pass_on_their_name_and_number(tmp_path):
    dc, ch = make(tmp_path)

    def slash(name, *args):
        before = len(ch.log)
        asyncio.run(dc.tree.get_command(name).callback(FakeInteraction(ch), *args))
        return "\n".join(text for *_, text, _ in ch.log[before:])

    assert "劇本列表" in slash("play")
    assert "《測試》開始" in slash("play", "1")
    assert "你的故事" in slash("switch")
    assert "已切換到《測試》" in slash("switch", "1")
    assert "還沒有前情提要" in slash("recap")


def test_identicons_and_custom_avatar(tmp_path):
    import io

    from PIL import Image

    dc, ch = make(tmp_path)
    dc.bot.avatar_dir = tmp_path / "avatars"
    asyncio.run(dc.handle(ch, "/play s", FakeUser()))
    icons = dc.bot.icons("discord:42")
    assert icons["久遠"].endswith("/avatars/k.png")  # 作者指定的頭像
    assert icons["凜"].startswith("https://bot.example.com/avatars/auto-")  # 沒圖 → 圖案頭像
    assert icons["旁白"] != icons["凜"]
    assert (tmp_path / "avatars" / icons["凜"].rsplit("/", 1)[1]).exists()

    buf = io.BytesIO()
    Image.new("RGB", (400, 300), "blue").save(buf, "JPEG")
    assert dc.bot.set_avatar("discord:42", "凜", buf.getvalue()) == "已更新「凜」的頭像"
    new = dc.bot.icons("discord:42")["凜"]
    assert new != icons["凜"]
    with Image.open(tmp_path / "avatars" / new.rsplit("/", 1)[1]) as im:
        assert im.size == (256, 256) and im.format == "PNG"
    assert "沒有「路人」" in dc.bot.set_avatar("discord:42", "路人", buf.getvalue())
    assert "無法讀取" in dc.bot.set_avatar("discord:42", "凜", b"not an image")


def test_avatar_rejects_huge_dimensions_and_other_formats(tmp_path):
    import io

    from PIL import Image

    from line_bot.avatars import MAX_PIXELS

    dc, ch = make(tmp_path)
    dc.bot.avatar_dir = tmp_path / "avatars"
    asyncio.run(dc.handle(ch, "/play s", FakeUser()))
    before = dc.bot.icons("discord:42")["凜"]

    # 檔案只有幾 KB，但解開是 MAX_PIXELS 以上的像素：要在解碼前就拒絕
    side = int(MAX_PIXELS**0.5) + 1
    bomb = io.BytesIO()
    Image.new("1", (side, side)).save(bomb, "PNG")
    assert len(bomb.getvalue()) < 100_000
    assert "太大" in dc.bot.set_avatar("discord:42", "凜", bomb.getvalue())

    gif = io.BytesIO()
    Image.new("P", (64, 64)).save(gif, "GIF")
    assert "無法讀取" in dc.bot.set_avatar("discord:42", "凜", gif.getvalue())

    assert dc.bot.icons("discord:42")["凜"] == before
    assert all(path.name.startswith("auto-") for path in (tmp_path / "avatars").iterdir())


def test_identicon_is_deterministic(tmp_path):
    from line_bot.avatars import identicon

    assert identicon("久遠", tmp_path) == identicon("久遠", tmp_path) != identicon("凜", tmp_path)


def test_avatar_command_registered(tmp_path):
    dc, _ = make(tmp_path)
    cmd = dc.tree.get_command("avatar")
    assert [p.display_name for p in cmd.parameters] == ["角色", "圖片"]


def test_discord_passes_display_name(tmp_path):
    dc, ch = make(tmp_path)

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        await dc.handle(ch, "早安", FakeUser())

    asyncio.run(run())
    s = dc.bot.stories.active("discord:42")
    assert [m.text for _, m in dc.bot.stories.unsummarized(s.id)][-2] == "kenny：早安"
    assert dc.tree.get_command("name") is not None


def test_no_allowlist_lets_everyone_through(tmp_path):
    dc, ch = make(tmp_path)
    asyncio.run(dc.handle(ch, "/list", Stranger()))
    assert "劇本列表" in ch.log[0][3]


def test_allowlist_lets_listed_user_through_anywhere(tmp_path):
    dc, ch = make(tmp_path, allowed_users=frozenset({7}))
    asyncio.run(dc.handle(ch, "/list", FakeUser()))
    ch.guild = FakeGuild(500)
    asyncio.run(dc.handle(ch, "/list", FakeUser()))
    assert len(ch.log) == 2 and all("劇本列表" in entry[3] for entry in ch.log)


def test_allowlist_refuses_stranger_in_dm_with_their_id(tmp_path):
    dc, ch = make(tmp_path, allowed_users=frozenset({7}))

    async def run():
        await dc.handle(ch, "/play s", Stranger())
        await dc.handle(ch, "早安", Stranger())
        await dc.picture("avatar", ch, "凜", [], Stranger())

    asyncio.run(run())
    assert len(ch.log) == 3
    assert all(kind == "bot" and "ID：99" in text and "劇本" not in text for kind, _, _, text, _ in ch.log)
    assert dc.bot.stories.active("discord:42") is None


def test_allowlist_ignores_stranger_in_guild(tmp_path):
    dc, ch = make(tmp_path, allowed_users=frozenset({7}))
    ch.guild = FakeGuild(500)

    async def run():
        await dc.handle(ch, "/play s", Stranger())
        await dc.picture("avatar", ch, "凜", [], Stranger())

    asyncio.run(run())
    assert ch.log == [] and dc.bot.stories.active("discord:42") is None


def test_guild_allowlist_covers_its_members_only(tmp_path):
    dc, ch = make(tmp_path, allowed_guilds=frozenset({500}))
    ch.guild = FakeGuild(500)
    asyncio.run(dc.handle(ch, "/list", Stranger()))
    assert "劇本列表" in ch.log[0][3]

    other = FakeChannel(43)
    other.guild = FakeGuild(501)
    dm = FakeChannel(44)

    async def run():
        await dc.handle(other, "/list", Stranger())
        await dc.handle(dm, "/list", Stranger())

    asyncio.run(run())
    assert other.log == []
    assert len(dm.log) == 1 and "ID：99" in dm.log[0][3]


def test_settings_parse_discord_allowlists(monkeypatch):
    from line_bot.config import Settings

    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USERS", "DISCORD_ALLOWED_USERS", "DISCORD_ALLOWED_GUILDS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "token")
    s = Settings.from_env()
    assert s.discord_allowed_users == frozenset() and s.discord_allowed_guilds == frozenset()

    monkeypatch.setenv("DISCORD_ALLOWED_USERS", " 7, 8 ,")
    monkeypatch.setenv("DISCORD_ALLOWED_GUILDS", "500")
    s = Settings.from_env()
    assert s.discord_allowed_users == frozenset({7, 8}) and s.discord_allowed_guilds == frozenset({500})

    monkeypatch.setenv("DISCORD_ALLOWED_GUILDS", "my-server")
    with pytest.raises(RuntimeError, match="DISCORD_ALLOWED_GUILDS"):
        Settings.from_env()


class DropsMidStream(StreamLLM):
    def stream(self, system, history):
        yield "[旁白] 雨停了。\n[久遠] 「你"
        raise RuntimeError("connection reset")


def test_retry_retracts_the_old_reply_after_the_new_one(tmp_path):
    dc, ch = make(tmp_path)

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        await dc.handle(ch, "早安", FakeUser())
        old = list(ch.log[-3:])
        await dc.handle(ch, "/retry", FakeUser())
        return old

    old = asyncio.run(run())
    assert ch.log.deleted == old and [e[3] for e in ch.log[-3:]] == ["夜深了。", "「學弟。」", "「哼。」"]


def test_interrupted_turn_retracts_what_was_already_sent(tmp_path):
    dc, ch = make(tmp_path)

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        dc.bot.replies.llm = DropsMidStream()
        await dc.handle(ch, "早安", FakeUser())

    asyncio.run(run())
    assert [e[3] for e in ch.log.deleted] == ["雨停了。"] and "回覆中斷了" in ch.log[-1][3]


def test_send_failure_mid_stream_retracts_what_went_out(tmp_path):
    dc, ch = make(tmp_path)
    webhook = FakeWebhook(ch.log)

    async def same_webhook(channel):
        return webhook

    class LongFirstBeat(StreamLLM):
        def stream(self, system, history):
            yield "[旁白] " + "長" * (MAX_TEXT + 10) + "\n[久遠] 「"
            yield "學弟。」"

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        before = list(ch.log)
        dc.bot.replies.llm = LongFirstBeat()
        # 旁白那段拆成兩則，第二則送不出去
        webhook.send = fail_on(webhook.send, 2)
        dc._webhook = same_webhook
        await dc.handle(ch, "早安", FakeUser())
        return before

    before = asyncio.run(run())
    # 已送出的那則收回；不重跑一次 LLM 再送一遍
    assert [e[3] for e in ch.log.deleted] == ["長" * MAX_TEXT]
    assert ch.log[: len(before)] == before and len(ch.log) == len(before) + 1 and "回覆中斷了" in ch.log[-1][3]


def test_deleting_your_own_message_takes_back_the_reply(tmp_path):
    from types import SimpleNamespace

    dc, ch = make(tmp_path)
    said = SimpleNamespace(author=SimpleNamespace(bot=False, id=7, display_name="kenny"), webhook_id=None, content="早安", attachments=[], channel=ch)

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        before = list(ch.log)
        await dc.client.on_message(said)
        assert len(ch.log) > len(before)
        await dc.client.on_message_delete(said)
        return before

    before = asyncio.run(run())
    assert ch.log == before


def http_error(kind, status):
    return kind(SimpleNamespace(status=status, reason=""), "")


@pytest.mark.parametrize(
    "error, refused",
    [
        (http_error(discord.Forbidden, 403), True),
        (http_error(discord.HTTPException, 400), True),
        (http_error(discord.HTTPException, 429), False),
        (http_error(discord.DiscordServerError, 503), False),
        (aiohttp.ServerDisconnectedError(), False),
        (TimeoutError(), False),
    ],
    ids=["403", "400", "429", "503", "disconnected", "timeout"],
)
def test_only_an_answer_from_discord_counts_as_refused(tmp_path, error, refused):
    channel, *_ = make(tmp_path)
    assert channel.refused(error) is refused
