"""角色與玩家固定的樣子：誰還沒有、怎麼寫下來、立繪是哪一張。"""

import hashlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

from .card import PLAYER, Card, Traits
from .screenplay import Screenwriter, portrait


class Keeper(Protocol):
    """決定好的樣子交給誰存。"""

    def keep(self, traits: Traits) -> Card:
        """存下剛決定的，回傳補好的設定；已經有的不變。"""

    def check(self) -> None:
        """不能再花錢時丟例外；每次要花錢之前都會問。"""


# 畫一張之後會一直拿來參考的圖，存成 path；已經有了就不畫：（path、委託人、提示詞、參考圖、長寬比）
type Paint = Callable[[Path, Keeper, str, Sequence[str], str], None]


class Appearances:
    """圖片與影片都從這裡拿每個人的樣子，所以兩邊畫出來的是同一個人。

    第一次用到才決定，決定了就交給委託人存進故事，之後不變。玩家沒有立繪，只有一句外觀。
    """

    def __init__(self, writer: Screenwriter, portrait_dir: Path, paint: Paint):
        self._writer, self._portrait_dir, self._paint = writer, portrait_dir, paint

    def settle(self, card: Card, keeper: Keeper, *, player: bool = False) -> Card:
        """替還沒有外觀也沒有立繪的角色寫下固定的外觀；player 時玩家也要有。回傳補好的設定。"""
        names = [name for name, look in card.looks().items() if not look and not self._portrait(card, name)]
        if names:
            looks = self._writer.looks(card, names)
            card = keeper.keep({name: {"look": look} for name, look in zip(names, looks, strict=True)})
        if player and not card.look(PLAYER):
            card = keeper.keep({PLAYER: {"look": self._writer.player_look(card)}})
        return card

    def portraits(self, card: Card, people: Sequence[str], keeper: Keeper) -> dict[str, Path]:
        """每個人的立繪；還沒有立繪的先畫一張存起來。"""
        portraits = {}
        for name in people:
            path = self._portrait(card, name)
            if not path:
                look = card.look(name)
                # 立繪的檔案不見時用原本的檔名補回去
                filename = card.portraits().get(name) or f"auto-{hashlib.sha256(look.encode()).hexdigest()[:16]}.jpg"
                path = self._portrait_dir / filename
                self._paint(path, keeper, portrait(look), [], "3:4")
                card = keeper.keep({name: {"portrait": filename}})
                # 同時有另一個指令先畫好時，以先存下的為準
                path = self._portrait(card, name) or path
            portraits[name] = path
        return portraits

    def _portrait(self, card: Card, name: str) -> Path | None:
        filename = card.portraits().get(name)
        path = self._portrait_dir / filename if filename else None
        return path if path and path.is_file() else None
