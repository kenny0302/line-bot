"""讓 mem0 的語意與關鍵字搜尋適用於繁體中文，並在索引方式改變時搬移既有記憶。"""

import logging
import re

from opencc import OpenCC

log = logging.getLogger(__name__)

# Dockerfile 會把同一個模型打包進 image，兩邊要一起改
EMBED_MODEL = "BAAI/bge-small-zh-v1.5"
_PREFIX = "line_bot"
# 換模型、或改 to_simplified / keywords 的結果時要換名字，啟動時才會用新方式重建索引
COLLECTION = f"{_PREFIX}-bge-small-zh-v1.5-bigram"

_T2S = OpenCC("t2s")
_RUNS = re.compile(r"[㐀-鿿]+|[^\W_㐀-鿿]+")
_PAGE = 100


def to_simplified(text: str) -> str:
    """embedding 模型以簡體訓練，繁體先轉簡體檢索較準；只用在索引，存下來的原文不變。"""
    return _T2S.convert(text)


def keywords(text: str) -> str:
    """BM25 只會用空白與標點切詞，整句中文會變成一個詞；改成相鄰兩字一組，人名、物品才對得到。"""
    terms: list[str] = []
    for run in _RUNS.findall(to_simplified(text).lower()):
        if len(run) == 1 or not "㐀" <= run[0] <= "鿿":
            terms.append(run)
        else:
            terms += [run[i : i + 2] for i in range(len(run) - 1)]
    return " ".join(terms)


def install(memory) -> None:
    """把中文處理接到 mem0 上，寫入與搜尋都會經過。"""
    import mem0.memory.main as main

    if not hasattr(main, "lemmatize_for_bm25"):
        raise RuntimeError("mem0 改版了：找不到 lemmatize_for_bm25，中文關鍵字搜尋接不上")
    main.lemmatize_for_bm25 = keywords
    embed = memory.embedding_model.embed
    memory.embedding_model.embed = lambda text, action=None: embed(to_simplified(text), action)


def migrate(memory) -> None:
    """把其他索引裡的記憶用目前的方式重建，成功才刪掉舊的；中途中斷的話，下次啟動會從頭重做。"""
    store = memory.vector_store
    for old in [c.name for c in store.client.get_collections().collections]:
        if old == COLLECTION or not (old == _PREFIX or old.startswith(f"{_PREFIX}-")):
            continue
        moved, offset = 0, None
        while True:
            points, offset = store.client.scroll(old, limit=_PAGE, offset=offset, with_payload=True)
            points = [p for p in points if p.payload.get("data")]
            if points:
                store.insert(
                    vectors=memory.embedding_model.embed_batch([p.payload["data"] for p in points], "add"),
                    payloads=[{**p.payload, "text_lemmatized": keywords(p.payload["data"])} for p in points],
                    ids=[p.id for p in points],
                )
                moved += len(points)
            if offset is None:
                break
        store.client.delete_collection(old)
        log.info("記憶索引 %s 已重建為 %s，共 %d 筆", old, COLLECTION, moved)
