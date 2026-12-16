"""長期（永久）記憶：每個故事各自保存劇情事實，跨重啟。"""

import functools
import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from ..llm import Message
from . import zh_index

log = logging.getLogger(__name__)


class LongTermMemory(Protocol):
    def search(self, chat_id: str, story_id: int, query: str, limit: int = 8) -> list[str]: ...
    def add(self, chat_id: str, story_id: int, messages: Sequence[Message]) -> None: ...
    def add_chapter(self, chat_id: str, story_id: int, text: str) -> None: ...
    def search_chapters(self, chat_id: str, story_id: int, query: str, limit: int = 2) -> list[str]: ...
    def forget(self, chat_id: str, story_id: int) -> None:
        """刪除這個故事的所有記憶與章節紀錄。"""
        ...

    # list 要放最後：類別內在它之後的 list[str] 註記會指到這個方法
    def list(self, chat_id: str, story_id: int) -> list[str]: ...


class NullMemory:
    def add_chapter(self, chat_id: str, story_id: int, text: str) -> None:
        pass

    def search_chapters(self, chat_id: str, story_id: int, query: str, limit: int = 2) -> list[str]:
        return []

    def search(self, chat_id: str, story_id: int, query: str, limit: int = 8) -> list[str]:
        return []

    def add(self, chat_id: str, story_id: int, messages: Sequence[Message]) -> None:
        pass

    def forget(self, chat_id: str, story_id: int) -> None:
        pass

    def list(self, chat_id: str, story_id: int) -> list[str]:
        return []


def _texts(result) -> list[str]:
    from ..llm.openai_compat import to_traditional

    items = result.get("results", []) if isinstance(result, dict) else result
    return [to_traditional(it["memory"]) for it in items if it.get("memory")]


class Mem0Memory:
    """mem0 + 本機 fastembed embedding + qdrant on-disk；以 user_id=聊天室、run_id=故事 劃分範圍。

    qdrant 本機模式不保證多執行緒安全，所有操作以同一把鎖序列化。
    """

    def __init__(
        self,
        data_dir: Path,
        llm_config: dict,
        instructions: str,
        no_thinking: bool = False,
        limiter=None,
    ):
        # fastembed 預設快取在系統 temp，重開機可能被清掉
        os.environ.setdefault("FASTEMBED_CACHE_PATH", str(data_dir / "models"))
        # mem0 預設會送使用遙測到 PostHog
        os.environ.setdefault("MEM0_TELEMETRY", "false")
        from fastembed import TextEmbedding
        from mem0 import Memory

        dims = next(m.dim for m in TextEmbedding._list_supported_models() if m.model == zh_index.EMBED_MODEL)
        data_dir.mkdir(parents=True, exist_ok=True)
        self._mem = Memory.from_config(
            {
                "llm": llm_config,
                "embedder": {"provider": "fastembed", "config": {"model": zh_index.EMBED_MODEL, "embedding_dims": dims}},
                "vector_store": {
                    "provider": "qdrant",
                    "config": {
                        "collection_name": zh_index.COLLECTION,
                        "path": str(data_dir / "qdrant"),
                        "embedding_model_dims": dims,
                        "on_disk": True,
                    },
                },
                "history_db_path": str(data_dir / "mem0_history.db"),
                "custom_instructions": instructions,
            }
        )
        zh_index.install(self._mem)
        zh_index.migrate(self._mem)
        client = getattr(self._mem.llm, "client", None)
        if client is not None and (no_thinking or limiter):
            # 同主對話：關掉 SDK 自動重試，避免逾時重送造成重複的並行請求
            client = self._mem.llm.client = client.with_options(max_retries=0, timeout=600)
            # mem0 的 OpenAI 設定不能帶 extra_body / 並行控制，直接包住它的 client
            create = client.chat.completions.create
            if no_thinking:
                from ..llm.openai_compat import reasoning_fallback, thinking_body

                # 與主對話用同一套關閉思考的參數（依服務商而不同）
                base_url = llm_config.get("config", {}).get("openai_base_url")
                create = functools.partial(reasoning_fallback(create), extra_body=thinking_body("off", base_url))
            client.chat.completions.create = limiter.wrap(create) if limiter else create
        self._lock = threading.Lock()

    @staticmethod
    def _scope(chat_id: str, story_id: int) -> dict:
        return {"user_id": chat_id, "run_id": str(story_id)}

    def search(self, chat_id: str, story_id: int, query: str, limit: int = 8) -> list[str]:
        with self._lock:
            return _texts(self._mem.search(query, top_k=limit, filters=self._scope(chat_id, story_id)))

    def add(self, chat_id: str, story_id: int, messages: Sequence[Message]) -> None:
        with self._lock:
            self._mem.add([{"role": m.role, "content": m.text} for m in messages], **self._scope(chat_id, story_id))

    @staticmethod
    def _chapter_scope(chat_id: str, story_id: int) -> dict:
        # 章節紀錄放在另一個 run_id，不會混進 /memory 的清單與一般記憶的搜尋
        return {"user_id": chat_id, "run_id": f"{story_id}:chapter"}

    def add_chapter(self, chat_id: str, story_id: int, text: str) -> None:
        with self._lock:
            # infer=False：原文直接存，不再經 LLM 抽取
            self._mem.add([{"role": "assistant", "content": text}], infer=False, **self._chapter_scope(chat_id, story_id))

    def search_chapters(self, chat_id: str, story_id: int, query: str, limit: int = 2) -> list[str]:
        with self._lock:
            return _texts(self._mem.search(query, top_k=limit, filters=self._chapter_scope(chat_id, story_id)))

    def forget(self, chat_id: str, story_id: int) -> None:
        with self._lock:
            # 一般記憶與章節紀錄放在不同的 run_id，兩邊都要清
            self._mem.delete_all(**self._scope(chat_id, story_id))
            self._mem.delete_all(**self._chapter_scope(chat_id, story_id))

    def list(self, chat_id: str, story_id: int) -> list[str]:
        with self._lock:
            return _texts(self._mem.get_all(filters=self._scope(chat_id, story_id), top_k=200))
