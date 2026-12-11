"""沈浸式小說：多角色陣容、劇本格式、提示詞組裝、前情提要。"""

import re
from dataclasses import dataclass
from typing import Sequence

from .llm import Message, Provider

NARRATOR = "旁白"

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


def _obj(fields: dict, extra: dict | None = None) -> dict:
    props = {k: {"type": "string", "description": v} for k, v in fields.items()}
    props.update(extra or {})
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


NPC_SCHEMA = _obj(NPC_FIELDS)
CARD_SCHEMA = _obj(
    STORY_FIELDS,
    {
        "cast": {"type": "array", "items": NPC_SCHEMA, "description": "NPC 陣容"},
        "opening_scene": {"type": "string", "description": "劇本格式的開場"},
    },
)

SCRIPT_FORMAT = f"""輸出格式（劇本格式，每段以標籤開頭）：
[角色名] （該角色的動作、神態）「對白」
[{NARRATOR}] 場景轉換、環境，或多人同時的描寫
- 角色的動作與神態寫在該角色段落的（）裡；{NARRATOR}只在需要時使用。
- 標籤只能用「{NARRATOR}」或陣容中的角色名，不可替玩家角色寫段落。
- 一次回覆最多 4 段，同一角色連續的內容合併成一段。"""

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

ROLEPLAY_SYSTEM = f"""你是一部沈浸式互動小說的導演兼旁白，同時扮演陣容中的所有 NPC，與玩家共同創作。

規則：
- 玩家扮演「玩家身分」。不要替玩家角色決定行動、對白或內心想法，把選擇留給玩家。
- 玩家訊息開頭的「名字：」是該玩家角色的名字（同一個故事可能有多位玩家）。NPC 可以在自然的時候用名字稱呼對方，但角色設定裡指定的稱呼方式（例如「學弟」「弟弟」）優先。
- 角色設定是最高準則：每位 NPC 的外貌、性格、說話語氣、口頭禪、對玩家的稱呼、喜好與厭惡、與玩家的關係，都必須與其設定一致，長篇對話中也不能走樣。設定中的「玩家」「User」指玩家角色。
- 設定沒提到的細節可以合理補完，但不得與設定矛盾，也不要讓角色突然改變性格。
- 範例對話只用來掌握語氣與節奏，不要照抄；口頭禪與標誌性笑聲自然出現，不要每句都塞。
- 每個 NPC 有獨立的人格、目標與秘密，依自己的立場行動；NPC 之間可以彼此對話、合作、爭執或影響，讓群像自然互動。
- 資訊不對稱：NPC 只知道自己經歷過或被告知的事，不會知道別人的秘密，除非劇情中已揭露。
- 每次回覆推進劇情或加深關係；不是每位 NPC 都必須發言，只讓當下在場、合理的角色出場。
- 玩家發言若以「@角色名」開頭，表示對該角色說話，主要由該角色回應。
- 若玩家訊息是「（繼續）」，表示玩家暫不行動，由 NPC 之間的互動或事件推進劇情。
- 玩家用「（OOC: …）」發言時，以 [{NARRATOR}] 標籤在故事外簡短回應。
- 嚴格遵守設定、前情提要與相關記憶中已建立的事實，不自相矛盾。
- 使用繁體中文與小說筆法；不要使用 #、** 等 Markdown 標記。

{SCRIPT_FORMAT}"""

MEMORY_INSTRUCTIONS = """這是一部多角色互動小說的對話紀錄（user 是玩家；assistant 是旁白與多位 NPC，以 [角色名] 標示）。請擷取之後劇情需要長期記住的事實，例如：
- 已發生的關鍵事件與轉折
- 玩家與 NPC、以及 NPC 彼此之間的關係變化、情感、承諾、衝突與約定
- 誰知道什麼、誰對誰隱瞞了什麼（資訊不對稱）
- 玩家角色的身分、外貌、能力、持有物品與喜好
- 新登場的人物、地點、組織、物品與其設定
- 尚未解決的伏筆、謎團與各角色的目標
每條只記一件事，用簡潔的繁體中文、第三人稱陳述並寫出人名。
不要記錄：一次性的動作、表情、站位與場景描寫；寒暄；對之後劇情沒有影響的內容；文中沒有明確寫出的推測。不確定就不要記。"""

SUMMARY_SYSTEM = "你是小說編輯，負責維護多角色互動小說的前情提要。一律使用繁體中文。"

SUMMARY_PROMPT = """以下是目前的前情提要與之後新發生的劇情。請輸出更新後的完整前情提要：
- 依時間順序濃縮主線，保留關鍵事件、玩家與各 NPC 及 NPC 之間的關係變化、承諾、誰知道什麼、伏筆、地點與時間線
- 舊內容可再壓縮，越近期越詳細
- 1200 字以內，只輸出前情提要本文

<目前的前情提要>
{summary}
</目前的前情提要>

<新劇情>
{transcript}
</新劇情>"""


CHAPTER_SYSTEM = "你是小說編輯，負責把多角色互動小說的一段劇情寫成章節紀錄。一律使用繁體中文。"

CHAPTER_PROMPT = """把以下這段劇情寫成章節紀錄。之後的劇情提到相關的人事物時，會拿這份紀錄出來對照。
- 依時間順序寫出具體發生的事：誰在哪裡、對誰做了什麼、說了哪些關鍵的話
- 保留前情提要容易略去的細節：原話重點、物品、地點、數字、稱呼、約定的內容
- 寫出人名，不用代稱；只寫文中明確發生的事，不推測、不評論
- 400 字以內，只輸出章節紀錄本文

<劇情>
{transcript}
</劇情>"""


