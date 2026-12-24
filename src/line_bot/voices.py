"""朗讀用的聲音：有哪些、玩家與模型怎麼用編號選、還沒有聲音的角色分到哪一個。"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .card import Card, Traits


@dataclass(frozen=True)
class Voice:
    id: str
    gender: str
    description: str

    def __str__(self) -> str:
        return f"{self.gender}，{self.description}"


# 角色的日文聲音（Fish Audio 聲音庫的 ID），編號從 1 起算。女聲是使用者挑的，男聲是 Fish 官方的
VOICES = (
    Voice("5161d41404314212af1254556477c17d", "女", "年輕，親切、溫柔有禮"),
    Voice("46745543e52548238593a3962be77e3a", "女", "年輕，俐落、語速快"),
    Voice("63bc41e652214372b15d9416a30a60b4", "女", "年輕，明亮、熱情有活力"),
    Voice("297a6fd278df47c3b9da9bfdf55ac89a", "男", "年輕而沉穩，放鬆"),
    Voice("c496c7d0e93640a59a0befd78b47f39e", "男", "少年氣，熱血、堅定"),
    Voice("59a78821a8924989b70d2a63d588e8eb", "男", "年輕，冷靜、清楚"),
    Voice("d738c70d206149e69f8e3b6fc8af9d96", "男", "中年，溫暖、親切"),
)
# 沒有設定 SOUND_VOICE 時的旁白：しおり，Fish 官方的日文女聲，適合朗讀故事
NARRATOR_VOICE = "5da7f24e9e274f91b2b677669c818ce9"


def _numbers() -> dict[str, str]:
    """編號 → 聲音 ID。"""
    return {str(i): v.id for i, v in enumerate(VOICES, 1)}


def find_voice(key: str) -> str | None:
    """玩家填的編號或 Fish Audio 的聲音 ID → 聲音 ID；都不是時回傳 None。"""
    return key if re.fullmatch(r"[0-9a-f]{32}", key) else _numbers().get(key)


def voice_menu(card: Card) -> str:
    """給玩家看：每個角色現在的聲音，以及可以選的。"""
    numbers, chosen = {voice: number for number, voice in _numbers().items()}, card.voices()
    cast = [f"- {name}：{numbers.get(chosen[name], chosen[name]) if name in chosen else '還沒選，第一次開口時自動決定'}" for name in card.names()]
    voices = [f"{i}. {v}" for i, v in enumerate(VOICES, 1)]
    return "\n".join([*cast, "", "可以選的聲音：", *voices, "", "用「/voice 角色 編號」更換，也可以填 Fish Audio 的聲音 ID"])


def cast_voices(
    card: Card, picks: Sequence[tuple[str, object]], narrator: str, keep: Callable[[Traits], Card]
) -> Mapping[str, str]:
    """替還沒有聲音的角色定下聲音並交給 keep 存起來，回傳每個角色的聲音。

    picks 是每句的（角色、模型選的編號），同一個角色以第一句為準。每個角色盡量不同聲，也不會分到旁白的聲音。
    """
    pool = [v for v in VOICES if v.id != narrator]
    taken = set(card.voices().values())
    casting: dict[str, str] = {}
    for name, number in picks:
        if name not in card.voices() and name not in casting:
            casting[name] = _available(number, pool, taken)
            taken.add(casting[name])
    return (keep({name: {"voice": voice} for name, voice in casting.items()}) if casting else card).voices()


def _available(number: object, pool: Sequence[Voice], taken: set[str]) -> str:
    """模型選的聲音已經有人用時，換同性別還沒用過的；都用完了才重複。"""
    wanted = VOICES[number - 1] if isinstance(number, int) and 1 <= number <= len(VOICES) else None
    alike = [v for v in pool if not wanted or v.gender == wanted.gender] or pool
    if wanted in alike:
        alike = [wanted, *alike]
    return next((v for v in alike if v.id not in taken), alike[0]).id
