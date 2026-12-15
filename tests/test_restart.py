"""/restart：重開目前的故事，並刪除舊的那份進度與記憶。"""

import logging
import threading

from line_bot.bot import COMMANDS, HELP_TEXT, NO_STORY
from line_bot.content import Character, Scenario
from line_bot.memory import NullMemory
from line_bot.memory.long_term import Mem0Memory
from line_bot.store import StoryStore
from line_bot.story import Beat
from support import DeferredExecutor, ManualTimers
from support import make_bot as build_bot

REPLY = "[旁白] 夜深了。\n[久遠] 「學弟。」"


class LLM:
    def chat(self, system, history):
        return REPLY

    def stream(self, system, history):
        yield REPLY


class RecordingMemory(NullMemory):
    def __init__(self):
        self.forgotten: list[tuple[str, int]] = []
        self.added: list[tuple[str, int]] = []
        self.fail = None

    def add(self, chat_id, story_id, messages):
        self.added.append((chat_id, story_id))

    def forget(self, chat_id, story_id):
        if self.fail:
            raise self.fail
        self.forgotten.append((chat_id, story_id))


def make(tmp_path, memory=None, **kw):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    b = build_bot(LLM(), StoryStore(tmp_path / "s.db"), memory or NullMemory(), **kw)
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    return b


def saved(b, story=None):
    s = story or b.stories.active("c")
    return [m.text for _, m in b.stories.unsummarized(s, 50)]


def test_restart_asks_for_confirmation_and_changes_nothing(tmp_path):
    mem = RecordingMemory()
    b = make(tmp_path, mem)
    b.respond("早安", "c")
    old = b.stories.active("c")

    (beat,) = b.respond("/restart", "c").beats

    assert beat.speaker is None
    assert "《測試》" in beat.text and "3 則" in beat.text and "/restart 確定" in beat.text
    assert b.stories.active("c").id == old.id and saved(b) == ["[久遠] 開場", "早安", REPLY]
    assert mem.forgotten == []


def test_anything_but_the_confirmation_word_is_not_a_confirmation(tmp_path):
    b = make(tmp_path)
    b.respond("早安", "c")
    old = b.stories.active("c")
    for arg in ("好", "y", "確定嗎"):
        b.respond(f"/restart {arg}", "c")
    assert b.stories.active("c").id == old.id


def test_confirmed_restart_starts_over_and_deletes_the_old_story(tmp_path):
    mem = RecordingMemory()
    b = make(tmp_path, mem)
    b.respond("早安", "c")
    old = b.stories.active("c")

    beats = b.respond("/restart 確定", "c").beats

    new = b.stories.active("c")
    assert new.id != old.id and new.title == old.title and new.card == old.card
    assert new.summary == "" and saved(b) == ["[久遠] 開場"]
    # 回覆：說明＋開場白，跟 /play 一樣從頭開始
    assert beats[0].speaker is None and "重新開始" in beats[0].text and "久遠、凜" in beats[0].text
    assert beats[1:] == [Beat("久遠", "開場")]
    # 舊的那份整個消失：故事、對話、長期記憶
    assert b.stories.get(old.id) is None
    assert [s.id for s in b.stories.list("c")] == [new.id]
    assert b.stories.count_messages(old.id) == 0
    assert mem.forgotten == [("c", old.id)]


def test_confirmation_words(tmp_path):
    for word in ("確定", "confirm", "YES"):
        b = make(tmp_path / word)
        old = b.stories.active("c")
        b.respond(f"/restart {word}", "c")
        assert b.stories.active("c").id != old.id


def test_restart_keeps_added_characters(tmp_path):
    b = make(tmp_path)
    s = b.stories.active("c")
    extra = {**s.card["cast"][0], "name": "新角色"}
    b.stories.update_card(s.id, {**s.card, "cast": [*s.card["cast"], extra]})

    beats = b.respond("/restart 確定", "c").beats

    assert "新角色" in beats[0].text
    assert [c["name"] for c in b.stories.active("c").card["cast"]][-1] == "新角色"


def test_restart_leaves_other_stories_alone(tmp_path):
    b = make(tmp_path)
    b.respond("早安", "c")
    first = b.stories.active("c")
    b.respond("/play s", "c")  # 同一個聊天的第二個故事
    b.respond("/play s", "other")  # 別的聊天

    b.respond("/restart 確定", "c")

    assert b.stories.get(first.id) is not None and saved(b, first) == ["[久遠] 開場", "早安", REPLY]
    assert len(b.stories.list("c")) == 2 and len(b.stories.list("other")) == 1


def test_restart_without_a_story(tmp_path):
    b = build_bot(LLM(), StoryStore(tmp_path / "s.db"), NullMemory())
    assert b.respond("/restart 確定", "c").beats == [Beat(None, NO_STORY)]


def test_restart_cancels_pending_memory_work_for_the_old_story(tmp_path):
    mem = RecordingMemory()
    timers = ManualTimers()
    b = make(tmp_path, mem, delay=60, timer=timers)
    b.respond("早安", "c")
    assert len(timers.live) == 1

    b.respond("/restart 確定", "c")

    assert timers.live == []


def test_memory_cleanup_failure_does_not_block_the_restart(tmp_path, caplog):
    mem = RecordingMemory()
    mem.fail = RuntimeError("qdrant locked")
    b = make(tmp_path, mem)
    old = b.stories.active("c")
    with caplog.at_level(logging.ERROR, logger="line_bot.chronicle"):
        beats = b.respond("/restart 確定", "c").beats
    assert b.stories.active("c").id != old.id and "重新開始" in beats[0].text
    assert "memory forget failed" in caplog.text


def test_work_queued_before_a_restart_runs_before_the_memory_is_cleared(tmp_path, caplog):
    mem = RecordingMemory()
    queue = DeferredExecutor()
    b = make(tmp_path, mem, executor=queue)
    queue.run()
    b.respond("早安", "c")  # 記憶整理排進佇列，還沒輪到
    old = b.stories.active("c")
    b.respond("/restart 確定", "c")
    with caplog.at_level(logging.ERROR, logger="line_bot.chronicle"):
        queue.run()
    assert caplog.text == ""
    # 舊故事的整理先跑（故事已刪，不寫任何東西），清除排在它後面
    assert mem.added == [] and mem.forgotten == [("c", old.id)]


def test_mem0_forget_deletes_memories_and_chapter_records():
    class FakeMem:
        def __init__(self):
            self.deleted = []

        def delete_all(self, **scope):
            self.deleted.append(scope)

    m = object.__new__(Mem0Memory)
    m._mem, m._lock = FakeMem(), threading.Lock()
    m.forget("c", 7)
    assert m._mem.deleted == [{"user_id": "c", "run_id": "7"}, {"user_id": "c", "run_id": "7:chapter"}]


def test_restart_is_listed_as_a_command():
    assert "restart" in COMMANDS and COMMANDS["restart"][1] is None
    assert "/restart" in HELP_TEXT
