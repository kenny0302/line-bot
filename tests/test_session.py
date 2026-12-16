"""ChannelSession 在 Platform 這個 seam 上的行為：失敗之後，畫面和故事要對得上。"""

import asyncio
import contextlib

import pytest
from support import fail_on, make_bot

from line_bot.bot import Player
from line_bot.card import Card
from line_bot.session import ChannelSession
from line_bot.store import StoryStore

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
        return "c"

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
    help_text = play("/ping")[-1]
    assert play("/retry") == [help_text, "2上", "2下"]
