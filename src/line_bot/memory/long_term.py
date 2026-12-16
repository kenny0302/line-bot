"""長期（永久）記憶：每個故事各自保存劇情事實，跨重啟。"""

import hashlib
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from . import zh_index


class LongTermMemory(Protocol):
    def search(self, chat_id: str, story_id: int, query: str, limit: int = 8) -> list[str]: ...
    def add(self, chat_id: str, story_id: int, facts: Sequence[str], source: tuple[int, int]) -> None:
        """存下幾條事實；已經有一模一樣的就略過，所以中途失敗可以整批重來。
        source 是它們從哪一段對話抽出來的（第一則與最後一則訊息的 id）。"""
        ...

    def retract(self, chat_id: str, story_id: int, from_message_id: int) -> int | None:
        """刪除來源包含 from_message_id 或更後面對話的事實；回傳這些來源最早的訊息 id，沒有刪就是 None。"""
        ...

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

    def add(self, chat_id: str, story_id: int, facts: Sequence[str], source: tuple[int, int]) -> None:
        pass

    def retract(self, chat_id: str, story_id: int, from_message_id: int) -> int | None:
        return None

    def forget(self, chat_id: str, story_id: int) -> None:
        pass

    def list(self, chat_id: str, story_id: int) -> list[str]:
        return []


def _texts(result) -> list[str]:
    items = result.get("results", []) if isinstance(result, dict) else result
    return [it["memory"] for it in items if it.get("memory")]


class Mem0Memory:
    """mem0 + 本機 fastembed embedding + qdrant on-disk；以 user_id=聊天室、run_id=故事 劃分範圍。

    只用 mem0 存取與檢索，抽取事實在 story.extract_facts，不經過 mem0 的 LLM。

    qdrant 本機模式不保證多執行緒安全，所有操作以同一把鎖序列化。
    """

    def __init__(self, data_dir: Path):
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
                # mem0 一定要有 LLM 設定，但所有寫入都是 infer=False，不會呼叫到
                "llm": {"provider": "openai", "config": {"model": "unused", "api_key": "unused"}},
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
            }
        )
        zh_index.install(self._mem)
        zh_index.migrate(self._mem)
        self._lock = threading.Lock()

    @staticmethod
    def _scope(chat_id: str, story_id: int) -> dict:
        return {"user_id": chat_id, "run_id": str(story_id)}

    def search(self, chat_id: str, story_id: int, query: str, limit: int = 8) -> list[str]:
        with self._lock:
            return _texts(self._mem.search(query, top_k=limit, filters=self._scope(chat_id, story_id)))

    def _store(self, text: str, scope: dict, metadata: dict | None = None) -> None:
        # infer=False：原文直接存
        self._mem.add([{"role": "assistant", "content": text}], infer=False, metadata=metadata, **scope)

    def add(self, chat_id: str, story_id: int, facts: Sequence[str], source: tuple[int, int]) -> None:
        scope = self._scope(chat_id, story_id)
        with self._lock:
            for fact in facts:
                same = {**scope, "hash": hashlib.md5(fact.encode()).hexdigest()}
                if not self._mem.get_all(filters=same, top_k=1)["results"]:
                    self._store(fact, scope, {"source_first": source[0], "source_last": source[1]})

    def retract(self, chat_id: str, story_id: int, from_message_id: int) -> int | None:
        filters = {**self._scope(chat_id, story_id), "source_last": {"gte": from_message_id}}
        with self._lock:
            found = self._mem.get_all(filters=filters, top_k=200)["results"]
            for item in found:
                self._mem.delete(item["id"])
        return min((item["metadata"]["source_first"] for item in found), default=None)

    @staticmethod
    def _chapter_scope(chat_id: str, story_id: int) -> dict:
        # 章節紀錄放在另一個 run_id，不會混進 /memory 的清單與一般記憶的搜尋
        return {"user_id": chat_id, "run_id": f"{story_id}:chapter"}

    def add_chapter(self, chat_id: str, story_id: int, text: str) -> None:
        with self._lock:
            self._store(text, self._chapter_scope(chat_id, story_id))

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
