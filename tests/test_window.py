"""ContextWindow 的規則，以及它和 Bot、Chronicler 合起來的保證：每一輪不是在前情提要裡，就是在送出的對話裡。"""

import re

import pytest
from support import DeferredExecutor, ManualTimers, Streams, make_bot

from line_bot import records
from line_bot import story as st
from line_bot.card import Card
from line_bot.llm import Message
from line_bot.memory import NullMemory
from line_bot.store import Story, StoryStore
from line_bot.window import STORY_START, ContextWindow

CARD = Card.from_dict({
    "title": "王城",
    "world": "中世紀",
    "user_role": "騎士",
    "cast": [{"name": "公主", "description": "傲嬌"}],
    "opening_scene": "[公主] 開場",
})
STORY = Story(1, "c", "王城", CARD, "", 0)
SYSTEM = len(st.system_prompt(CARD, ""))


def texts(history):
    return [m.text for m in history]


def turns(n, size=50):
    return [Message("user" if i % 2 == 0 else "assistant", f"{i:02d}" + "字" * (size - 2)) for i in range(n * 2)]


def rows(messages):
    return list(enumerate(messages, 1))


def window(room, history_turns=10):
    """扣掉 system 之後還有 room 可用的視窗。"""
    return ContextWindow(history_turns, SYSTEM + room)


def test_unlimited_window_sends_everything():
    recent = turns(30)
    _, history = ContextWindow(10, None).prompt(STORY, recent, "最新", ["記憶"], ["章節"])
    assert history[:-1] == recent
    assert "記憶" in history[-1].text and "章節" in history[-1].text and history[-1].text.endswith("最新")


def test_memories_give_way_before_the_conversation_does():
    recent = turns(2)
    room = 200 + len(STORY_START) + 2
    _, history = window(room).prompt(STORY, recent, "最新", ["記憶"], ["章節"])
    assert texts(history) == [*texts(recent), "最新"]


def test_memories_are_added_by_rank_while_they_fit():
    memories = ["甲" * 30, "乙" * 500, "丙" * 30]
    _, history = window(300).prompt(STORY, [], "最新", memories, ["章" * 400])
    said = history[-1].text
    assert "甲" in said and "丙" in said and "乙" not in said and "章章" not in said


def test_oldest_turns_are_dropped_only_when_nothing_else_fits(caplog):
    _, history = window(115).prompt(STORY, turns(2), "最新", ["記憶"], [])
    assert [t[:2] for t in texts(history)] == ["02", "03", "最新"]
    assert "少送最舊的 2 則" in caplog.text
    # 再小也保留玩家這一句
    assert texts(ContextWindow(10, 5).prompt(STORY, turns(2), "最新", [], [])[1]) == ["最新"]


def test_history_always_starts_with_the_player():
    _, history = ContextWindow(10, None).prompt(STORY, [Message("assistant", "開場")], "早安", [], [])
    assert texts(history) == [STORY_START, "開場", "早安"]


def test_folding_by_count_when_unlimited():
    w = ContextWindow(2, None)
    assert w.to_fold(STORY, rows(turns(4))) == []
    assert [i for i, _ in w.to_fold(STORY, rows(turns(5)))] == [1, 2, 3, 4, 5, 6]


def test_folding_by_size_leaves_room_for_the_next_turns():
    w = window(1000)
    assert w.to_fold(STORY, rows(turns(6))) == []
    assert [i for i, _ in w.to_fold(STORY, rows(turns(7)))] == list(range(1, 9))


def test_the_last_turn_is_never_folded():
    backlog = rows(turns(2, size=400))
    assert [i for i, _ in window(1000).to_fold(STORY, backlog)] == [1, 2]
    assert window(1000).to_fold(STORY, backlog[2:]) == []


def test_a_large_backlog_is_folded_in_requests_that_fit():
    budget = SYSTEM + 1000
    w, backlog, done = ContextWindow(10, budget), rows(turns(60)), 0
    while batch := w.to_fold(STORY, backlog[done:]):
        assert len(records.summary_request("", [m for _, m in batch])) <= budget
        assert batch[0][0] == done + 1
        done = batch[-1][0]
    assert 100 < done < len(backlog)


