"""OpenAI 相容 API（ArliAI、OpenRouter、NovelAI、vLLM…）。"""

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import openai
from opencc import OpenCC

from . import DEFAULT_THINKING, THINKING_LEVELS, Message, Refused

log = logging.getLogger(__name__)

_THINK = re.compile(r"<think>.*?</think>", re.S)
_S2TW = OpenCC("s2tw")


def to_traditional(text: str) -> str:
    """只轉字形（门→門），不替換用詞；已是繁體的內容不受影響。"""
    return _S2TW.convert(text)


class Limiter:
    """服務商的並行請求上限（例如 ArliAI 免費方案 1 個）：主對話與 mem0 共用，排隊執行並在超限時重試。"""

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

    def wrap(self, fn: Callable) -> Callable:
        return lambda *args, **kwargs: self.call(fn, *args, **kwargs)


BODY_TOKENS = 2048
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


def reasoning_fallback(create: Callable) -> Callable:
    """有些 OpenRouter 模型不允許關閉推理（400 Reasoning is mandatory）：改用最低強度重送，之後都沿用。

    不處理的話，這類模型會把輸出額度全花在思考上，正文是空的。
    """
    low = False

    def call(*args, **kwargs):
        nonlocal low
        if low and kwargs.get("extra_body"):
            kwargs["extra_body"] = LOW_REASONING
        try:
            return create(*args, **kwargs)
        except openai.BadRequestError as e:
            if low or not kwargs.get("extra_body") or "reasoning is mandatory" not in str(e).lower():
                raise
            log.warning("模型不允許關閉推理，改用最低推理強度")
            low = True
            return create(*args, **{**kwargs, "extra_body": LOW_REASONING})

    return call


def extract_json(text: str) -> dict[str, Any]:
    text = _THINK.sub("", text).strip()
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
        traditional: bool = True,
    ):
        if thinking not in THINKING_LEVELS:
            raise ValueError(f"thinking 必須是 {' / '.join(THINKING_LEVELS)}，收到 {thinking!r}")
        # 不用 SDK 自動重試：逾時重送時原請求仍在服務端排隊，會變成兩個並行請求
        self._client = openai.OpenAI(base_url=base_url, api_key=api_key, timeout=600, max_retries=0)
        self.model = model
        # bot 依此裁剪送出的歷史；None 表示不限
        self.max_context = max_context
        # 含推理的額度；bot 也用它估算要留多少 context 給輸出
        self.max_tokens = max_tokens + REASONING_TOKENS[thinking]
        self._extra = thinking_body(thinking, base_url)
        # 每次呼叫才取 self._client，測試可以換掉 client
        self._complete = reasoning_fallback(lambda **kwargs: self._client.chat.completions.create(**kwargs))
        self.limiter = limiter or Limiter(None)
        self._traditional = traditional

    def _warn_empty(self, finish_reason: str | None) -> None:
        # 空回覆時服務端仍回 200，不記下來就看不出原因
        log.warning(
            "LLM 回覆是空的：model=%s finish_reason=%s（length 通常是推理把 max_tokens=%s 用完了）",
            self.model, finish_reason, self.max_tokens,
        )

    def _create(self, system: str, messages: list[dict], **kwargs) -> str:
        resp = self.limiter.call(
            self._complete,
            model=self.model,
            messages=[{"role": "system", "content": system}, *messages],
            max_tokens=self.max_tokens,
            extra_body=self._extra,
            **kwargs,
        )
        choice = resp.choices[0]
        if choice.finish_reason == "content_filter":
            raise Refused("content_filter")
        text = _THINK.sub("", choice.message.content or "").strip()
        if not text:
            self._warn_empty(choice.finish_reason)
        return to_traditional(text) if self._traditional else text

    def chat(self, system: str, history: Sequence[Message]) -> str:
        return self._create(system, [{"role": m.role, "content": m.text} for m in history])

    def stream(self, system: str, history: Sequence[Message]) -> Iterator[str]:
        messages = [{"role": "system", "content": system}, *({"role": m.role, "content": m.text} for m in history)]
        with self.limiter.slot():
            resp = self.limiter.retry(
                self._complete,
                model=self.model,
                messages=messages,
                max_tokens=self.max_tokens,
                extra_body=self._extra,
                stream=True,
            )
            buf, thinking, wrote, finish = "", None, False, None
            for chunk in resp:
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                if choice.finish_reason == "content_filter":
                    raise Refused("content_filter")
                finish = choice.finish_reason or finish
                piece = choice.delta.content or ""
                if thinking is not False:
                    # 開頭的 <think>…</think> 先暫存，結束後才吐出正文
                    buf += piece
                    if thinking is None and len(buf.lstrip()) >= 7:
                        thinking = buf.lstrip().startswith("<think>")
                    if thinking and "</think>" in buf:
                        piece, thinking = buf.split("</think>", 1)[1], False
                    elif thinking is False:
                        piece = buf
                    else:
                        continue
                if piece:
                    wrote = True
                    yield to_traditional(piece) if self._traditional else piece
            if thinking is None and buf:
                wrote = True
                yield to_traditional(buf) if self._traditional else buf
            if not wrote:
                self._warn_empty(finish)

    def structured(self, system: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        messages = [{"role": "user", "content": prompt}]
        try:
            text = self._create(
                system,
                messages,
                response_format={"type": "json_schema", "json_schema": {"name": "result", "schema": schema}},
            )
        except openai.BadRequestError:
            # 不支援 json_schema 的服務：改在提示詞要求 JSON
            hint = f"\n\n只輸出一個符合此 JSON Schema 的 JSON 物件，不要任何其他文字：\n{json.dumps(schema, ensure_ascii=False)}"
            text = self._create(system, [{"role": "user", "content": prompt + hint}])
        return extract_json(text)
