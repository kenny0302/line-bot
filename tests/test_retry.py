"""/retry：對上一段回覆不滿意時重新生成。"""


import pytest
from support import make_bot as build_bot

from line_bot.bot import CONTINUE, NO_RETRY, NO_STORY, Kind, Reply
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

    def add(self, chat_id, story_id, facts, source):
        self.added.append(list(facts))


def make(tmp_path, llm, memory=None):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    b = build_bot(llm, StoryStore(tmp_path / "s.db"), memory or NullMemory())
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    return b


def saved(b):
    s = b.stories.active("c")
    return [m.text for _, m in b.stories.unsummarized(s.id)]


def test_retry_replaces_the_last_reply_and_keeps_what_the_player_said(tmp_path):
    llm = ScriptedLLM(FIRST, SECOND)
    b = make(tmp_path, llm)
    b.respond("早安", "c")
    assert saved(b) == ["[久遠] 開場", "早安", FIRST]

    beats = b.respond("/retry", "c").beats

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
    b = make(tmp_path, ScriptedLLM())
    reply = b.respond("/retry", "c")
    # 開場白不是對玩家的回覆，不能重新生成
    assert reply == Reply([Beat(None, NO_RETRY)], Kind.NOTICE)
    assert saved(b) == ["[久遠] 開場"]


def test_retry_without_a_story(tmp_path):
    b = build_bot(ScriptedLLM(), StoryStore(tmp_path / "s.db"), NullMemory())
    assert b.respond("/retry", "c") == Reply([Beat(None, NO_STORY)], Kind.NOTICE)


def test_failed_retry_keeps_the_old_reply(tmp_path):
    llm = ScriptedLLM(FIRST)
    b = make(tmp_path, llm)
    b.respond("早安", "c")
    llm.fail = RuntimeError("upstream down")

    reply = b.respond("/retry", "c", emit=lambda beats: None)

    assert reply.kind is Kind.FAILED
    assert "暫時無法回應" in reply.beats[0].text and "原本那段回覆保留著" in reply.beats[-1].text
    assert saved(b) == ["[久遠] 開場", "早安", FIRST]


def test_retry_interrupted_mid_stream_keeps_the_old_reply(tmp_path):
    class DropsAfterOneBeat(ScriptedLLM):
        def stream(self, system, history):
            if len(self.histories) == 0:
                yield from super().stream(system, history)
                return
            self.histories.append([m.text for m in history])
            yield "[旁白] 雨停了。\n[久遠] 「你"
            raise RuntimeError("connection reset")

    b = make(tmp_path, DropsAfterOneBeat(FIRST))
    b.respond("早安", "c")
    emitted = []

    reply = b.respond("/retry", "c", emit=emitted.extend)

    # 已經送出一段新內容，但這輪沒有完成：平台要收回那段，故事仍是舊回覆
    assert emitted == [Beat("旁白", "雨停了。")] and reply.kind is Kind.FAILED
    assert saved(b) == ["[久遠] 開場", "早安", FIRST]


def test_successful_retry_says_it_replaces_the_last_reply(tmp_path):
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND))
    assert b.respond("早安", "c").kind is Kind.STORY
    emitted = []

    reply = b.respond("/retry", "c", emit=emitted.extend)

    assert reply.kind is Kind.RETRY
    assert [*emitted, *reply.beats] == [Beat("旁白", "雨停了。"), Beat("久遠", "「你回來了。」"), Beat("凜", "「哼。」")]


def test_replaced_turn_is_memorized_again(tmp_path):
    mem = RecordingMemory()
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND), mem)
    b.respond("早安", "c")
    # 第一輪整理時連開場白一起送
    assert mem.added == [["[久遠] 開場", "[玩家] 早安", FIRST]]

    b.respond("/retry", "c")

    # 舊回覆已整理進記憶：把這一輪用新回覆再整理一次，否則記憶裡只有被取代的版本
    assert mem.added[-1] == ["[玩家] 早安", SECOND]
    s = b.stories.active("c")
    assert b.stories.unmemorized(s.id, 10) == []


def test_retry_while_the_old_reply_is_being_memorized(tmp_path):
    class SlowMemory(RecordingMemory):
        def add(self, chat_id, story_id, facts, source):
            super().add(chat_id, story_id, facts, source)
            if len(self.added) == 1:
                b.respond("/retry", "c")  # 抽取還在進行時，玩家按了 /retry

    mem = SlowMemory()
    b = make(tmp_path, ScriptedLLM(FIRST, SECOND), mem)
    b.respond("早安", "c")

    # 進行中的抽取結束後才倒回進度，新回覆不會被跳過
    assert mem.added == [["[久遠] 開場", "[玩家] 早安", FIRST], ["[玩家] 早安", SECOND]]
    assert b.stories.unmemorized(b.stories.active("c").id, 10) == []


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
