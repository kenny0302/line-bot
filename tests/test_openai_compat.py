import pytest

from line_bot import llm
from line_bot.llm import Message
from line_bot.llm.openai_compat import extract_json, thinking_body


def test_extract_json_handles_fences_and_chatter():
    assert extract_json('\n```json\n{"name": "凜"}\n```') == {"name": "凜"}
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
    # 之後直接用最低強度，不再先撞一次 400；推理的額度另外加，不佔正文的
    assert call(model="m", extra_body={"reasoning": {"enabled": False}}) == "ok"
    assert seen[2:] == [LOW_REASONING]


def test_reasoning_fallback_makes_room_for_the_reasoning():
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    def result(kwargs):
        if kwargs["extra_body"] == {"reasoning": {"enabled": False}}:
            raise bad_request(MANDATORY)
        return NS(choices=[choice("你好")])

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="off")
    p._client, completions = fake_client(result)
    low = OpenAICompat(OPENROUTER, "k", "m", thinking="low").max_tokens
    p.chat("sys", [])
    p.chat("sys", [])
    assert [c["max_tokens"] for c in completions.calls] == [p.max_tokens, low, low]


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
        assert "".join(p.stream("sys", [Message("user", "hi")])) == ""
    assert "finish_reason=length" in caplog.text


def test_normal_reply_is_not_logged_as_empty(caplog):
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m", thinking="off")
    p._client, _ = fake_client([NS(choices=[choice("推開門", None)]), NS(choices=[choice(None, "stop")])])
    with caplog.at_level("WARNING", logger="line_bot.llm.openai_compat"):
        assert "".join(p.stream("sys", [Message("user", "hi")])) == "推開門"
    assert caplog.text == ""


def test_background_provider_shares_the_limit_and_skips_reasoning():
    main = llm.create("openai_compat", "m", "k", base_url=OPENROUTER, thinking="high", max_parallel=1, max_context=20000)
    background = main.for_background(None)
    assert background.limiter is main.limiter
    assert background.model == "m" and background._extra == {"reasoning": {"enabled": False}}
    assert background.max_tokens < main.max_tokens and background.input_budget > main.input_budget
    assert main.for_background("cheap").model == "cheap" and main.model == "m"


def test_claude_background_requests_leave_effort_to_the_model():
    main = llm.create("claude", api_key="k", effort="high")
    background = main.for_background("claude-haiku-5-5")
    assert background._params("s", [], {"format": 1})["output_config"] == {"format": 1}
    assert background.model == "claude-haiku-5-5"
    assert main._params("s", [], {})["output_config"] == {"effort": "high"}


def test_create_requires_settings():
    with pytest.raises(ValueError):
        llm.create("openai_compat", model="m", api_key="k")
    p = llm.create("openai_compat", model="m", api_key="k", base_url="https://x/v1", max_context=12288)
    # 扣掉回覆（含推理）的額度，再留一點餘裕
    assert p.input_budget == 12288 - p.max_tokens - 512
    assert llm.create("openai_compat", model="m", api_key="k", base_url="https://x/v1").input_budget is None
    assert llm.create("claude", api_key="k").input_budget is None


def replies(text, finish="stop", size=1):
    """同一段模型輸出，分別經過 chat 與每 size 個字一塊的 stream。"""
    from types import SimpleNamespace as NS

    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m")
    p._client, _ = fake_client(NS(choices=[choice(text, finish)]))
    whole = p.chat("sys", [])
    chunks = [NS(choices=[choice(text[i : i + size], None)]) for i in range(0, len(text), size)]
    p._client, _ = fake_client([*chunks, NS(choices=[]), NS(choices=[choice(None, finish)])])
    return whole, "".join(p.stream("sys", []))


SCRIPT = "[公主] （拨开头发）「你好。」\n[旁白] 皇后走了"


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
@pytest.mark.parametrize("lead", ["", "<think>头发很干净</think>\n", " <think></think>"])
def test_reply_is_the_same_however_the_model_splits_it(lead, size):
    whole, streamed = replies(lead + SCRIPT, size=size)
    assert whole == streamed.strip() == SCRIPT


@pytest.mark.parametrize("size", [1, 5, 1000])
def test_reasoning_cut_off_by_the_limit_is_not_a_reply(size, caplog):
    assert replies("<think>玩家想要…我應該", "length", size) == ("", "")
    assert caplog.text.count("finish_reason=length") == 2


def test_short_reply_that_could_still_become_a_tag_is_kept():
    assert replies("好") == ("好", "好")
    assert replies("<3") == ("<3", "<3")


def test_filtered_reply_is_a_refusal():
    from types import SimpleNamespace as NS

    from line_bot.llm import Refused
    from line_bot.llm.openai_compat import OpenAICompat

    p = OpenAICompat(OPENROUTER, "k", "m")
    p._client, _ = fake_client(NS(choices=[choice("半", "content_filter")]))
    with pytest.raises(Refused):
        p.chat("sys", [])
    p._client, _ = fake_client([NS(choices=[choice("半。", None)]), NS(choices=[choice(None, "content_filter")])])
    with pytest.raises(Refused):
        list(p.stream("sys", []))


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