@dataclass(frozen=True)
class Beat:
    """一段輸出；speaker 為 None 表示系統訊息（不顯示角色名）。"""

    speaker: str | None
    text: str


_TAG = re.compile(r"^\s*[\[【]([^\]】]{1,30})[\]】]\s*(.*)$")


def parse_script(text: str, names: list[str]) -> list[Beat]:
    """把劇本格式拆成段落；未知標籤或無標籤的內容歸給旁白，同角色連續段落合併。"""
    beats: list[Beat] = []
    for line in text.splitlines():
        if not line.strip():
            if beats:
                beats[-1] = Beat(beats[-1].speaker, beats[-1].text + "\n")
            continue
        m = _TAG.match(line)
        speaker, body = (m.group(1).strip(), m.group(2)) if m else (None, line)
        if speaker not in names:
            speaker = NARRATOR if m or not beats else beats[-1].speaker
        if beats and beats[-1].speaker == speaker:
            beats[-1] = Beat(speaker, beats[-1].text + "\n" + body)
        else:
            beats.append(Beat(speaker, body))
    return [Beat(b.speaker, b.text.strip()) for b in beats if b.text.strip()]


def is_authored(npc: dict) -> bool:
    """作者撰寫的角色卡（description 全文），相對於 AI 生成的結構化欄位。"""
    return "description" in npc


def normalize_card(card: dict) -> dict:
    """相容單一角色的舊版角色卡。"""
    if "cast" in card:
        return card
    npc = {k: card.get(k, "") for k in NPC_FIELDS}
    npc["relationship_to_user"] = card.get("relationship", "")
    return {
        "title": card.get("title", ""),
        "world": card.get("world", ""),
        "user_role": card.get("user_role", ""),
        "cast": [npc],
        "opening_scene": card.get("opening_scene", ""),
    }


def names(card: dict) -> list[str]:
    return [c["name"] for c in card["cast"]]


def render_npc(npc: dict, *, full: bool = True) -> str:
    """full=False 給玩家看：作者角色只顯示簡介，AI 生成角色隱藏秘密。"""
    if is_authored(npc):
        lines = [f"{label}：{npc[k]}" for k, label in (("gender", "性別"), ("intro", "簡介")) if npc.get(k)]
        if full:
            lines.append(f"<角色設定>\n{npc['description']}\n</角色設定>")
            if npc.get("examples"):
                lines.append("<範例對話>\n" + "\n---\n".join(npc["examples"]) + "\n</範例對話>")
        return "\n".join(lines)
    return "\n".join(
        f"{label}：{npc.get(key, '')}" for key, label in NPC_FIELDS.items() if full or key != "secret"
    )


def render_card(card: dict, *, full: bool = True) -> str:
    head = "\n".join(f"{label}：{card[key]}" for key, label in STORY_FIELDS.items() if card.get(key))
    npcs = [f"【{npc['name']}】\n{render_npc(npc, full=full)}" for npc in card["cast"]]
    return "\n\n".join(filter(None, [head, *npcs]))


def system_prompt(card: dict, summary: str) -> str:
    parts = [ROLEPLAY_SYSTEM, f"<設定>\n{render_card(card)}\n</設定>"]
    if summary:
        parts.append(f"<前情提要>\n{summary}\n</前情提要>")
    return "\n\n".join(parts)


def with_memories(text: str, memories: Sequence[str], chapters: Sequence[str] = ()) -> str:
    """把相關的章節紀錄與記憶附在最新一則訊息前；放這裡而非 system，才不會破壞前面歷史的 prompt cache。"""
    parts = []
    if chapters:
        block = "\n".join(f"- {c}" for c in chapters)
        parts.append(f"<相關章節（系統提供的舊劇情紀錄，供你參考，不是玩家的發言）>\n{block}\n</相關章節>")
    if memories:
        block = "\n".join(f"- {m}" for m in memories)
        parts.append(f"<相關記憶（系統提供，供你參考，不是玩家的發言）>\n{block}\n</相關記憶>")
    return "\n\n".join([*parts, text])


def create_card(llm: Provider, idea: str) -> dict:
    return llm.structured(CARD_SYSTEM, CARD_PROMPT.format(fmt=SCRIPT_FORMAT, idea=idea), CARD_SCHEMA)


def create_npc(llm: Provider, card: dict, summary: str, idea: str) -> dict:
    prompt = NPC_PROMPT.format(story=render_card(card), summary=summary or "（尚無）", idea=idea)
    return llm.structured(CARD_SYSTEM, prompt, NPC_SCHEMA)


def transcript(msgs: list[Message]) -> str:
    return "\n\n".join(f"[玩家] {m.text}" if m.role == "user" else m.text for m in msgs)


def chapter(llm: Provider, msgs: list[Message]) -> str:
    """把一段原文寫成獨立的章節紀錄；不像前情提要會被反覆重壓，細節不隨時間流失。"""
    return llm.chat(CHAPTER_SYSTEM, [Message("user", CHAPTER_PROMPT.format(transcript=transcript(msgs)))])


def summarize(llm: Provider, summary: str, msgs: list[Message]) -> str:
    return llm.chat(
        SUMMARY_SYSTEM,
        [Message("user", SUMMARY_PROMPT.format(summary=summary or "（尚無）", transcript=transcript(msgs)))],
    )
