"""故事設定（card）：標題、世界觀、玩家身分、角色陣容、開場白。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .story import NPC_FIELDS, STORY_FIELDS, Beat, parse_script

# 寫著未滿 18 歲、中小學生或孩童外表的字樣。寧可多算：「十二歲時」這類回憶、「大三歲」這類年齡差不算，其餘照字面
_PAST = r"(?!時|那年|的時候|起|以前|之前)"
_UNDER_18 = re.compile(
    r"未成年|蘿莉|正太|幼女|女童|男童"
    r"|(?:小學|國小|國中|初中|高中|中學)(?:生|部|[一二三四五六]年級)"
    r"|[國初高][一二三](?:學生|生)"
    rf"|(?<![\d大小差長])(?:1[0-7]|[1-9])\s*歲{_PAST}"
    rf"|(?<![一二三四五六七八九十百千萬兩大小差長])(?:十[一二三四五六七]|[一二三四五六七八九十])歲{_PAST}"
)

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


def render_npc(npc: dict, *, full: bool = True) -> str:
    """full=False 給玩家看：作者角色只顯示簡介，AI 生成角色隱藏秘密。

    換過立繪、照圖寫了現在的外貌（new_appearance）時：AI 生成的角色直接換掉原本的外貌，兩份並列時故事會寫亂；
    作者角色的外貌寫在設定全文裡，全文維持原樣，另外註明以哪一份為準。
    """
    new = npc.get("new_appearance")
    if is_authored(npc):
        lines = [f"{label}：{npc[k]}" for k, label in (("gender", "性別"), ("intro", "簡介")) if npc.get(k)]
        if full:
            lines.append(f"<角色設定>\n{npc['description']}\n</角色設定>")
            if npc.get("examples"):
                lines.append("<範例對話>\n" + "\n---\n".join(npc["examples"]) + "\n</範例對話>")
        elif new:
            lines.append(f"外貌：{new}")
        if full and new:
            lines.append(f"{NEW_APPEARANCE}：{new}")
        return "\n".join(lines)
    if new:
        npc = npc | {"appearance": new}
    return "\n".join(f"{label}：{npc.get(key, '')}" for key, label in NPC_FIELDS.items() if full or key != "secret")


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
    # 成人向：故事的文字直接寫出親密場面。只有 story.system_prompt 讀它，圖片、影片、語音都不看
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
        """設定寫著未成年的地方：角色名，或「世界觀」「玩家身分」。有任何一處，成人向就不作用。"""
        parts = {"世界觀": self.world, "玩家身分": self.user_role} | {npc["name"]: render_npc(npc) for npc in self.cast}
        return [where for where, text in parts.items() if _UNDER_18.search(text)]

    def names(self) -> list[str]:
        return [npc["name"] for npc in self.cast]

    def avatars(self) -> dict[str, str]:
        """角色名 → 頭像檔名；沒有頭像的是空字串。"""
        return {npc["name"]: npc.get("avatar", "") for npc in self.cast}

    def with_npc(self, npc: dict) -> Card:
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

    def render(self, *, full: bool = True) -> str:
        """full=True 是給導演的完整設定；full=False 給玩家看，不含秘密。"""
        fields = self.to_dict()
        head = "\n".join(f"{label}：{fields[key]}" for key, label in STORY_FIELDS.items() if fields.get(key))
        npcs = [f"【{npc['name']}】\n{render_npc(npc, full=full)}" for npc in self.cast]
        return "\n\n".join(filter(None, [head, *npcs]))
