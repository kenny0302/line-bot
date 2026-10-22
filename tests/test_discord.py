import asyncio
from concurrent.futures import Future

import discord

from line_bot.bot import Bot
from line_bot.content import Character, Scenario
from line_bot.discord_channel import MAX_TEXT, DiscordChannel, split_beats
from line_bot.memory import NullMemory
from line_bot.store import StoryStore
from line_bot.story import Beat

REPLY = "[旁白] 夜深了。\n[久遠] 「學弟。」\n[凜] 「哼。」"


class StreamLLM:
    def chat(self, system, history):
        return REPLY

    def stream(self, system, history):
        for i in range(0, len(REPLY), 4):
            yield REPLY[i : i + 4]


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)
        f = Future()
        f.set_result(None)
        return f


class FakeWebhook:
    def __init__(self, log):
        self.log = log

    async def send(self, text, username=None, avatar_url=None, **kw):
        self.log.append(("webhook", username, avatar_url, text, "thread" in kw))


class FakeChannel:
    def __init__(self, cid=42):
        self.id, self.log = cid, []

    async def send(self, text):
        self.log.append(("bot", None, None, text, False))

    def typing(self):
        class Ctx:
            async def __aenter__(self):
                pass

            async def __aexit__(self, *a):
                pass

        return Ctx()


class FakeUser:
    id, display_name = 7, "kenny"


def make(tmp_path):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x", avatar="k.png"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    bot = Bot(StreamLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), SyncExecutor(), library=None,
              public_url="https://bot.example.com")
    bot.library.scenarios.append(sc)
    dc = DiscordChannel(bot, "token")
    ch = FakeChannel()

    async def fake_webhook(channel):
        return FakeWebhook(ch.log)

    dc._webhook = fake_webhook
    return dc, ch


def test_split_beats_respects_discord_limit():
    assert [len(b.text) for b in split_beats([Beat("A", "x" * (MAX_TEXT + 5))])] == [MAX_TEXT, 5]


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
    asyncio.run(dc.handle(ch, "/me", FakeUser()))
    assert ch.log[0][0] == "bot" and "劇本列表" in ch.log[0][3]
    assert ch.log[1] == ("bot", None, None, "名稱：kenny\nID：7", False)


def test_dm_falls_back_to_bold_names(tmp_path):
    dc, ch = make(tmp_path)

    async def no_webhook(channel):
        return None

    dc._webhook = no_webhook
    asyncio.run(dc.send(ch, [Beat("久遠", "「嗨」")], "discord:42"))
    assert ch.log == [("bot", None, None, "**久遠**\n「嗨」", False)]


def test_slash_commands_registered(tmp_path):
    dc, _ = make(tmp_path)
    names = {c.name for c in dc.tree.get_commands()}
    assert {"list", "play", "new", "continue", "switch", "help"} <= names
    play = dc.tree.get_command("play")
    assert [p.display_name for p in play.parameters] == ["編號"]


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
    assert "/avatars/story" in new
    with Image.open(tmp_path / "avatars" / new.rsplit("/", 1)[1]) as im:
        assert im.size == (256, 256) and im.format == "PNG"
    assert "沒有「路人」" in dc.bot.set_avatar("discord:42", "路人", buf.getvalue())
    assert "無法讀取" in dc.bot.set_avatar("discord:42", "凜", b"not an image")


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
    assert [m.text for _, m in dc.bot.stories.unsummarized(s, 10)][-2] == "kenny：早安"
    assert dc.tree.get_command("name") is not None
