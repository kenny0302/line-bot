import pytest
from support import make_bot as build_bot

from line_bot import llm
from line_bot.bot import STORY_START, fit_history
from line_bot.llm import Message
from line_bot.llm.openai_compat import extract_json, thinking_body
from line_bot.memory import NullMemory
from line_bot.store import StoryStore


def test_extract_json_handles_think_and_fences():
    assert extract_json('<think>嗯…</think>\n```json\n{"name": "凜"}\n```') == {"name": "凜"}
    assert extract_json('好的：{"a": 1} 以上') == {"a": 1}


OPENROUTER = "https://openrouter.ai/api/v1"
MANDATORY = "Reasoning is mandatory for this endpoint and cannot be disabled."


def test_thinking_body_for_vllm_is_on_or_off():
    # vLLM（ArliAI 等）只有開關，沒有強度
    assert thinking_body("off") == {"chat_template_kwargs": {"enable_thinking": False}}
    assert thinking_body("off", "https://api.arliai.com/v1") == {"chat_template_kwargs": {"enable_thinking": False}}
    for level in ("low", "medium", "high"):
        assert thinking_body(level) is None


def test_thinking_body_for_openrouter_carries_effort():
    assert thinking_body("off", OPENROUTER) == {"reasoning": {"enabled": False}}
    for level in ("low", "medium", "high"):
        assert thinking_body(level, OPENROUTER) == {"reasoning": {"effort": level}}


def test_parse_thinking_levels_and_legacy_booleans():
    from line_bot.config import parse_thinking

    assert parse_thinking(None) == "medium" and parse_thinking("") == "medium"
    assert [parse_thinking(v) for v in ("off", "LOW", " medium ", "high")] == ["off", "low", "medium", "high"]
    # 舊設定是布林
    assert [parse_thinking(v) for v in ("false", "0", "no")] == ["off"] * 3
    assert [parse_thinking(v) for v in ("true", "1", "yes")] == ["medium"] * 3
    with pytest.raises(RuntimeError, match="LLM_THINKING"):
        parse_thinking("max")


def test_settings_thinking_defaults_to_medium(monkeypatch):
    from line_bot.config import Settings

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.delenv("LLM_THINKING", raising=False)
    assert Settings.from_env().llm_thinking == "medium"
    monkeypatch.setenv("LLM_THINKING", "off")
    assert Settings.from_env().llm_thinking == "off"


def test_thinking_adds_room_for_reasoning_on_top_of_the_reply():
    from line_bot.llm.openai_compat import OpenAICompat

    sizes = {level: OpenAICompat(OPENROUTER, "k", "m", thinking=level).max_tokens for level in ("off", "low", "medium", "high")}
    assert sizes["off"] == 2048
    assert sizes["off"] < sizes["low"] < sizes["medium"] < sizes["high"]


def test_request_sends_effort_and_enlarged_max_tokens():
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="medium")
    p._client, completions = fake_client(NS(choices=[choice("你好")]))
    assert p.chat("sys", [Message("user", "hi")]) == "你好"
    assert completions.calls[0]["extra_body"] == {"reasoning": {"effort": "medium"}}
    assert completions.calls[0]["max_tokens"] == p.max_tokens > 2048


def test_create_passes_thinking_level():
    p = llm.create("openai_compat", "m", "k", base_url=OPENROUTER, thinking="high")
    assert p._extra == {"reasoning": {"effort": "high"}}
    assert llm.create("openai_compat", "m", "k", base_url=OPENROUTER)._extra == {"reasoning": {"effort": "medium"}}


def bad_request(message: str):
    import httpx
    import openai as oa

    return oa.BadRequestError(message, response=httpx.Response(400, request=httpx.Request("POST", "https://x")), body=None)


def test_reasoning_fallback_switches_to_low_effort_when_reasoning_is_mandatory():
    from line_bot.llm.openai_compat import LOW_REASONING, reasoning_fallback

    seen = []

    def create(**kwargs):
        seen.append(kwargs.get("extra_body"))
        if kwargs.get("extra_body") == {"reasoning": {"enabled": False}}:
            raise bad_request(MANDATORY)
        return "ok"

    call = reasoning_fallback(create)
    assert call(model="m", extra_body={"reasoning": {"enabled": False}}) == "ok"
    assert seen == [{"reasoning": {"enabled": False}}, LOW_REASONING]
    # 之後直接用最低強度，不再先撞一次 400
    assert call(model="m", extra_body={"reasoning": {"enabled": False}}) == "ok"
    assert seen[2:] == [LOW_REASONING]