def test_thinking_still_gives_the_reader_a_chance_to_stop():
    """推理可能跑一分鐘；期間完全不產出的話，取消後要等它想完才放得掉並行名額。"""
    from line_bot.llm.openai_compat import without_thinking

    assert list(without_thinking(["", "<think>", "嗯", "</think>好"])) == ["", "", "", "好"]


# --- 備援模型 ---

FREE, PAID = "glm:free", "glm"


def unavailable(status):
    import httpx
    import openai as oa

    response = httpx.Response(status, request=httpx.Request("POST", OPENROUTER), json={})
    return (oa.RateLimitError if status == 429 else oa.InternalServerError)("overloaded", response=response, body=None)


@pytest.mark.parametrize("status", [429, 503, 529])
def test_fallback_answers_at_once_only_when_the_main_model_is_unavailable(status, caplog, monkeypatch):
    from types import SimpleNamespace as NS

    from line_bot.llm import openai_compat

    monkeypatch.setattr(openai_compat.time, "sleep", lambda seconds: pytest.fail("不用等"))
    busy = [True, False]

    def answer(kwargs):
        if kwargs["extra_body"] == {"reasoning": {"enabled": False}}:
            raise bad_request(MANDATORY)
        if kwargs["model"] == FREE and busy.pop(0):
            raise unavailable(status)
        return NS(choices=[choice(kwargs["model"])])

    p = llm.create("openai_compat", FREE, "k", base_url=OPENROUTER, thinking="high", fallback=PAID).for_background(None)
    p._client, sent = fake_client(answer)
    with caplog.at_level("INFO", logger="line_bot.llm.openai_compat"):
        assert p.chat("sys", [Message("user", "hi")]) == PAID
    # 用了要付費的模型，log 看得出來
    assert f"這次改用 {PAID}" in caplog.text
    # 下一次仍先用主模型
    assert p.chat("sys", [Message("user", "hi")]) == FREE
    assert [c["model"] for c in sent.calls] == [FREE, FREE, PAID, PAID, FREE]


def test_both_models_busy_waits_and_starts_over(monkeypatch):
    from types import SimpleNamespace as NS

    from line_bot.llm import openai_compat

    waits, answers = [], [unavailable(429), unavailable(429), NS(choices=[choice("嗨", None)])]
    monkeypatch.setattr(openai_compat.time, "sleep", waits.append)

    def answer(kwargs):
        result = answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return [result]

    p = llm.create("openai_compat", FREE, "k", base_url=OPENROUTER, fallback=PAID)
    p._client, sent = fake_client(answer)
    assert "".join(p.stream("sys", [Message("user", "hi")])) == "嗨"
    assert [c["model"] for c in sent.calls] == [FREE, PAID, FREE] and len(waits) == 1


def test_fallback_does_not_hide_a_request_the_service_rejects():
    import openai as oa

    p = llm.create("openai_compat", FREE, "k", base_url=OPENROUTER, fallback=PAID)

    def answer(kwargs):
        raise bad_request("context too long")

    p._client, sent = fake_client(answer)
    with pytest.raises(oa.BadRequestError):
        p.chat("sys", [Message("user", "hi")])
    assert [c["model"] for c in sent.calls] == [FREE]


def test_background_output_has_room_for_a_storyboard_when_the_context_allows():
    def room(context):
        return llm.create("openai_compat", "m", "k", base_url=OPENROUTER, max_context=context).for_background(None).max_tokens

    assert room(None) == room(128000) == 3 * room(12288)


def test_app_passes_the_fallback_to_the_provider(monkeypatch, tmp_path):
    from line_bot import app
    from line_bot.config import Settings

    class Created(Exception):
        pass

    def create(*args, **kwargs):
        raise Created(kwargs["fallback"])

    monkeypatch.setattr(app.llm, "create", create)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("LLM_BASE_URL", OPENROUTER)
    monkeypatch.setenv("LLM_FALLBACK_MODEL", PAID)
    with pytest.raises(Created, match=PAID):
        app.create_app(Settings.from_env())


def test_low_reasoning_is_remembered_for_each_model():
    """只有備援模型不允許關閉推理：主模型之後仍然關閉。"""
    from types import SimpleNamespace as NS

    busy = [True, False]

    def answer(kwargs):
        if kwargs["model"] == FREE and busy.pop(0):
            raise unavailable(429)
        if kwargs["model"] == PAID and kwargs["extra_body"] == {"reasoning": {"enabled": False}}:
            raise bad_request(MANDATORY)
        return NS(choices=[choice("ok")])

    p = llm.create("openai_compat", FREE, "k", base_url=OPENROUTER, thinking="off", fallback=PAID)
    p._client, sent = fake_client(answer)
    for _ in range(2):
        p.chat("sys", [Message("user", "hi")])
    assert [c["model"] for c in sent.calls] == [FREE, PAID, PAID, FREE]
    assert sent.calls[-1]["extra_body"] == {"reasoning": {"enabled": False}}
