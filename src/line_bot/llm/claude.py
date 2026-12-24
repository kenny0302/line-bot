"""Claude API。"""

import base64
import copy
import json
from collections.abc import Iterator, Sequence
from typing import Any

import anthropic

from . import PICTURE_TIMEOUT, Message, Refused

DEFAULT_MODEL = "claude-opus-5-5"


class Claude:
    # context 有 1M，前情提要會讓對話遠低於這個量
    input_budget = None

    def __init__(self, model: str | None = None, api_key: str | None = None, effort: str | None = None):
        # api_key 為 None 時 SDK 自行讀 ANTHROPIC_API_KEY 等憑證
        self._client = anthropic.Anthropic(api_key=api_key)
        self.model = model or DEFAULT_MODEL
        self.effort: str | None = effort or "medium"

    def _params(self, system: str, messages: list[dict], output_config: dict[str, Any]) -> dict:
        return dict(
            model=self.model,
            max_tokens=16000,
            system=system,
            messages=messages,
            output_config={**({"effort": self.effort} if self.effort else {}), **output_config},
            # 對話只會在尾端追加，自動快取前綴（角色卡 + 歷史）
            cache_control={"type": "ephemeral"},
            # 被安全分類器拒答時由伺服器依類別自動改派其他模型
            fallbacks="default",
            betas=["server-side-fallback-2026-07-01"],
        )

    def _create(self, system: str, messages: list[dict], output_config: dict[str, Any]):
        resp = self._client.beta.messages.create(**self._params(system, messages, output_config))
        if resp.stop_reason == "refusal":
            raise Refused(getattr(resp.stop_details, "category", None))
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def chat(self, system: str, history: Sequence[Message]) -> str:
        return self._create(system, [{"role": m.role, "content": m.text} for m in history], {})

    def stream(self, system: str, history: Sequence[Message]) -> Iterator[str]:
        params = self._params(system, [{"role": m.role, "content": m.text} for m in history], {})
        with self._client.beta.messages.stream(**params) as s:
            yield from s.text_stream
            if s.get_final_message().stop_reason == "refusal":
                raise Refused()

    def structured(self, system: str, prompt: str, schema: dict[str, Any], picture: bytes | None = None) -> dict[str, Any]:
        content: str | list[dict] = prompt
        if picture is not None:
            source = {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(picture).decode()}
            content = [{"type": "image", "source": source}, {"type": "text", "text": prompt}]
        text = self._create(
            system,
            [{"role": "user", "content": content}],
            {"format": {"type": "json_schema", "schema": schema}},
        )
        return json.loads(text)

    def for_background(self, model: str | None) -> "Claude":
        other = copy.copy(self)
        other.model = model or self.model
        # 便宜的舊模型不接受 effort，交給各模型的預設值
        other.effort = None
        return other

    def for_pictures(self, model: str) -> "Claude":
        other = self.for_background(model)
        other._client = self._client.with_options(timeout=PICTURE_TIMEOUT)
        return other
