"""ChannelSession 在 Platform 這個 seam 上的行為：失敗之後，畫面和故事要對得上。"""

import asyncio
import contextlib
import threading

import pytest
from support import fail_on, make_bot

from line_bot.bot import Picture, Player
from line_bot.card import Card
from line_bot.session import ChannelSession
from line_bot.store import StoryStore
from line_bot.turn_queue import WORKERS

CARD = Card.from_dict({
    "title": "王城", "world": "", "user_role": "", "cast": [{"name": "公主", "description": "傲嬌"}], "opening_scene": "",
})


class Screen:
    """只有一個聊天室的平台；shown 是畫面上現在看得到的訊息。"""

    name = "fake"

    def __init__(self):
        self.shown: dict[int, str] = {}
        self.count = 0

    def chat_id(self, place):
        return place or "c"

    def is_private(self, place):
        return True

    def permitted(self, place, player):
        return True

    @contextlib.asynccontextmanager
    async def typing(self, place):
        yield

    async def post(self, text):
        self.count += 1
        self.shown[self.count] = text
        return self.count

    async def send(self, place, beats, sent=None):
        for beat in beats:
            ref = await self.post(beat.text)
            if sent is not None:
                sent.append(ref)

    async def delete(self, place, sent):
        for ref in sent:
            del self.shown[ref]


class Numbered:
    """第 n 次生成的回覆是「n上」「n下」兩段，前一段會串流送出。"""

    n = 0

    def stream(self, system, history):
        self.n += 1
        yield f"[旁白] {self.n}上\n[公主] {self.n}下"

    def chat(self, system, history):
        return ""


@pytest.fixture
def play(tmp_path):
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"))
    bot.stories.start("c", CARD)
    screen = Screen()
    session = ChannelSession(bot, screen)

    def run(text, fail_at=None):
        """送出一句話；fail_at 是這一輪第幾則訊息送不出去。回傳畫面上的訊息。"""
        post = screen.post
        if fail_at:
            screen.post = fail_on(post, fail_at)
        asyncio.run(session.handle(None, text, Player("1", "kenny")))
        screen.post = post
        return list(screen.shown.values())

    return run


def test_retry_replaces_the_last_reply(play):
    assert play("早安") == ["1上", "1下"]
    assert play("走吧") == ["1上", "1下", "2上", "2下"]
    assert play("/retry") == ["1上", "1下", "3上", "3下"]


def test_retry_after_the_last_beat_was_lost_takes_back_that_reply_only(play):
    play("早安")
    # 這一輪已經存檔，只是最後一段沒送出去
    assert play("走吧", fail_at=2) == ["1上", "1下", "2上"]
    assert play("/retry") == ["1上", "1下", "3上", "3下"]


def test_retry_that_was_half_sent_is_cleaned_up_by_the_next_one(play):
    play("早安")
    assert play("/retry", fail_at=2) == ["1上", "1下", "2上"]
    assert play("/retry") == ["3上", "3下"]


def test_notices_do_not_change_what_retry_takes_back(play):
    play("早安")
    help_text = play("/help")[-1]
    assert play("/retry") == [help_text, "2上", "2下"]


# --- 排隊 ---

KENNY = Player("1", "kenny")


class Stuck(Numbered):
    """每次生成都等到 go 之後才寫。"""

    def __init__(self):
        self.started, self.go = threading.Event(), threading.Event()

    def stream(self, system, history):
        self.started.set()
        self.go.wait(5)
        yield from super().stream(system, history)


def crowded(tmp_path, llm):
    bot = make_bot(llm, StoryStore(tmp_path / "s.db"))
    bot.stories.start("c", CARD)
    return bot, ChannelSession(bot, Screen())


def test_a_long_queue_holds_up_neither_undo_nor_other_chats(tmp_path):
    llm = Stuck()
    bot, session = crowded(tmp_path, llm)

    async def run():
        queued = [asyncio.create_task(session.handle(None, f"第{i}句", KENNY)) for i in range(WORKERS + 8)]
        while not llm.started.is_set():
            await asyncio.sleep(0.01)
        try:
            await asyncio.wait_for(session.handle("別的聊天", "/help", KENNY), 2)
            for _ in queued:
                await asyncio.wait_for(session.handle(None, "/undo", KENNY), 2)
            # 模型還沒寫半個字，全部都已經收回
            await asyncio.wait_for(asyncio.gather(*queued), 2)
        finally:
            llm.go.set()

    asyncio.run(run())
    assert bot.stories.count_messages(bot.stories.active("c").id) == 0


def png():
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (300, 400), "red").save(out, "PNG")
    return out.getvalue()


