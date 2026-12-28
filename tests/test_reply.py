"""寫一段劇情回覆：找記憶、邊生成邊送、失敗時怎麼說。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from support import CARD, make_bot

from line_bot.llm import Message, Refused
from line_bot.memory import NullMemory
from line_bot.reply import ReplyWriter
from line_bot.script import CONTINUE, Beat
from line_bot.store import Story, StoryStore
from line_bot.turn import Turn
from line_bot.window import ContextWindow

REPLY = "[旁白] 夜深了。\n[久遠] （抬頭）「學弟。」\n[凜] 「哼。」\n[久遠] 「呼呼呼。」"
BEATS = [Beat("旁白", "夜深了。"), Beat("久遠", "（抬頭）「學弟。」"), Beat("凜", "「哼。」"), Beat("久遠", "「呼呼呼。」")]
STORY = Story(1, "c", "測試", replace(CARD, cast=({"name": "久遠", "description": "x"}, {"name": "凜", "description": "y"})), "", 0, 0)
RECENT = [Message("user", "早"), Message("assistant", "[久遠] 開場" + "。" * 200 + "上一段的結尾")]


class StreamLLM:
    """三個字一塊的串流；前 failures 次（None 是每次）在第 fail_after 個字失敗。"""

    def __init__(self, fail_after=None, failures=None, error=None):
        self.fail_after, self.failures, self.error, self.calls = fail_after, failures, error, 0

    def stream(self, system, history):
        self.calls += 1
        self.said = history[-1].text
        failing = self.fail_after is not None and (self.failures is None or self.calls <= self.failures)
        for i in range(0, len(REPLY), 3):
            if failing and i >= self.fail_after:
                raise self.error or RuntimeError("connection reset")
            yield REPLY[i : i + 3]


class Memory(NullMemory):
    """found、chapters 是每個搜尋字串找得到的東西；broken 時搜尋會失敗。"""

    def __init__(self, found=None, chapters=None, broken=False):
        self.found, self.chapters, self.broken, self.queries = found or {}, chapters or {}, broken, []

    def search(self, chat_id, story_id, query, limit=8):
        self.queries.append((query, limit))
        if self.broken:
            raise RuntimeError("qdrant")
        return self.found.get(query, [])

    def search_chapters(self, chat_id, story_id, query, limit=2):
        return self.chapters.get(query, [])


def write(llm=None, memory=None, story=STORY, emit=None, turn=None, said="嗨", **kw):
    writer = ReplyWriter(llm or StreamLLM(), memory or NullMemory(), ContextWindow(10, None))
    return writer.write(story, RECENT, said, emit, turn or Turn(), **kw)


def streamed(llm=None):
    emitted: list[list[Beat]] = []
    answer, rest = write(llm, emit=emitted.append)
    return emitted, answer, rest


def test_each_beat_is_sent_as_soon_as_it_is_complete():
    assert streamed() == ([[BEATS[0]], [BEATS[1]], [BEATS[2]]], REPLY, [BEATS[3]])


def test_without_emit_everything_is_returned_at_once():
    assert write() == (REPLY, BEATS)


def test_stream_that_drops_before_any_beat_is_retried_once():
    # 免費模型的上游偶爾一開頭就斷線；還沒送出任何段落，重送一次玩家不會察覺
    llm = StreamLLM(fail_after=3, failures=1)
    assert streamed(llm) == ([[BEATS[0]], [BEATS[1]], [BEATS[2]]], REPLY, [BEATS[3]]) and llm.calls == 2
    llm = StreamLLM(fail_after=0)
    emitted, answer, rest = streamed(llm)
    assert (emitted, answer, llm.calls) == ([], None, 2) and "暫時無法回應" in rest[0].text


def test_interrupted_stream_is_not_retried():
    # 已經送出段落就不能重來，否則玩家會看到重複的內容
    llm = StreamLLM(fail_after=20, failures=1)
    emitted, answer, rest = streamed(llm)
    assert (emitted, answer, llm.calls) == ([[BEATS[0]]], None, 1) and "回覆中斷" in rest[0].text


def test_beat_that_could_not_be_sent_is_not_sent_again():
    llm, sent = StreamLLM(), []

    def emit(beats):
        sent.append(beats)
        raise ConnectionError("send failed")

    answer, rest = write(llm, emit=emit)
    assert (sent, answer, llm.calls) == ([[BEATS[0]]], None, 1) and "回覆中斷" in rest[0].text


def test_refusal_is_not_retried():
    llm = StreamLLM(fail_after=0, error=Refused("content_filter"))
    emitted, answer, rest = streamed(llm)
    assert (emitted, answer, llm.calls) == ([], None, 1) and "沒辦法寫" in rest[0].text


def test_empty_reply_is_told_to_the_player():
    llm = SimpleNamespace(stream=lambda system, history: iter(["\n", " "]))
    assert write(llm) == (None, [Beat(None, "（AI 沒有產生回覆）")])


def test_cancelled_turn_says_nothing():
    turn = Turn()
    turn.cancel()
    assert write(turn=turn) == (None, [])


END = RECENT[1].text[-200:]


@pytest.mark.parametrize(("kw", "queries"), [
    ({"said": "kenny：好", "query": "好"}, ["好", END]),
    ({"said": "好"}, ["好", END]),
    # 沒有玩家輸入時，用上一段劇情的結尾去找
    ({"said": CONTINUE}, [END]),
])
def test_player_line_and_previous_reply_are_searched_separately(kw, queries):
    memory = Memory()
    write(memory=memory, **kw)
    assert memory.queries == [(q, 12) for q in queries]


def test_prompt_gets_the_best_of_both_searches():
    memory = Memory(
        {"鑰匙": [f"玩家{n}。" for n in range(12)], END: ["玩家0。", *(f"上文{n}。" for n in range(11))]},
        {"鑰匙": ["章甲", "章乙"], END: ["章丙", "章丁"]},
    )
    llm = StreamLLM()
    write(llm, memory, replace(STORY, summary="前情"), said="鑰匙")
    kept = {"玩家0。", "玩家1。", "上文0。", "玩家2。", "上文1。", "玩家3。", "上文2。", "玩家4。", "上文3。", "玩家5。", "上文4。", "玩家6。", "章甲", "章丙"}
    everything = {*memory.found["鑰匙"], *memory.found[END], "章甲", "章乙", "章丙", "章丁"}
    assert {text for text in everything if text in llm.said} == kept
    # 還沒摘要過就沒有章節紀錄可找
    write(llm, memory, said="鑰匙")
    assert "玩家0。" in llm.said and "章甲" not in llm.said


def test_broken_memory_does_not_stop_the_story():
    assert write(memory=Memory(broken=True))[0] == REPLY


@pytest.mark.parametrize(("fail_after", "saved"), [(None, ["嗨", REPLY]), (20, [])])
def test_only_a_complete_reply_is_saved(tmp_path, fail_after, saved):
    bot = make_bot(StreamLLM(fail_after), StoryStore(tmp_path / "s.db"))
    story = bot.stories.start("c", STORY.card)
    bot.respond("嗨", "c", emit=lambda beats: None)
    assert [m.text for _, m in bot.stories.unsummarized(story.id)] == saved
