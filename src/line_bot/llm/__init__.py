"""與模型廠商無關的對話介面；換模型只需新增 Provider 實作並在 create 註冊。"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol


@dataclass(frozen=True)
class Message:
    role: Literal["user", "assistant"]
    text: str


class Refused(Exception):
    """模型以安全理由拒答。"""


# 推理模型寫正文前的思考強度（openai_compat）；off 最快，越高越慢、越耗輸出額度
THINKING_LEVELS = ("off", "low", "medium", "high")
DEFAULT_THINKING = "medium"
PICTURE_TIMEOUT = 60


class Provider(Protocol):
    """回傳模型寫的原文。簡轉繁要知道故事裡有哪些名字，由呼叫的函式自己處理（card.py、records.py 的函式與 ReplyWriter）。"""

    # 輸入（system + 對話）可用的 token 數，已扣掉留給輸出的部分；None 表示不限
    input_budget: int | None

    def chat(self, system: str, history: Sequence[Message]) -> str: ...

    def stream(self, system: str, history: Sequence[Message]) -> Iterator[str]:
        """逐段產生回覆文字。"""
        ...

    def structured(self, system: str, prompt: str, schema: dict[str, Any], picture: bytes | None = None) -> dict[str, Any]:
        """回傳符合 JSON schema 的物件；模型的輸出不是完整的 JSON 時丟 ValueError。picture 是附上的 JPEG，模型要看得懂圖。"""
        ...

    def for_background(self, model: str | None) -> "Provider":
        """同一家服務、共用並行額度，給背景的結構化工作用：不推理或用最省的方式。model 為 None 時同主對話。"""
        ...

    def for_pictures(self, model: str) -> "Provider":
        """同 for_background，給要看圖的工作用：不改用備用模型，它不一定看得到圖，看不到時會照樣編一份；玩家在等，所以 PICTURE_TIMEOUT 秒就放棄。"""
        ...


def create(
    provider: str,
    model: str | None = None,
    api_key: str | None = None,
    effort: str | None = None,
    *,
    base_url: str | None = None,
    max_context: int | None = None,
    thinking: str = DEFAULT_THINKING,
    max_parallel: int | None = None,
    fallback: str | None = None,
) -> Provider:
    match provider:
        case "claude":
            from .claude import Claude

            return Claude(model=model, api_key=api_key, effort=effort)
        case "openai_compat":
            from .openai_compat import Limiter, OpenAICompat

            if not (base_url and api_key and model):
                raise ValueError("openai_compat 需要 LLM_BASE_URL、LLM_API_KEY、LLM_MODEL")
            return OpenAICompat(
                base_url,
                api_key,
                model,
                max_context=max_context,
                thinking=thinking,
                limiter=Limiter(max_parallel),
                fallback=fallback,
            )
        case _:
            raise ValueError(f"unknown LLM provider: {provider!r}")
