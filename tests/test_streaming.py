from concurrent.futures import Future

import pytest

from line_bot.bot import Bot
from line_bot.content import Character, Scenario
from line_bot.memory import NullMemory
from line_bot.store import StoryStore
from line_bot.story import Beat

REPLY = "[旁白] 夜深了。\n[久遠] （抬頭）「學弟。」\n[凜] 「哼。」\n[久遠] 「呼呼呼。」"


class StreamLLM:
    def __init__(self, fail_after=None, failures=None, error=None):
        # failures：前幾次呼叫才失敗（None 表示每次都失敗）
        self.fail_after, self.failures, self.error, self.calls = fail_after, failures, error, 0

    def chat(self, system, history):
        return REPLY

    def stream(self, system, history):
        self.calls += 1
        failing = self.fail_after is not None and (self.failures is None or self.calls <= self.failures)
        for i in range(0, len(REPLY), 3):  # 三個字一塊，模擬串流
            if failing and i >= self.fail_after:
                raise self.error or RuntimeError("connection reset")
            yield REPLY[i : i + 3]


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)
        f = Future()
        f.set_result(None)
        return f


def make(tmp_path, llm=None):
    sc = Scenario("s", "測試", "", [Character("k", "久遠", description="x"), Character("r", "凜", description="y")], opening="[久遠] 開場")
    b = Bot(llm or StreamLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), SyncExecutor())
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    return b


def run(b, text="嗨"):
    emitted: list[list[Beat]] = []
    rest = b.respond(text, "c", emit=emitted.append)
    return emitted, rest


def test_stream_sends_each_beat_as_soon_as_it_is_complete(tmp_path):
    emitted, rest = run(make(tmp_path))
    assert emitted == [[Beat("旁白", "夜深了。")], [Beat("久遠", "（抬頭）「學弟。」")], [Beat("凜", "「哼。」")]]
    assert rest == [Beat("久遠", "「呼呼呼。」")]




def test_stream_saves_full_reply(tmp_path):
    b = make(tmp_path)
    run(b)
    s = b.stories.active("c")
    assert [m.text for _, m in b.stories.unsummarized(s, 10)][-2:] == ["嗨", REPLY]


def test_interrupted_stream_is_not_saved(tmp_path):
    b = make(tmp_path, StreamLLM(fail_after=20))
    emitted, rest = run(b)
    assert emitted  # 已經送出部分段落
    assert "回覆中斷" in rest[0].text
    s = b.stories.active("c")
    assert [m.text for _, m in b.stories.unsummarized(s, 10)] == ["[久遠] 開場"]


def test_failure_before_any_beat_is_a_normal_error(tmp_path):
    llm = StreamLLM(fail_after=0)
    emitted, rest = run(make(tmp_path, llm))
    assert emitted == [] and "暫時無法回應" in rest[0].text
    assert llm.calls == 2  # 重試一次後才放棄


def test_stream_that_drops_before_any_beat_is_retried_once(tmp_path):
    # 免費模型的上游偶爾一開頭就斷線；還沒送出任何段落，重送一次玩家不會察覺
    llm = StreamLLM(fail_after=3, failures=1)
    b = make(tmp_path, llm)
    emitted, rest = run(b)
    assert llm.calls == 2
    assert len(emitted) == 3 and rest == [Beat("久遠", "「呼呼呼。」")]
    s = b.stories.active("c")
    assert [m.text for _, m in b.stories.unsummarized(s, 10)][-2:] == ["嗨", REPLY]


def test_interrupted_stream_is_not_retried(tmp_path):
    # 已經送出段落就不能重來，否則玩家會看到重複的內容
    llm = StreamLLM(fail_after=20, failures=1)
    emitted, rest = run(make(tmp_path, llm))
    assert llm.calls == 1 and emitted and "回覆中斷" in rest[0].text


def test_refusal_is_not_retried(tmp_path):
    from line_bot.llm import Refused

    llm = StreamLLM(fail_after=0, error=Refused("content_filter"))
    emitted, rest = run(make(tmp_path, llm))
    assert llm.calls == 1 and emitted == [] and "沒辦法寫" in rest[0].text


def test_without_emit_returns_everything_at_once(tmp_path):
    b = make(tmp_path)
    assert len(b.respond("嗨", "c")) == 4
