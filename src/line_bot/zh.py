"""簡繁轉換。"""

from collections.abc import Iterable, Iterator

from opencc import OpenCC

_S2TW = OpenCC("s2tw")
_T2S = OpenCC("t2s")
# OpenCC 自己也在這些字元切開，詞不會跨過它們
_BREAKS = "\n ，。、；：？！…「」『』（）"


def to_traditional(text: str) -> str:
    """只轉字形（门→門），不替換用詞；已是繁體的內容不受影響。"""
    return _S2TW.convert(text)


def to_simplified(text: str) -> str:
    return _T2S.convert(text)


def traditional_stream(pieces: Iterable[str]) -> Iterator[str]:
    """逐段轉繁體，結果和整段一起轉相同。

    「头发」拆成兩段各自轉會變成「頭發」，所以留住還沒遇到標點的部分，等詞完整了才轉。
    """
    held = ""
    for piece in pieces:
        held += piece
        cut = max(held.rfind(c) for c in _BREAKS) + 1
        if cut:
            yield to_traditional(held[:cut])
            held = held[cut:]
    if held:
        yield to_traditional(held)
