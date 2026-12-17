"""Mem0Memory 接上真的 mem0 與 qdrant；只把要下載的 embedding 模型換成替身。"""

import gc
import re
import zlib
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from line_bot.memory import zh_index
from line_bot.memory.long_term import Mem0Memory

KEY = "沈硯把青銅鑰匙交給玩家，約定七日後在鹽倉碰面。"
FILLER = [f"眾人沿著官道往北走了第{n}天，路上沒有遇到任何人。" for n in "一二三四五六七八九"]


class SameVector:
    """每段文字都給一樣的向量：語意分不出高下，排序只看關鍵字。"""

    seen: list[str] = []

    def __init__(self, model_name, **_):
        self.dim = 512

    def embed(self, text):
        self.seen.append(text)
        return iter([np.ones(self.dim)])


class SplitOnPunctuation:
    """和 fastembed 的 Qdrant/bm25 一樣，只用空白與標點切詞。"""

    def embed(self, texts):
        for text in texts:
            counts = Counter(zlib.crc32(w.encode()) for w in re.findall(r"\w+", text))
            yield SimpleNamespace(indices=np.array(list(counts)), values=np.array(list(counts.values()), dtype=float))


@pytest.fixture
def open_memory(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM0_TELEMETRY", "false")
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "models"))
    monkeypatch.setattr("mem0.embeddings.fastembed.TextEmbedding", SameVector)
    monkeypatch.setattr("mem0.vector_stores.qdrant.Qdrant._get_bm25_encoder", lambda self: SplitOnPunctuation())
    monkeypatch.setattr(SameVector, "seen", [])
    opened = []

    def open_() -> Mem0Memory:
        # 本機 qdrant 一次只能開一個
        while opened:
            opened.pop()._mem.vector_store.client.close()
        opened.append(Mem0Memory(tmp_path))
        return opened[-1]

    yield open_
    while opened:
        opened.pop()._mem.vector_store.client.close()


def fill(memory, story_id=1):
    for text in [*FILLER[:5], KEY, *FILLER[5:]]:
        memory.add_chapter("c", story_id, text)


@pytest.mark.parametrize("query", ["青銅鑰匙", "沈硯在哪裡", "去鹽倉看看"])
def test_a_name_inside_a_sentence_finds_the_memory(open_memory, query):
    memory = open_memory()
    fill(memory)
    assert memory.search_chapters("c", 1, query, limit=1) == [KEY]


def test_text_is_embedded_in_simplified_but_returned_as_written(open_memory):
    memory = open_memory()
    memory.add_chapter("c", 1, KEY)
    assert memory.search_chapters("c", 1, "鑰匙") == [KEY]
    assert SameVector.seen == ["沈砚把青铜钥匙交给玩家，约定七日后在盐仓碰面。", "钥匙"]


def test_same_fact_is_stored_once_per_story(open_memory):
    memory = open_memory()
    memory.add("c", 1, [FILLER[0], KEY], (1, 2))
    memory.add("c", 1, [KEY, FILLER[1], FILLER[1]], (1, 2))
    memory.add("c", 2, [KEY], (1, 2))
    assert sorted(memory.list("c", 1)) == sorted([FILLER[0], KEY, FILLER[1]])
    assert memory.list("c", 2) == [KEY]
    # 事實和章節紀錄分開放
    assert memory.search_chapters("c", 1, "鑰匙") == []


def test_names_in_stored_facts_come_back_unchanged(open_memory):
    memory, fact = open_memory(), "阿岳把信交給余安。"
    memory.add("c", 1, [fact], (1, 2))
    assert memory.list("c", 1) == memory.search("c", 1, "阿岳") == [fact]


def test_storing_facts_never_calls_mem0s_own_llm(open_memory, monkeypatch):
    memory = open_memory()
    monkeypatch.setattr(memory._mem.llm, "generate_response", lambda *a, **k: pytest.fail("不該經過 mem0 的 LLM"))
    memory.add("c", 1, [KEY], (1, 2))
    memory.add_chapter("c", 1, KEY)


def test_recall_does_not_wait_for_extraction(open_memory, tmp_path):
    from threading import Thread

    from support import EchoFacts, make_bot

    from line_bot.card import Card
    from line_bot.store import StoryStore

    memory, found, finished = open_memory(), [], []

    class Slow(EchoFacts):
        def structured(self, system, prompt, schema):
            # 抽取還在等模型時，另一輪對話要找記憶
            other = Thread(target=lambda: found.append(memory.search_chapters("c", 1, "鑰匙")), daemon=True)
            other.start()
            other.join(timeout=5)
            finished.append(not other.is_alive())
            return super().structured(system, prompt, schema)

    llm = SimpleNamespace(stream=lambda system, history: iter(["[公主] 好"]))
    memory.add_chapter("c", 1, KEY)
    b = make_bot(llm, StoryStore(tmp_path / "s.db"), memory, extractor=Slow())
    b.stories.start("c", Card.from_dict({"title": "t", "cast": [{"name": "公主"}]}))
    b.respond("早安", "c")
    assert finished == [True] and found == [[KEY]]
    assert sorted(memory.list("c", 1)) == ["[公主] 好", "[玩家] 早安"]


