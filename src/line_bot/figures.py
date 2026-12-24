"""一幕裡的人：每個人在哪裡、長什麼樣、現在穿什麼，以及怎麼寫進圖片與影片的提示詞。

長相（look 與立繪）固定不變，裡面也包含平常的衣著。衣著（outfit）跟著劇情變，只在和平常不同時才有值。
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from .draft import Draft

# 接在兩份提示詞的 people 規則裡
OUTFIT_RULES = """  - outfit：只有名單上的人，而且現在穿的和平常不同時才寫，用一個英文名詞片語寫完整的一套，20 個單字以內，例如 a thick red winter coat over a white shirt, a gray scarf；和平常一樣就填空字串。
    從前文和這一段看出他現在穿什麼。「上次的衣著」有寫、後來也沒有換掉的，照抄那一句。這一段中途才穿上或脫下的，寫換好之後的樣子。
    衣著要適合所有年齡觀看：原文沒穿衣服或只穿內衣時，寫成裹著毯子或穿著長袍。"""
OUTFIT_FIELD = "現在的整套衣著，英文；和平常一樣，或不在名單上的人，填空字串"

HANDS_FREE = "The player's hands are not visible."
# 接在每段鏡頭對玩家的描述後面，袖子和手才不會每段都不一樣
PLAYER_LOOK = "Whatever is visible of the player always looks like this: {look}."
PLAYER_DRESSED = "The player's hands and skin always look like this: {look}. But not the clothes in it: right now the player wears {outfit}."

# 請模型填空字串或照抄時，它有時會寫成一句「和平常一樣」「沒有換」，也可能是中文。
# 後面只能接泛稱的衣服：the usual coat, torn 是真的有變
_CLOTHES = r"(?:\s+(?:(?:school|work)\s+)?(?:clothes|clothing|outfit|attire|uniform|look))?"
_USUAL = re.compile(
    rf"(?:(?:the|his|her|their)\s+)?(?:usual|normal|regular|default){_CLOTHES}(?:,?\s+unchanged)?"
    rf"|(?:(?:the\s+)?same{_CLOTHES}\s+)?as\s+(?:(?:the|his|her|their)\s+)?(?:usual|always|normal){_CLOTHES}"
    r"|(?:no\s+changes?\s+from|identical\s+to)\s+(?:the\s+)?usual|none|nothing|null|n/?a|-+"
    r"|[無无]|[沒没]有|(?:都|[還还]是)?[和與与跟同如]?(?:平常|平[時时]|往常|「?玩家的[樣样]子」?)(?:的?(?:衣著|衣着|衣服|穿著|穿着))?(?:一[樣样]|相同)?",
    re.I,
)
_SAME = re.compile(
    rf"(?:the\s+)?same{_CLOTHES}(?:\s+as\s+(?:before|earlier|previously|(?:the\s+)?(?:last|previous)(?:\s+(?:time|scene|film|outfit))?))?"
    r"|unchanged|no(?:\s+(?:outfit|clothing))?\s+changes?"
    r"|[沒没]有?(?:[換换]|[變变]|改[變变]|[變变]化)|不[變变]|同上|[和與与跟同]?(?:上次|之前)(?:一[樣样]|相同)",
    re.I,
)
_WEARING = re.compile(r"^(?:(?:now|is|are|currently)\s+)*(?:wearing|dressed in)\s+", re.I)


def read_outfit(draft: Draft, key: str, last: str = "") -> str:
    """和平常一樣時是空字串。last 是提示詞裡寫的上次的衣著，模型只說「沒有換」時就是它。"""
    if not draft.given(key):
        return ""
    phrase = _worn(draft.raw(key)).strip("()（）")
    if _USUAL.fullmatch(phrase):
        return ""
    if _SAME.fullmatch(phrase):
        return last
    return _worn(draft.optional(key))


def _worn(written: str) -> str:
    return _WEARING.sub("", written.rstrip(".。 "))


@dataclass(frozen=True)
class Spot:
    """一個人在場景的哪裡、是什麼樣子。

    name 為 None 是不在角色名單上的人；look 是英文外觀，空字串表示以立繪為準；outfit 是和平常不同的衣著，空字串表示和平常一樣。
    """

    name: str | None
    look: str
    position: str
    outfit: str = ""

    def aside(self) -> str:
        """接在位置後面，讓沒有參考圖的模型認得出是誰。"""
        if self.outfit:
            return f" (wearing {self.outfit})"
        return f" ({self.look})" if self.look else ""

    def drawn(self, image: int | None) -> str:
        """畫這個人時要照的樣子；image 是立繪的編號，沒有立繪的人是 None。"""
        if image is None:
            return f"{self.look}. " if self.look else ""
        if self.outfit:
            # 平常的衣著也寫在 look 裡，所以換了衣服就不寫 look，長相看立繪
            return (
                f"the person in reference image {image}. Keep the face, hair and body exactly as in that image, "
                f"but not the clothes: right now this person wears {self.outfit}. "
            )
        look = f", {self.look}" if self.look else ""
        return f"the person in reference image {image}{look}. Keep the face, hair and clothes exactly as in that image. "


@dataclass(frozen=True)
class Figure:
    """畫面裡的一個人，以及這一刻的表情與手勢。"""

    spot: Spot
    state: str


def read_spots(draft: Draft, looks: Mapping[str, str], changed: Sequence[Spot] = ()) -> list[tuple[int, Spot, Draft]]:
    """模型寫的 people：每個人是（第幾筆，從 0 算起；位置與樣子；模型寫的那一筆）。looks 是名單上每個角色的外觀，
    changed 是上次就換過衣服的人。

    模型有時把玩家也寫進來，編號填負的，那幾筆不算。同一個角色不能出現兩次。不在名單上的人的 look 可能沒有寫。
    """
    names, worn = [None, *looks], {s.name: s.outfit for s in changed}
    spots = []
    for i, person in enumerate(draft.drafts("people")):
        number = person.value("character")
        if not isinstance(number, int) or number >= len(names):
            raise ValueError(f"沒有這個編號的角色：{number!r:.200}")
        if number < 0:
            continue
        name = names[number]
        look = looks[name] if name else person.optional("look")
        outfit = read_outfit(person, "outfit", worn.get(name, "")) if name else ""
        spots.append((i, Spot(name, look, person.phrase("position"), outfit), person))
    known = with_portraits([spot for _, spot, _ in spots])
    if len(known) != len(set(known)):
        raise ValueError(f"同一個角色在畫面裡出現兩次：{known}")
    return spots


def with_portraits(spots: Sequence[Spot]) -> tuple[str, ...]:
    """有立繪的人，依畫面裡的順序；他們的立繪就是 reference image 1、2…。"""
    return tuple(s.name for s in spots if s.name)


def staged(figures: Sequence[Figure]) -> Iterator[str]:
    """每個人一行：位置、照哪張立繪、長相與衣著、這一刻的樣子。"""
    image = 0
    for figure in figures:
        spot = figure.spot
        image += bool(spot.name)
        yield f"{spot.position[:1].upper()}{spot.position[1:]}: {spot.drawn(image if spot.name else None)}{figure.state}"


def player_seen(seen: str, look: str, outfit: str) -> str:
    """seen 是鏡頭看得到玩家的什麼；看得到時附上玩家固定的樣子（look）與現在的衣著（outfit，空字串表示和平常一樣）。look 是空字串時什麼都不附。"""
    # 模型不一定照抄那一句：引號、大小寫、後面多寫幾個字都算
    unseen = seen.replace("’", "'").lower().startswith(HANDS_FREE.rstrip(".").lower())
    if not look or unseen:
        return seen
    return f"{seen.rstrip('.')}. {(PLAYER_DRESSED if outfit else PLAYER_LOOK).format(look=look, outfit=outfit)}"


def cast_list(looks: Mapping[str, str]) -> str:
    """名單：編號是 people 的 character。"""
    return "\n".join(f"{i}. {name}：{look or '（外觀以立繪為準）'}" for i, (name, look) in enumerate(looks.items(), 1))


def last_outfits(spots: Sequence[Spot], player: str = "") -> str:
    """上次的場景裡，誰穿的和平常不同；player 是玩家的。"""
    worn = [(s.name, s.outfit) for s in spots if s.name and s.outfit]
    if player:
        worn.append(("玩家", player))
    return "\n".join(f"{name}：{outfit}" for name, outfit in worn) or "（都和平常一樣）"
