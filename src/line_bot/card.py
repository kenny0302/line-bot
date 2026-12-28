"""故事設定（card）：標題、世界觀、玩家身分、角色陣容、開場白。"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from .blocks import Safe, block, fill, join
from .llm import Provider
from .script import SCRIPT_FORMAT, Beat, parse_script
from .zh import to_traditional, written_in_simplified

NPC_FIELDS = {
    "name": "名字",
    "appearance": "外貌",
    "personality": "性格",
    "background": "背景經歷",
    "speech_style": "說話風格與口頭禪",
    "relationship_to_user": "與玩家角色的關係",
    "relationships": "與其他角色的關係",
    "secret": "秘密與只有自己知道的事",
    "goal": "目前的慾望與目標",
}

STORY_FIELDS = {
    "title": "故事標題",
    "world": "世界觀與故事舞台",
    "user_role": "玩家扮演的身分",
}


def object_schema(fields: dict, extra: dict | None = None) -> dict:
    props = {k: {"type": "string", "description": v} for k, v in fields.items()}
    props.update(extra or {})
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


NPC_SCHEMA = object_schema(NPC_FIELDS)

CARD_SCHEMA = object_schema(
    STORY_FIELDS,
    {
        "cast": {"type": "array", "items": NPC_SCHEMA, "description": "NPC 陣容"},
        "opening_scene": {"type": "string", "description": "劇本格式的開場"},
    },
)

CARD_SYSTEM = "你是互動小說的設定編輯，擅長把簡短構想擴充成鮮明、有張力的群像與世界設定。一律使用繁體中文。"

CARD_PROMPT = """根據以下構想建立互動小說設定。
- cast 是由 AI 扮演的 NPC 陣容：依構想決定人數（沒指定就 1–3 位），不要包含玩家角色。
- 讓每個 NPC 立體、有慾望與秘密，NPC 彼此之間要有關係與張力（同盟、競爭、愛慕、隱瞞…）。
- 構想沒提到的部分自行合理補完。
- opening_scene 是故事第一幕，150–350 字，用下列劇本格式，結尾留給玩家接話或行動的空間，不替玩家說話或做決定。

{fmt}

構想：
{idea}"""

NPC_PROMPT = """在既有故事中加入一位新 NPC。新角色要符合世界觀，並與既有角色產生關係或張力。

<故事設定>
{story}
</故事設定>

<前情提要>
{summary}
</前情提要>