def test_keywords_keep_latin_words_and_single_characters():
    assert zh_index.keywords("Boss說：走，去B2！") == "boss 说 走 去 b2"


def old_index(open_memory, monkeypatch):
    """留下一個用舊方式建的索引：關鍵字沒有切中文詞。"""
    with monkeypatch.context() as m:
        m.setattr(zh_index, "COLLECTION", "line_bot")
        m.setattr(zh_index, "keywords", lambda text: text)
        memory = open_memory()
        fill(memory, story_id=1)
        memory.add_chapter("c", 2, "另一個故事的鑰匙")
        assert memory.search_chapters("c", 1, "青銅鑰匙", limit=1) != [KEY]


def names(memory):
    return [c.name for c in memory._mem.vector_store.client.get_collections().collections]


def test_old_index_is_rebuilt_on_start(open_memory, monkeypatch):
    monkeypatch.setattr(zh_index, "_PAGE", 3)
    old_index(open_memory, monkeypatch)
    memory = open_memory()
    assert memory.search_chapters("c", 1, "青銅鑰匙", limit=1) == [KEY]
    assert len(memory.search_chapters("c", 1, "青銅鑰匙", limit=50)) == len(FILLER) + 1
    assert memory.search_chapters("c", 2, "鑰匙", limit=50) == ["另一個故事的鑰匙"]
    assert names(memory) == [zh_index.COLLECTION]


def test_interrupted_rebuild_keeps_the_old_index_and_finishes_next_time(open_memory, monkeypatch):
    from mem0.vector_stores.qdrant import Qdrant

    monkeypatch.setattr(zh_index, "_PAGE", 3)
    old_index(open_memory, monkeypatch)
    insert, calls = Qdrant.insert, []

    def fail_second(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("disk full")
        return insert(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Qdrant, "insert", fail_second)
        with pytest.raises(OSError):
            open_memory()
    # 失敗的那個沒有機會關閉，釋放它佔住的 qdrant 目錄鎖
    gc.collect()

    memory = open_memory()
    assert len(memory.search_chapters("c", 1, "青銅鑰匙", limit=50)) == len(FILLER) + 1
    assert names(memory) == [zh_index.COLLECTION]


def test_rebuild_leaves_the_entity_index_alone(open_memory):
    from qdrant_client.models import Distance, VectorParams

    client = open_memory()._mem.vector_store.client
    entities = f"{zh_index.COLLECTION}_entities"
    client.create_collection(entities, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    assert set(names(open_memory())) == {zh_index.COLLECTION, entities}


def test_index_name_changes_with_the_way_text_is_indexed():
    """既有記憶只在索引名稱改變時重建；切法變了卻沒換名字，舊記憶會用舊的詞，關鍵字搜不到。"""
    model = zh_index.EMBED_MODEL.split("/")[-1]
    assert zh_index.COLLECTION.startswith(f"line_bot-{model}-")
    indexed = (zh_index.COLLECTION.removeprefix(f"line_bot-{model}-"), zh_index.keywords("阿嶽在臺北車站，Boss 等 3 號劍"))
    assert indexed == ("bigram", "阿岳 岳在 在台 台北 北车 车站 boss 等 3 号剑"), (
        "切法改了：把 zh_index.COLLECTION 的最後一段換成新名字，再更新這裡的兩個值"
    )


def test_image_bundles_the_model_in_use():
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert f"ARG EMBED_MODEL={zh_index.EMBED_MODEL}\n" in dockerfile


def test_retract_removes_only_facts_learned_from_the_undone_part(open_memory):
    memory = open_memory()
    memory.add("c", 1, [FILLER[0]], (1, 6))
    memory.add("c", 1, [KEY, FILLER[0]], (7, 10))
    memory.add("c", 2, [FILLER[1]], (11, 12))
    memory.add_chapter("c", 1, FILLER[2])
    assert memory.retract("c", 1, 9) == 7
    # 較早就知道的事實留著，其他故事與章節紀錄不受影響
    assert memory.list("c", 1) == [FILLER[0]] and memory.list("c", 2) == [FILLER[1]]
    assert memory.search_chapters("c", 1, "鑰匙") == [FILLER[2]]
    assert memory.retract("c", 1, 9) is None
