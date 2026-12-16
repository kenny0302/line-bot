"""簡繁轉換。

「岳」「余」「范」「台」這類字，繁體本來就有，OpenCC 卻一律當成簡體轉成「嶽」「餘」「範」「臺」。
名字被改掉，NPC 的台詞會對不上陣容，所以轉換時要給 names，裡面的名字維持原本的寫法。
"""

import re
from collections.abc import Iterable, Iterator, Sequence

from opencc import OpenCC

_S2TW = OpenCC("s2tw")
_T2S = OpenCC("t2s")
# OpenCC 自己也在這些字元切開，詞不會跨過它們
_BREAKS = "\n ，。、；：？！…「」『』（）"
_HAN = "\u4e00-\u9fff"


def to_traditional(text: str, names: Sequence[str] = ()) -> str:
    """只轉字形（门→門），不替換用詞；names 裡的名字不動。"""
    return _Converter(names).convert(text)


def to_simplified(text: str) -> str:
    return _T2S.convert(text)


def traditional_stream(pieces: Iterable[str], names: Sequence[str] = ()) -> Iterator[str]:
    """逐段轉繁體，結果和整段一起轉相同。

    「头发」拆成兩段各自轉會變成「頭發」，所以留住還沒遇到標點的部分，等詞完整了才轉。
    """
    converter, held = _Converter(names), ""
    for piece in pieces:
        held += piece
        cut = max(held.rfind(c) for c in _BREAKS) + 1
        if cut:
            yield converter.convert(held[:cut])
            held = held[cut:]
    if held:
        yield converter.convert(held)


def written_in_simplified(text: str) -> bool:
    """整段是不是用簡體寫的；繁體裡偶爾夾一兩個簡體字不算。"""
    han = re.findall(f"[{_HAN}]", text)
    return sum(not _in_big5(c) for c in han) > len(han) * 0.05


def _in_big5(char: str) -> bool:
    try:
        char.encode("cp950")
    except UnicodeEncodeError:
        return False
    return True


class _Converter:
    def __init__(self, names: Sequence[str]):
        # 串流在 _BREAKS 切開，名字也照樣拆，切在哪裡結果都一樣
        parts = {p for name in names for p in re.split(f"[{re.escape(_BREAKS)}]", name) if p}
        # 寫法 → 名字：模型可能用簡體寫名字，或照著舊對話寫成轉錯的字
        self._forms = {form(p): p for p in parts for form in (_S2TW.convert, _T2S.convert)} | {p: p for p in parts}
        # 本來就會轉對的名字不必特別處理
        self._forms = {f: p for f, p in self._forms.items() if _S2TW.convert(f) != p}
        longest_first = sorted(self._forms, key=len, reverse=True)
        self._pattern = re.compile("|".join(map(_matcher, longest_first))) if longest_first else None

    def convert(self, text: str) -> str:
        if not self._pattern:
            return _S2TW.convert(text)
        out, end = [], 0
        for m in self._pattern.finditer(text):
            out += [_S2TW.convert(text[end : m.start()]), self._forms[m.group()]]
            end = m.end()
        return "".join([*out, _S2TW.convert(text[end:])])


def _matcher(form: str) -> str:
    # 只有一個字的名字要獨立出現才算，否則叫「里」的角色會讓「房间里」轉不過來
    return re.escape(form) if len(form) > 1 else f"(?<![{_HAN}]){re.escape(form)}(?![{_HAN}])"
