"""讀模型寫的稿：格式不對、少寫、或該寫英文卻寫了中文時丟 ValueError，請模型重寫。"""

import re
from collections.abc import Iterable
from typing import Any

_CJK = re.compile(r"[ぁ-ヿ㐀-鿿]")


class Draft:
    """模型照 schema 寫的一個物件；模型不一定照做，所以每一欄讀的時候都要檢查。

    繪圖與影片模型只看得懂英文，也不認識角色的名字，所以文字一律要是英文；不是給它們看的才用 raw 讀。
    """

    def __init__(self, made: object):
        if not isinstance(made, dict):
            raise ValueError(f"稿子不是物件：{made!r:.200}")
        self._made = made

    def value(self, key: str) -> Any:
        """沒有檢查型別的內容。"""
        if key not in self._made:
            raise ValueError(f"稿子少了 {key}：{self._made!r:.200}")
        return self._made[key]

    def given(self, key: str) -> bool:
        """有寫，而且不是空的。"""
        return bool(self._made.get(key))

    def flag(self, key: str) -> bool:
        """只有真的填 true 才算；沒有寫是 False。"""
        return self._made.get(key) is True

    def raw(self, key: str) -> str:
        return _text(self.value(key), key)

    def english(self, key: str, *, blank: bool = False) -> str:
        """blank 時可以是空字串。"""
        return _english(self.value(key), key, blank)

    def phrase(self, key: str, *, blank: bool = False) -> str:
        """會接進句子裡的片語，所以去掉句尾的句號。"""
        return _phrase(self.value(key), key, blank)

    def optional(self, key: str) -> str:
        """同 phrase，沒有寫這一欄時是空字串。"""
        return _phrase(self._made.get(key) or "", key, True)

    def drafts(self, key: str) -> list["Draft"]:
        return [Draft(item) for item in self._list(key)]

    def sentences(self, key: str, picks: Iterable[int]) -> list[str]:
        """清單裡的第 picks 句（從 0 算起），每一句都要有寫。"""
        return [_english(item, key, False) for item in self._pick(key, picks)]

    def phrases(self, key: str, picks: Iterable[int]) -> list[str]:
        """清單裡的第 picks 個片語（從 0 算起），可以是空字串。"""
        return [_phrase(item, key, True) for item in self._pick(key, picks)]

    def _list(self, key: str) -> list:
        items = self.value(key)
        if not isinstance(items, list):
            raise ValueError(f"{key} 不是清單：{items!r:.200}")
        return items

    def _pick(self, key: str, picks: Iterable[int]) -> list:
        items, picks = self._list(key), list(picks)
        if any(i >= len(items) for i in picks):
            raise ValueError(f"{key} 少寫了幾筆：{items!r:.200}")
        return [items[i] for i in picks]


def _text(value: object, key: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{key} 不是文字：{value!r:.200}")
    return value.strip()


def _english(value: object, key: str, blank: bool) -> str:
    text = _text(value, key)
    if not (text or blank):
        raise ValueError(f"{key} 是空的")
    if _CJK.search(text):
        raise ValueError(f"{key} 不是英文：{text:.200}")
    return text


def _phrase(value: object, key: str, blank: bool) -> str:
    return _english(_text(value, key).rstrip(".").rstrip(), key, blank)