def test_what_can_and_cannot_be_done_while_a_reply_is_written(tmp_path):
    llm = Stuck()
    bot, session = crowded(tmp_path, llm)
    bot.avatar_dir = tmp_path / "avatars"
    done = []

    async def run():
        writing = asyncio.create_task(session.handle(None, "早安", KENNY))
        while not llm.started.is_set():
            await asyncio.sleep(0.01)
        try:
            # 只是查看的指令不用等
            for text in ("/help", "/whoami", "/cast", "/recap", "/name", "/play", "/switch", "/voice", "/mylook"):
                await asyncio.wait_for(session.handle(None, text, KENNY), 2)
            # 會改故事的要等
            change = asyncio.create_task(session.handle(None, Picture("avatar", "公主", 10, picture), KENNY))
            await asyncio.sleep(0.05)
            assert done == ["下載"] and not avatars() and not writing.done()
        finally:
            llm.go.set()
        await asyncio.gather(writing, change)

    async def picture():
        done.append("下載")
        return png()

    def avatars():
        return [name for name, file in bot.stories.active("c").card.avatars().items() if file]

    asyncio.run(run())
    assert avatars() == ["公主"]


def test_new_name_signs_only_what_is_said_after_it(tmp_path):
    llm = Stuck()
    bot, session = crowded(tmp_path, llm)

    async def run():
        turns = [asyncio.create_task(session.handle(None, text, KENNY)) for text in ("一", "二", "/name 小明", "三")]
        await asyncio.sleep(0.05)
        llm.go.set()
        await asyncio.gather(*turns)

    asyncio.run(run())
    said = [m.text for _, m in bot.stories.active_with_recent("c")[1] if m.role == "user"]
    assert said == ["kenny：一", "kenny：二", "小明：三"]


def test_messages_are_answered_in_the_order_they_arrived(tmp_path):
    bot, session = crowded(tmp_path, Numbered())
    delays = [0.03, 0.01, 0.02, 0]

    @contextlib.asynccontextmanager
    async def typing(place):
        # 「正在輸入」要連網，快慢不一
        await asyncio.sleep(delays.pop(0))
        yield

    session.platform.typing = typing

    async def run():
        await asyncio.gather(*(session.handle(None, text, KENNY) for text in "一二三四"))

    asyncio.run(run())
    said = [m.text for _, m in bot.stories.active_with_recent("c")[1] if m.role == "user"]
    assert said == ["kenny：一", "kenny：二", "kenny：三", "kenny：四"]


def test_message_that_never_got_its_turn_is_not_waited_for(tmp_path):
    bot, session = crowded(tmp_path, Numbered())
    asyncio.run(session.handle(None, "早安", KENNY))
    works = session.platform.typing

    def offline(place):
        raise ConnectionError("typing failed")

    session.platform.typing = offline
    asyncio.run(session.handle(None, "走吧", KENNY))
    session.platform.typing = works
    assert bot.turns.waiting("c") == []
    # 收回的是上一輪，不是那句沒有處理到的話；後面的話也還輪得到
    asyncio.run(session.handle(None, "/undo", KENNY))
    assert bot.stories.active_with_recent("c")[1] == []
    asyncio.run(session.handle(None, "再來", KENNY))
    assert len(bot.stories.active_with_recent("c")[1]) == 2


@pytest.mark.parametrize(
    "name, size, attached, reason",
    [("公主", None, False, "用法"), ("公主", 9 * 1024 * 1024, True, "太大"), ("", 10, True, "用法")],
    ids=["no-image", "too-big", "no-name"],
)
def test_picture_that_cannot_be_used_is_told_without_downloading(tmp_path, name, size, attached, reason):
    bot, session = crowded(tmp_path, Numbered())
    bot.portrait_dir = tmp_path / "portraits"
    fetched = []

    async def fetch():
        fetched.append(True)
        return png()

    asyncio.run(session.handle(None, Picture("portrait", name, size, fetch if attached else None), KENNY))
    assert [reason in text for text in session.platform.shown.values()] == [True]
    assert fetched == [] and bot.stories.active("c").card.portraits() == {}


def test_picture_that_could_not_be_downloaded_is_told(tmp_path):
    bot, session = crowded(tmp_path, Numbered())
    bot.portrait_dir = tmp_path / "portraits"

    async def broken():
        raise ConnectionError("down")

    asyncio.run(session.handle(None, Picture("portrait", "公主", 10, broken), KENNY))
    assert list(session.platform.shown.values()) == ["（圖片下載失敗，請再傳一次）"]
    assert bot.stories.active("c").card.portraits() == {}
