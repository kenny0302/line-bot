"""/retry：對上一段回覆不滿意時重新生成。"""

from concurrent.futures import Future

import pytest

from line_bot.bot import CONTINUE, NO_RETRY, NO_STORY, Bot
from line_bot.content import Character, Scenario
from line_bot.memory import NullMemory
from line_bot.store import StoryStore
from line_bot.story import Beat

FIRST = "[旁白] 夜深了。\n[久遠] 「學弟。」"
SECOND = "[旁白] 雨停了。\n[久遠] 「你回來了。」\n[凜] 「哼。」"


class ScriptedLLM:
    """依序回傳預先寫好的回覆；記下每次收到的歷史。"""

    def __init__(self, *replies):
        self.replies, self.histories, self.fail = list(replies), [], None

    def stream(self, system, history):
        self.histories.append([m.text for m in history])
        if self.fail:
            raise self.fail
        reply = self.replies.pop(0)
        for i in range(0, len(reply), 3):
            yield reply[i : i + 3]

    def chat(self, system, history):
        return "".join(self.stream(system, history))


class RecordingMemory(NullMemory):
    def __init__(self):
        self.added: list[list[str]] = []

    def add(self, chat_id, story_id, messages):
        self.added.append([m.text for m in messages])


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)
        f = Future()
        f.set_result(None)
        return f


def make(tmp_path, llm, memory=None):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    b = Bot(llm, StoryStore(tmp_path / "s.db"), memory or NullMemory(), SyncExecutor())
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    return b


def saved(b):
    s = b.stories.active("c")
    return [m.text for _, m in b.stories.unsummarized(s, 50)]


def test_retry_replaces_the_last_reply_and_keeps_what_the_player_said(tmp_path):
    llm = ScriptedLLM(FIRST, SECOND)
    b = make(tmp_path, llm)
    b.respond("早安", "c")
    assert saved(b) == ["[久遠] 開場", "早安", FIRST]

    beats = b.respond("/retry", "c")

    assert beats == [Beat("旁白", "雨停了。"), Beat("久遠", "「你回來了。」"), Beat("凜", "「哼。」")]
    assert saved(b) == ["[久遠] 開場", "早安", SECOND]
    # 重新生成時模型看不到被取代的那段，最後一則仍是玩家原本的話
    assert FIRST not in llm.histories[1] and llm.histories[1][-1].endswith("早安")


@pytest.mark.parametrize("alias", ["/regen", "/reroll", "/RETRY"])
def test_retry_aliases(tmp_path, alias):
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND))
    b.respond("早安", "c")
    b.respond(alias, "c")
    assert saved(b)[-1] == SECOND


def test_retry_works_after_continue(tmp_path):
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND))
    b.respond("/continue", "c")
    b.respond("/retry", "c")
    assert saved(b) == ["[久遠] 開場", CONTINUE, SECOND]


def test_retry_can_be_repeated(tmp_path):
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND, "[久遠] 「第三版。」"))
    b.respond("早安", "c")
    b.respond("/retry", "c")
    b.respond("/retry", "c")
    assert saved(b) == ["[久遠] 開場", "早安", "[久遠] 「第三版。」"]


def test_nothing_to_retry_before_the_first_turn(tmp_path):
    called = []
    b = make(tmp_path, ScriptedLLM())
    beats = b.respond("/retry", "c", on_replace=lambda: called.append(1))
    # 開場白不是對玩家的回覆，不能重新生成
    assert beats == [Beat(None, NO_RETRY)] and called == []
    assert saved(b) == ["[久遠] 開場"]


def test_retry_without_a_story(tmp_path):
    b = Bot(ScriptedLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), SyncExecutor())
    assert b.respond("/retry", "c") == [Beat(None, NO_STORY)]


def test_failed_retry_keeps_the_old_reply(tmp_path):
    called = []
    llm = ScriptedLLM(FIRST)
    b = make(tmp_path, llm)
    b.respond("早安", "c")
    llm.fail = RuntimeError("upstream down")

    beats = b.respond("/retry", "c", emit=lambda beats: called.append(beats), on_replace=lambda: called.append("replace"))

    assert "暫時無法回應" in beats[0].text
    # 沒有任何新內容送出：不通知平台收回舊訊息，故事裡也仍是舊回覆
    assert called == [] and saved(b) == ["[久遠] 開場", "早安", FIRST]


def test_on_replace_fires_once_before_the_first_new_beat(tmp_path):
    events = []
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND))
    b.respond("早安", "c")

    rest = b.respond("/retry", "c", emit=lambda beats: events.append(beats[0].text), on_replace=lambda: events.append("replace"))

    assert events == ["replace", "雨停了。", "「你回來了。」"]
    assert rest == [Beat("凜", "「哼。」")]


def test_on_replace_fires_when_nothing_was_streamed(tmp_path):
    events = []
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND))
    b.respond("早安", "c")
    # 沒有 emit：整段一次回傳，平台要在送出前先收回舊的
    b.respond("/retry", "c", on_replace=lambda: events.append("replace"))
    assert events == ["replace"]


def test_on_replace_is_not_used_for_ordinary_turns(tmp_path):
    events = []
    b = make(tmp_path, ScriptedLLM(FIRST))
    b.respond("早安", "c", on_replace=lambda: events.append("replace"))
    assert events == []


def test_replaced_turn_is_memorized_again(tmp_path):
    mem = RecordingMemory()
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND), mem)
    b.respond("早安", "c")
    # 第一輪整理時連開場白一起送
    assert mem.added == [["[久遠] 開場", "早安", FIRST]]

    b.respond("/retry", "c")

    # 舊回覆已整理進記憶：把這一輪用新回覆再整理一次，否則記憶裡只有被取代的版本
    assert mem.added[-1] == ["早安", SECOND]
    s = b.stories.active("c")
    assert b.stories.unmemorized(s.id, 10) == []


def test_rewind_memorized_never_moves_forward(tmp_path):
    b = make(tmp_path, ScriptedLLM(FIRST))
    b.respond("早安", "c")
    s = b.stories.active("c")
    b.stories.update_memorized(s.id, 1)
    b.stories.rewind_memorized(s.id, 99)
    assert b.stories.get(s.id).memorized_upto == 1
    b.stories.rewind_memorized(s.id, 0)
    assert b.stories.get(s.id).memorized_upto == 0


def test_retry_is_listed_as_a_command():
    from line_bot.bot import COMMANDS, HELP_TEXT

    assert "retry" in COMMANDS and "/retry" in HELP_TEXT