新角色構想：
{idea}"""

# 寫著未滿 18 歲、中小學生或孩童的字樣，中文（繁、簡）、日文的「歳」與英文都算；全形先轉成半形再比。
# 寧可多算：只有「十二歲時」這類回憶和「大三歲」這類年齡差不算，其餘照字面
_PAST = r"(?!時|时|那年|的時候|的时候|起|以前|之前)"
_AGE = r"(?:1[0-7]|[1-9])"
# 「十六七」是十六、七歲
_NUMERAL = r"(?:十[一二三四五六七][一二三四五六七八]?|[一二三四五六七八九十])"
_DIGITS = "一二三四五六七八九十百千萬万兩两零〇廿卅"
_YEARS = "[歲岁歳]"
_GAP = r"(?<![大小差長长多])(?<![大小差長长多][他她你我妳 ])(?<![大小差長长多][他她你我妳] )"
_SCHOOL = r"(?:小[學学]|[國国]小|[國国]中|初中|高中|中[學学]|高校)"
_ENROLLED = r"(?:就[讀读]|在[讀读]|升上|[念讀读])\s*"
# 這裡和英文的 age 接連幾段空白，長度要有上限：沒有上限時遇到一長串空白要比很久
_STATED = r"年[齡龄紀纪][\s:是為为約约]{0,6}"
_UNDER_18 = re.compile(
    r"未成年|蘿莉|萝莉|正太|幼女|幼童|幼[兒儿]|女童|男童|孩童|[兒儿]童|小女孩|小男孩|幼[稚兒儿][園园]"
    r"|(?:未[滿满]|不[滿满]|不到|未[達达])\s*(?:18|十八)"
    rf"|{_SCHOOL}(?:生|部|女生|男生|女孩|男孩|少女|少年|新生|[一二三四五六]年[級级])"
    rf"|{_ENROLLED}{_SCHOOL}{_PAST}"
    r"|[國国初高小][一二三四五六](?:[學学]生|女生|男生|新生|生|班)"
    rf"|{_ENROLLED}[國国初高小][一二三四五六]{_PAST}"
    # 單獨寫的年級：「國三」「高二」「小六」。「初一」是日期、「小三」另有意思，不算
    r"|(?<![全中各外本身])(?:[國国高][一二三]|小[四五六])(?=$|[\s,，。、;；:)」的])"
    rf"|(?<!\d){_GAP}{_AGE}\s*{_YEARS}{_PAST}"
    rf"|(?<![{_DIGITS}]){_GAP}{_NUMERAL}{_YEARS}{_PAST}"
    rf"|{_STATED}{_AGE}(?!\d)"
    rf"|{_STATED}{_NUMERAL}(?![{_DIGITS}\d])"
    rf"|\b{_AGE}[\s-]*(?:years?|yrs?)[\s-]*old\b"
    rf"|\bage[ds]?[\s:]{{0,4}}(?:of\s{{1,3}})?{_AGE}\b"
    r"|\b(?:underage|child|children|kids?|loli|shota|schoolgirl|schoolboy|preteen|teens?|teenage[rd]?|toddler)\b",
    re.IGNORECASE,
)


def _plain(value: object) -> str:
    """設定裡的一項攤平成一段文字：欄位可能是清單，模型也不一定照 schema 給字串。"""
    if isinstance(value, dict):
        value = [f"{key} {_plain(item)}" for key, item in value.items()]
    if isinstance(value, (list, tuple)):
        return "\n".join(map(_plain, value))
    return unicodedata.normalize("NFKC", str(value))


# 角色名 → 要補上的 voice、look、portrait；PLAYER 是玩家，只有 look
type Traits = dict[str, dict[str, str]]
# 角色不能沒有名字，所以不會和角色撞名
PLAYER = ""
# 照圖寫的衣著只是平常穿的，不能蓋過劇情裡換的衣服
NEW_APPEARANCE = (
    "現在的外貌（衣著以外一律以這裡為準，上面或之前的劇情寫的不同就是舊的；"
    "衣著是平常穿的，劇情裡換了衣服就照劇情；這裡沒提到的照上面）"
)


def is_authored(npc: dict) -> bool:
    """作者撰寫的角色卡（description 全文），相對於 AI 生成的結構化欄位。"""
    return "description" in npc


def render_npc(npc: dict, *, full: bool = True) -> Safe:
    """full=False 給玩家看：作者角色只顯示簡介，AI 生成角色隱藏秘密。

    換過立繪、照圖寫了現在的外貌（new_appearance）時：AI 生成的角色直接換掉原本的外貌，兩份並列時故事會寫亂；
    作者角色的外貌寫在設定全文裡，全文維持原樣，另外註明以哪一份為準。
    """
    new = npc.get("new_appearance")
    if is_authored(npc):
        lines = [f"{label}：{npc[k]}" for k, label in (("gender", "性別"), ("intro", "簡介")) if npc.get(k)]
        if full:
            lines.append(block("角色設定", npc["description"]))
            if npc.get("examples"):
                lines.append(block("範例對話", "\n---\n".join(npc["examples"])))
        elif new:
            lines.append(f"外貌：{new}")
        if full and new:
            lines.append(f"{NEW_APPEARANCE}：{new}")
        return join(lines, "\n")
    if new:
        npc = npc | {"appearance": new}
    return join((f"{label}：{npc.get(key, '')}" for key, label in NPC_FIELDS.items() if full or key != "secret"), "\n")


class Underage(ValueError):
    """成人向開不了。where 是設定裡寫著未成年的地方（Card.minors）。"""

    def __init__(self, where: list[str]):
        super().__init__("、".join(where))
        self.where = where


class NameTaken(ValueError):
    """故事裡已經有叫這個名字的角色。"""

    def __init__(self, name: str):
        super().__init__(name)
        self.name = name


@dataclass(frozen=True)
class Card:
    """NPC 仍是 dict：作者角色與 AI 生成角色的欄位不同，由 render_npc 分辨。"""

    title: str
    world: str
    user_role: str
    cast: tuple[dict, ...]
    opening_scene: str
    # 影片裡看得到的玩家（手、袖子、配件）：一句固定的英文；空字串表示還沒寫
    user_look: str = ""
    # 成人向：故事的文字直接寫出親密場面。有沒有作用問 explicit()；圖片、影片、語音都不看
    adult: bool = False

    def __post_init__(self):
        # LLM 不一定照 schema 回覆；沒有名字的角色會讓之後每個用到名字的地方出錯
        for npc in self.cast:
            name = npc.get("name") if isinstance(npc, dict) else None
            if not (isinstance(name, str) and name.strip()):
                raise ValueError(f"角色沒有名字：{npc!r}")

    @classmethod
    def from_dict(cls, card: dict) -> Card:
        """讀入儲存或 LLM 產生的設定；相容單一角色的舊版角色卡。"""
        if "cast" in card:
            cast = tuple(card["cast"])
        else:
            npc = {k: card.get(k, "") for k in NPC_FIELDS}
            npc["relationship_to_user"] = card.get("relationship", "")
            cast = (npc,)
        return cls(
            title=card.get("title", ""),
            world=card.get("world", ""),
            user_role=card.get("user_role", ""),
            cast=cast,
            opening_scene=card.get("opening_scene", ""),
            user_look=card.get("user_look", ""),
            adult=card.get("adult") is True,
        )

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "world": self.world,
            "user_role": self.user_role,
            "cast": list(self.cast),
            "opening_scene": self.opening_scene,
            "user_look": self.user_look,
            "adult": self.adult,
        }

    def minors(self) -> list[str]:
        """設定寫著未成年的地方：角色名，或「標題」「世界觀」「玩家身分」「開場」。有任何一處，成人向就不作用。

        角色的每一欄都讀，不只是故事讀得到的：換過立繪之後，原本的外貌還是那個角色的年紀。
        """
        parts = [("標題", self.title), ("世界觀", self.world), ("玩家身分", [self.user_role, self.user_look]), ("開場", self.opening_scene)]
        parts += [(npc["name"], npc) for npc in self.cast]
        # 角色可以同名，也可以叫「開場」：每一項各自看，同一個名字只列一次
        return list(dict.fromkeys(where for where, text in parts if _UNDER_18.search(_plain(text))))

    def explicit(self) -> bool:
        """成人向現在有沒有作用：開著，而且設定裡沒有寫著未成年的地方。"""
        return self.adult and not self.minors()

    def with_adult(self, on: bool) -> Card:
        """開或關成人向。設定裡寫著未成年的故事開不了（丟 Underage）；關隨時可以。"""
        if on and (where := self.minors()):
            raise Underage(where)
        return replace(self, adult=on)

    def names(self) -> list[str]:
        return [npc["name"] for npc in self.cast]

    def avatars(self) -> dict[str, str]:
        """角色名 → 頭像檔名；沒有頭像的是空字串。"""
        return {npc["name"]: npc.get("avatar", "") for npc in self.cast}

    def with_npc(self, npc: dict) -> Card:
        """加一個角色。已經有同名的角色時丟 NameTaken：名字是每個角色的代號。"""
        if npc.get("name") in self.names():
            raise NameTaken(npc["name"])
        return replace(self, cast=(*self.cast, npc))

    def with_fields(self, name: str, **fields: str) -> Card:
        """改掉一個角色的欄位；name 是 PLAYER 時改玩家的，玩家只有 look。"""
        if name == PLAYER:
            if fields.keys() != {"look"}:
                raise TypeError(f"玩家只有 look：{sorted(fields)}")
            return replace(self, user_look=fields["look"])
        return replace(self, cast=tuple({**npc, **fields} if npc["name"] == name else npc for npc in self.cast))

    def with_portrait(self, name: str, filename: str, look: str = "", new_appearance: str = "") -> Card:
        """換上另一張立繪。look 與 new_appearance 是照新的圖寫的外觀（英文）與外貌（給故事用的中文）。

        沒有時都清掉，它們照的是上一張圖：外觀以圖為準，故事裡的外貌回到角色原本的設定。
        """
        return self.with_fields(name, portrait=filename, look=look, new_appearance=new_appearance)

    def redrawn(self, name: str) -> bool:
        """故事裡的外貌是不是照上傳的立繪寫的。"""
        return bool(self._npc(name).get("new_appearance"))

    def _npc(self, name: str) -> dict:
        return next(npc for npc in self.cast if npc["name"] == name)

    def appearance(self, name: str) -> str:
        """AI 生成的角色原本的外貌；作者角色寫在設定全文裡，這裡是空字串。模型不一定照 schema 寫成文字，不是文字時也是空字串。"""
        written = self._npc(name).get("appearance")
        return written.strip() if isinstance(written, str) else ""

    def voices(self) -> dict[str, str]:
        """角色名 → 朗讀用的聲音 ID；還沒選過的角色不在裡面。"""
        return {npc["name"]: npc["voice"] for npc in self.cast if npc.get("voice")}

    def looks(self) -> dict[str, str]:
        """角色名 → 固定的英文外觀；空字串表示還沒寫，或以立繪為準。"""
        return {npc["name"]: npc.get("look", "") for npc in self.cast}

    def look(self, name: str) -> str:
        """一個人固定的英文外觀，name 是 PLAYER 時是玩家的；空字串表示還沒寫，或以立繪為準。"""
        return self.user_look if name == PLAYER else self.looks()[name]

    def same(self, traits: Traits) -> bool:
        """traits 記下的聲音、外觀、立繪，是不是都還和現在一樣。"""
        now = {npc["name"]: npc for npc in self.cast} | {PLAYER: {"look": self.user_look}}
        return all(
            name in now and (now[name].get(trait) or "") == value
            for name, fields in traits.items()
            for trait, value in fields.items()
        )

    def portraits(self) -> dict[str, str]:
        """角色名 → 立繪檔名；還沒有立繪的角色不在裡面。"""
        return {npc["name"]: npc["portrait"] for npc in self.cast if npc.get("portrait")}

    def with_traits(self, traits: Traits) -> Card:
        """補上角色的聲音、外觀、立繪，以及玩家的樣子；已經有的不變。"""

        def fill(npc: dict) -> dict:
            return npc | {k: v for k, v in traits.get(npc["name"], {}).items() if not npc.get(k)}

        player = self.user_look or traits.get(PLAYER, {}).get("look", "")
        return replace(self, cast=tuple(fill(npc) for npc in self.cast), user_look=player)

    def opening_beats(self) -> list[Beat]:
        return parse_script(self.opening_scene, self.names())

    def intro(self, status: str) -> str:
        """開新故事、開始劇本、重新開始時的介紹；status 接在標題後面。"""
        lines = [f"《{self.title}》{status}", f"登場角色：{'、'.join(self.names())}"]
        if self.user_role:
            lines.append(f"你的身分：{self.user_role}")
        lines.append("（/cast 查看角色陣容）")
        return "\n".join(lines)

    def render(self, *, full: bool = True) -> Safe:
        """full=True 是給導演的完整設定；full=False 給玩家看，不含秘密。"""
        fields = self.to_dict()
        head = join((f"{label}：{fields[key]}" for key, label in STORY_FIELDS.items() if fields.get(key)), "\n")
        npcs = [join([f"【{npc['name']}】", render_npc(npc, full=full)], "\n") for npc in self.cast]
        return join(filter(None, [head, *npcs]))


def _traditional(value: Any, names: Sequence[str]) -> Any:
    """把結構化輸出裡的每段文字轉成繁體。"""
    if isinstance(value, str):
        return to_traditional(value, names)
    if isinstance(value, list):
        return [_traditional(v, names) for v in value]
    if isinstance(value, dict):
        return {k: _traditional(v, names) for k, v in value.items()}
    return value


def _new_names(made: dict, npcs: Any) -> list[str]:
    """模型剛取的名字。用繁體寫的照原樣保留；用簡體寫的和其他文字一起轉。"""
    if not isinstance(npcs, list) or written_in_simplified(json.dumps(made, ensure_ascii=False)):
        return []
    return [npc["name"] for npc in npcs if isinstance(npc, dict) and isinstance(npc.get("name"), str)]


def create_card(llm: Provider, idea: str) -> dict:
    made = llm.structured(CARD_SYSTEM, fill(CARD_PROMPT, fmt=SCRIPT_FORMAT, idea=idea), CARD_SCHEMA)
    return _traditional(made, _new_names(made, made.get("cast")))


def create_npc(llm: Provider, card: Card, summary: str, idea: str) -> dict:
    prompt = fill(NPC_PROMPT, story=card.render(), summary=summary or "（尚無）", idea=idea)
    made = llm.structured(CARD_SYSTEM, prompt, NPC_SCHEMA)
    return _traditional(made, [*card.names(), *_new_names(made, [made])])