def test_reasoning_fallback_leaves_other_errors_and_plain_calls_alone():
    import openai as oa

    from line_bot.llm.openai_compat import reasoning_fallback

    def rejects(**kwargs):
        raise bad_request("json_schema is not supported")

    with pytest.raises(oa.BadRequestError):
        reasoning_fallback(rejects)(model="m", extra_body={"reasoning": {"enabled": False}})

    seen = []
    call = reasoning_fallback(lambda **kwargs: seen.append(kwargs) or "ok")
    assert call(model="m", extra_body=None) == "ok" and seen == [{"model": "m", "extra_body": None}]


class FakeCompletions:
    def __init__(self, result):
        self.result, self.calls = result, []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.result(kwargs) if callable(self.result) else self.result


def fake_client(result):
    from types import SimpleNamespace as NS

    completions = FakeCompletions(result)
    return NS(chat=NS(completions=completions)), completions


def choice(content, finish_reason="stop"):
    from types import SimpleNamespace as NS

    return NS(finish_reason=finish_reason, message=NS(content=content), delta=NS(content=content))


def test_openrouter_requests_disable_reasoning_and_fall_back_when_mandatory():
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import LOW_REASONING, OpenAICompat

    def result(kwargs):
        if kwargs["extra_body"] == {"reasoning": {"enabled": False}}:
            raise bad_request(MANDATORY)
        return NS(choices=[choice("你好")])

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="off")
    p._client, completions = fake_client(result)
    assert p.chat("sys", [Message("user", "hi")]) == "你好"
    assert [c["extra_body"] for c in completions.calls] == [{"reasoning": {"enabled": False}}, LOW_REASONING]


def test_empty_reply_is_logged_with_finish_reason(caplog):
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="off")
    p._client, _ = fake_client(NS(choices=[choice("", "length")]))
    with caplog.at_level("WARNING", logger="line_bot.llm.openai_compat"):
        assert p.chat("sys", [Message("user", "hi")]) == ""
    assert "finish_reason=length" in caplog.text

    caplog.clear()
    p._client, _ = fake_client([NS(choices=[choice(None, None)]), NS(choices=[choice(None, "length")])])
    with caplog.at_level("WARNING", logger="line_bot.llm.openai_compat"):
        assert list(p.stream("sys", [Message("user", "hi")])) == []
    assert "finish_reason=length" in caplog.text


def test_normal_reply_is_not_logged_as_empty(caplog):
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="off")
    p._client, _ = fake_client([NS(choices=[choice("推開門", None)]), NS(choices=[choice(None, "stop")])])
    with caplog.at_level("WARNING", logger="line_bot.llm.openai_compat"):
        assert "".join(p.stream("sys", [Message("user", "hi")])) == "推開門"
    assert caplog.text == ""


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


def test_small_context_trims_and_summarizes_by_size(tmp_path):
    from line_bot.content import Character, Scenario

    sc = Scenario("s", "測試", "", [Character("c", "角色", description="設定")], opening="[角色] 開場")
    b = build_bot(TinyLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), history_turns=10)
    assert b.budget == 3000 - 1000 - 512
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    for i in range(6):
        b.respond(f"行動{i}", "c")
    assert b.llm.summaries >= 1  # 字數超過門檻就摘要，不必等 20 則
    sent = sum(len(m.text) for m in b.llm.history)
    assert sent <= b.budget


def test_the_last_turn_is_never_summarized(tmp_path):
    from line_bot.content import Character, Scenario

    class HugeReplies(TinyLLM):
        def chat(self, system, history):
            reply = super().chat(system, history)
            return reply if reply == "摘要" else "[旁白] " + "長" * 900

    sc = Scenario("s", "測試", "", [Character("c", "角色", description="設定")], opening="[角色] 開場")
    b = build_bot(HugeReplies(), StoryStore(tmp_path / "s.db"), NullMemory(), history_turns=10)
    b.library.scenarios.append(sc)
    b.respond("/play s", "c")
    for i in range(3):
        b.respond(f"行動{i}", "c")
    # 一段回覆就超過可用空間的 3 成，仍保留最後一輪原文，/retry 才有東西可改
    s = b.stories.active("c")
    assert b.llm.summaries >= 1
    assert [m.text for _, m in b.stories.unsummarized(s.id, 50)] == ["行動2", "[旁白] " + "長" * 900]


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
