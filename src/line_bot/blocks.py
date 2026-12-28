"""提示詞裡的區塊：用 <標籤> 包起來的一段。

標籤只由程式寫。玩家打的字、模型寫的紀錄與設定放進提示詞時，裡面的 < > 一律換成全形，
才不能提早關掉一個區塊，或假造一段看起來像系統給的內容。組提示詞只用這裡的函式，換字就不會漏。
"""

from collections.abc import Iterable

_NO_TAGS = str.maketrans("<>", "＜＞")


class Safe(str):
    """可以直接放進提示詞的文字：裡面的 < > 都是程式寫的標籤。只由這個 module 產生。

    經過字串運算（f-string、+、str.join）就變回一般的 str，之後會再換一次，連程式寫的標籤也換掉：
    寧可讓區塊壞得看得出來，也不讓沒換過的字混進去。要接起來用 join。
    """

    __slots__ = ()


def no_tags(text: object) -> Safe:
    """把文字裡的 < > 換成全形；已經是 Safe 的原樣回傳。"""
    return text if isinstance(text, Safe) else Safe(str(text).translate(_NO_TAGS))


def block(tag: str, text: object, note: str = "") -> Safe:
    """一個區塊。note 接在開頭的標籤名後面，說明這一段是什麼。"""
    return Safe(f"<{tag}{note}>\n{no_tags(text)}\n</{tag}>")


def fill(template: str, **slots: object) -> Safe:
    """把文字填進程式寫的範本（str.format 的格式）。"""
    return Safe(template.format(**{name: no_tags(value) for name, value in slots.items()}))


def join(parts: Iterable[object], sep: str = "\n\n") -> Safe:
    """把幾段接起來，其中的區塊照樣留著。"""
    return Safe(sep.join(no_tags(part) for part in parts))