class Recorder(Streams):
    """記下每次送出的內容；摘要把讀到的玩家句子編號抄進前情提要，才看得出哪一輪在裡面。"""

    def __init__(self, budget, reply=300):
        self.input_budget, self.reply = budget, reply
        self.sent, self.requests, self.fail = [], [], False

    def chat(self, system, history):
        text = system + "".join(texts(history))
        self.requests.append(len(text))
        if system == records.SUMMARY_SYSTEM:
            if self.fail:
                raise ConnectionError("busy")
            return "".join(sorted(set(re.findall(r"#\d\d\d", text))))
        if system == records.CHAPTER_SYSTEM:
            return "章" * 400
        self.sent.append(text)
        return "[公主] " + "話" * self.reply


class FullMemory(NullMemory):
    def search(self, chat_id, story_id, query, limit=8):
        return [f"{i}" + "憶" * 40 for i in range(limit)]

    def search_chapters(self, chat_id, story_id, query, limit=2):
        return [f"{i}" + "章" * 400 for i in range(limit)]


BUDGET = 12288 - 4096 - 512


@pytest.mark.parametrize("reply", [60, 320, 600, 1000])
@pytest.mark.parametrize("budget", [BUDGET, None])
@pytest.mark.parametrize("pause", [False, True])
def test_every_turn_is_in_the_recap_or_in_the_prompt(tmp_path, reply, budget, pause):
    llm, timers = Recorder(budget, reply), ManualTimers()
    b = make_bot(llm, StoryStore(tmp_path / "s.db"), FullMemory(), delay=60, timer=timers)
    b.stories.start("c", CARD)
    for i in range(40):
        b.respond(f"#{i:03d}", "c")
        if pause:
            timers.fire()
        missing = [j for j in range(i + 1) if f"#{j:03d}" not in llm.sent[-1]]
        assert not missing, f"第 {i} 輪看不到第 {missing} 輪"
    if budget:
        assert max(llm.requests) <= budget


def test_backlog_from_failed_summaries_is_caught_up(tmp_path):
    llm, timers = Recorder(BUDGET, 600), ManualTimers()
    b = make_bot(llm, StoryStore(tmp_path / "s.db"), delay=60, timer=timers)
    b.stories.start("c", CARD)
    llm.fail = True
    for i in range(30):
        b.respond(f"#{i:03d}", "c")
    llm.fail = False
    b.respond("#030", "c")
    b.respond("#031", "c")
    assert all(f"#{i:03d}" in llm.sent[-1] for i in range(32))
    assert max(llm.requests) <= BUDGET


def test_waiting_summary_does_not_hold_up_memory_until_idle(tmp_path):
    llm, timers, queue = Recorder(BUDGET, 600), ManualTimers(), DeferredExecutor()
    b = make_bot(llm, StoryStore(tmp_path / "s.db"), delay=60, timer=timers, executor=queue)
    b.stories.start("c", CARD)
    while not queue.pending:
        b.respond("#001", "c")
    # 前情提要不等閒置；長期記憶照舊等
    assert len(timers.live) == 1
    queue.run()
    s = b.stories.active("c")
    assert s.summarized_upto > 0 and s.memorized_upto == 0


def test_chapter_is_tried_again_once(tmp_path):
    class Flaky(Recorder):
        chapters = 0

        def chat(self, system, history):
            if system == records.CHAPTER_SYSTEM:
                self.chapters += 1
                if self.chapters == 1:
                    raise ConnectionError("busy")
            return super().chat(system, history)

    class Filed(NullMemory):
        def __init__(self):
            self.filed = []

        def add_chapter(self, chat_id, story_id, text):
            self.filed.append(text)

    memory = Filed()
    b = make_bot(Flaky(None), StoryStore(tmp_path / "s.db"), memory, history_turns=1)
    b.stories.start("c", CARD)
    b.respond("#001", "c")
    assert memory.filed == []
    b.respond("#002", "c")
    assert memory.filed == ["章" * 400]
