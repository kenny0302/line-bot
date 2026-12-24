"""OpenAI 相容 API（ArliAI、OpenRouter、NovelAI、vLLM…）。"""

import base64
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import openai

from . import DEFAULT_THINKING, PICTURE_TIMEOUT, THINKING_LEVELS, Message, Refused

log = logging.getLogger(__name__)

class Limiter:
    """服務商的並行請求上限（例如 ArliAI 免費方案 1 個）：主對話與背景工作共用，排隊執行並在超限時重試。"""

    def __init__(self, max_parallel: int | None):
        self._sem = threading.Semaphore(max_parallel) if max_parallel else None

    @contextmanager
    def slot(self):
        """佔用一個並行名額；串流時要在整個讀取期間持有。"""
        if self._sem is None:
            yield
            return
        with self._sem:
            yield

    def retry(self, fn: Callable, *args, **kwargs):
        for attempt in range(6):
            try:
                return fn(*args, **kwargs)
            except (openai.PermissionDeniedError, openai.RateLimitError) as e:
                if "parallel" not in str(e).lower() and not isinstance(e, openai.RateLimitError):
                    raise
                wait = 2 * (attempt + 1)
                log.warning("LLM 並行數或頻率超限，%ss 後重試：%s", wait, e)
                time.sleep(wait)
        return fn(*args, **kwargs)

    def call(self, fn: Callable, *args, **kwargs):
        with self.slot():
            return self.retry(fn, *args, **kwargs)


BODY_TOKENS = 2048
# context 至少這麼大，才放寬背景工作的輸出上限
ROOMY = 32768
# 推理與正文共用 max_tokens：開啟思考時把上限加大，正文才保有 BODY_TOKENS。
# 實測同一段劇情，中等強度約用 150～1300 個推理 token，不指定強度的模型可到 3700。
REASONING_TOKENS = {"off": 0, "low": 512, "medium": 2048, "high": 6144}


def thinking_body(level: str, base_url: str | None = None) -> dict | None:
    """依思考強度（off / low / medium / high）回傳要附加在請求上的參數。

    OpenRouter 用它自己的 reasoning 參數，可以指定強度；
    vLLM（ArliAI 等）只有開關：關閉時送 chat_template_kwargs，開啟時不送、由模型自己決定。
    """
    openrouter = "openrouter.ai" in (base_url or "")
    if level == "off":
        return {"reasoning": {"enabled": False}} if openrouter else {"chat_template_kwargs": {"enable_thinking": False}}
    return {"reasoning": {"effort": level}} if openrouter else None


LOW_REASONING = {"reasoning": {"effort": "low"}}


def _with_low_reasoning(kwargs: dict) -> dict:
    """改用最低推理強度；原本沒替推理留額度，一併加大上限，正文才不會被擠掉。"""
    out = {**kwargs, "extra_body": LOW_REASONING}
    if "max_tokens" in kwargs:
        out["max_tokens"] = kwargs["max_tokens"] + REASONING_TOKENS["low"]
    return out


def reasoning_fallback(create: Callable) -> Callable:
    """有些 OpenRouter 模型不允許關閉推理（400 Reasoning is mandatory）：改用最低強度重送，之後這個模型都沿用。

    不處理的話，這類模型會把輸出額度全花在思考上，正文是空的。
    """
    low: set[str] = set()

    def call(*args, **kwargs):
        model = kwargs.get("model")
        if model in low and kwargs.get("extra_body"):
            kwargs = _with_low_reasoning(kwargs)
        try:
            return create(*args, **kwargs)
        except openai.BadRequestError as e:
            if model in low or not kwargs.get("extra_body") or "reasoning is mandatory" not in str(e).lower():
                raise
            log.warning("模型不允許關閉推理，改用最低推理強度")
            low.add(model)
            return create(*args, **_with_low_reasoning(kwargs))

    return call


def model_fallback(create: Callable, fallback: str) -> Callable:
    """主模型過載或被限流時，這一次馬上改用 fallback；下一次仍先試主模型。

    不用 OpenRouter 的 models 參數：實測免費模型有空時，它也幾乎都直接選付費的那個。
    """

    def call(**kwargs):
        try:
            return create(**kwargs)
        except (openai.RateLimitError, openai.InternalServerError) as e:
            # fallback 通常要付費，要看得出用了幾次
            log.info("%s 無法使用（%s），這次改用 %s", kwargs["model"], e.status_code, fallback)
            return create(**{**kwargs, "model": fallback})

    return call


def without_thinking(pieces: Iterable[str]) -> Iterator[str]:
    """去掉開頭的 <think>…</think>；思考還沒結束就被截斷時沒有正文。
    思考期間每一段都給空字串，讓讀的人有機會在途中停下來。"""
    tag, buf, body = "<think>", "", False
    for piece in pieces:
        if body:
            yield piece
            continue
        buf += piece
        if not tag.startswith(buf.lstrip()[: len(tag)]):
            body = True
            yield buf
        elif "</think>" in buf:
            body = True
            yield buf.split("</think>", 1)[1]
        else:
            yield ""
    if not body and not buf.lstrip().startswith(tag):
        yield buf


def extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    start, end = text.find("{"), text.rfind("}")
    return json.loads(text[start : end + 1])


class OpenAICompat:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        max_context: int | None = None,
        max_tokens: int = BODY_TOKENS,
        thinking: str = DEFAULT_THINKING,
        limiter: Limiter | None = None,
        fallback: str | None = None,
        timeout: float = 600,
    ):
        if thinking not in THINKING_LEVELS:
            raise ValueError(f"thinking 必須是 {' / '.join(THINKING_LEVELS)}，收到 {thinking!r}")
        # 不用 SDK 自動重試：逾時重送時原請求仍在服務端排隊，會變成兩個並行請求
        self._client = openai.OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=0)
        self._base_url, self._api_key, self._max_context = base_url, api_key, max_context
        self.model = model
        # 含推理的額度
        self.max_tokens = max_tokens + REASONING_TOKENS[thinking]
        self.input_budget = max_context - self.max_tokens - REASONING_TOKENS["low"] if max_context else None
        self._extra = thinking_body(thinking, base_url)
        self._fallback = fallback
        # 每次呼叫才取 self._client，測試可以換掉 client
        self._complete = reasoning_fallback(lambda **kwargs: self._client.chat.completions.create(**kwargs))
        if fallback:
            self._complete = model_fallback(self._complete, fallback)
        self.limiter = limiter or Limiter(None)

    def _warn_empty(self, finish_reason: str | None) -> None:
        # 空回覆時服務端仍回 200，不記下來就看不出原因
        log.warning(
            "LLM 回覆是空的：model=%s finish_reason=%s（length 通常是推理把 max_tokens=%s 用完了）",
            self.model, finish_reason, self.max_tokens,
        )

    def _reply(self, choices: Iterable[tuple[str | None, str | None]]) -> Iterator[str]:
        """把模型的原始輸出（內容、finish_reason）變成給故事用的正文；串流與否都走這裡。"""
        finish = None

        def pieces() -> Iterator[str]:
            nonlocal finish
            for content, reason in choices:
                if reason == "content_filter":
                    raise Refused("content_filter")
                finish = reason or finish
                yield content or ""

        wrote = False
        for text in without_thinking(pieces()):
            wrote = wrote or bool(text.strip())
            yield text
        if not wrote:
            self._warn_empty(finish)

    def _request(self, system: str, messages: list[dict], **kwargs) -> dict:
        return dict(
            model=self.model,
            messages=[{"role": "system", "content": system}, *messages],
            max_tokens=self.max_tokens,
            extra_body=self._extra,
            **kwargs,
        )

    def _create(self, system: str, messages: list[dict], **kwargs) -> str:
        choice = self.limiter.call(self._complete, **self._request(system, messages, **kwargs)).choices[0]
        return "".join(self._reply([(choice.message.content, choice.finish_reason)])).strip()

    def chat(self, system: str, history: Sequence[Message]) -> str:
        return self._create(system, [{"role": m.role, "content": m.text} for m in history])

    def stream(self, system: str, history: Sequence[Message]) -> Iterator[str]:
        messages = [{"role": m.role, "content": m.text} for m in history]
        with self.limiter.slot():
            chunks = self.limiter.retry(self._complete, **self._request(system, messages, stream=True))
            choices = (chunk.choices[0] for chunk in chunks if chunk.choices)
            yield from self._reply((c.delta.content, c.finish_reason) for c in choices)

    def structured(self, system: str, prompt: str, schema: dict[str, Any], picture: bytes | None = None) -> dict[str, Any]:
        def asking(text: str) -> list[dict]:
            if picture is None:
                return [{"role": "user", "content": text}]
            url = f"data:image/jpeg;base64,{base64.b64encode(picture).decode()}"
            return [{"role": "user", "content": [{"type": "text", "text": text}, {"type": "image_url", "image_url": {"url": url}}]}]

        try:
            text = self._create(
                system,
                asking(prompt),
                response_format={"type": "json_schema", "json_schema": {"name": "result", "schema": schema}},
            )
        except openai.BadRequestError:
            # 不支援 json_schema 的服務：改在提示詞要求 JSON
            hint = f"\n\n只輸出一個符合此 JSON Schema 的 JSON 物件，不要任何其他文字：\n{json.dumps(schema, ensure_ascii=False)}"
            text = self._create(system, asking(prompt + hint))
        return extract_json(text)

    def for_background(self, model: str | None) -> "OpenAICompat":
        return self._helper(model, fallback=self._fallback)

    def for_pictures(self, model: str) -> "OpenAICompat":
        return self._helper(model, timeout=PICTURE_TIMEOUT)

    def _helper(self, model: str | None, **options: Any) -> "OpenAICompat":
        # 背景只要結構化的結果；開著推理只會變慢、佔掉輸出額度
        return OpenAICompat(
            self._base_url,
            self._api_key,
            model or self.model,
            max_context=self._max_context,
            # 影片的分鏡比一段劇情長；context 很小的服務要把空間留給輸入
            max_tokens=BODY_TOKENS * (1 if self._max_context and self._max_context < ROOMY else 3),
            thinking="off",
            limiter=self.limiter,
            **options,
        )
