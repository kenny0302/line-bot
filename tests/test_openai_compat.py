from concurrent.futures import Future

import pytest

from line_bot import llm
from line_bot.bot import STORY_START, Bot, fit_history
from line_bot.llm import Message
from line_bot.llm.openai_compat import extract_json, no_thinking_body
from line_bot.memory import NullMemory
from line_bot.store import StoryStore


def test_extract_json_handles_think_and_fences():
    assert extract_json('<think>嗯…</think>\n```json\n{"name": "凜"}\n```') == {"name": "凜"}
    assert extract_json('好的：{"a": 1} 以上') == {"a": 1}


def test_no_thinking_body():
    assert no_thinking_body(False) == {"chat_template_kwargs": {"enable_thinking": False}}
    assert no_thinking_body(True) is None


def test_create_requires_settings():
    with pytest.raises(ValueError):
        llm.create("openai_compat", model="m", api_key="k")
    p = llm.create("openai_compat", model="m", api_key="k", base_url="https://x/v1", max_context=12288)
    assert p.max_context == 12288


def test_fit_history_drops_oldest_and_keeps_latest():
    h = [Message("user", "一" * 50), Message("assistant", "二" * 50), Message("user", "三" * 50), Message("assistant", "四" * 50), Message("user", "最新")]
    assert fit_history("系" * 10, h, None) == h
    kept = fit_history("系" * 10, h, 10 + 50 + 2)
    assert [m.text for m in kept] == [STORY_START, "四" * 50, "最新"]
    # 再小也保留最新一則
    assert [m.text for m in fit_history("系" * 100, h, 10)] == ["最新"]


class TinyLLM:
    max_context, max_tokens = 3000, 1000

    def __init__(self):
        self.history, self.summaries = [], 0

    def chat(self, system, history):
        if "前情提要" in system and "小說編輯" in system:
            self.summaries += 1
            return "摘要"
        self.history = list(history)
        return "[旁白] " + "長" * 300


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)
        f = Future()
        f.set_result(None)
        return f


def test_small_context_trims_and_summarizes_by_size(tmp_path):
    from line_bot.content import Character, Scenario

    sc = Scenario("s", "測試", "", [Character("c", "角色", description="設定")], opening="[角色] 開場")
    b = Bot(TinyLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), SyncExecutor(), history_turns=10)
    assert b.budget == 3000 - 1000 - 512
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    for i in range(6):
        b.respond(f"行動{i}", "c")
    assert b.llm.summaries >= 1  # 字數超過門檻就摘要，不必等 20 則
    sent = sum(len(m.text) for m in b.llm.history)
    assert sent <= b.budget


def test_to_traditional():
    from line_bot.llm.openai_compat import to_traditional

    assert to_traditional("推開橡木门") == "推開橡木門"
    assert to_traditional("「誰、誰討厭你了！」呼呼呼") == "「誰、誰討厭你了！」呼呼呼"


def test_limiter_retries_parallel_limit_and_serializes(monkeypatch):
    import threading

    import httpx
    import openai as oa

    from line_bot.llm.openai_compat import Limiter

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            resp = httpx.Response(403, request=httpx.Request("POST", "https://x"))
            raise oa.PermissionDeniedError("exceeded the maximum number of parallel requests", response=resp, body=None)
        return "ok"

    import line_bot.llm.openai_compat as mod

    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert Limiter(1).call(flaky) == "ok" and calls["n"] == 2

    lim, active, peak = Limiter(1), [0], [0]

    def work():
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        threading.Event().wait(0.01)
        active[0] -= 1

    ts = [threading.Thread(target=lim.call, args=(work,)) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert peak[0] == 1


def test_other_403_not_retried():
    import httpx
    import openai as oa

    from line_bot.llm.openai_compat import Limiter

    def denied():
        raise oa.PermissionDeniedError("forbidden", response=httpx.Response(403, request=httpx.Request("POST", "https://x")), body=None)

    with pytest.raises(oa.PermissionDeniedError):
        Limiter(1).call(denied)
