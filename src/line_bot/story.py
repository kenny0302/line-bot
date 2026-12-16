"""沈浸式小說：多角色陣容、劇本格式、提示詞組裝、前情提要。"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .llm import Message, Provider
from .zh import to_traditional, written_in_simplified

if TYPE_CHECKING:
    from .card import Card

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

FACTS_SCHEMA = {
    "type": "object",
    "properties": {"facts": {"type": "array", "items": {"type": "string"}, "description": "新的事實，沒有就給空陣列"}},
    "required": ["facts"],
    "additionalProperties": False,
}

FACTS_SYSTEM = """你負責替多角色互動小說記下之後劇情需要長期記住的事實。一律使用繁體中文。
對話紀錄中 [玩家] 是玩家的話，其餘是旁白與多位 NPC，以 [角色名] 標示。請擷取：
- 已發生的關鍵事件與轉折
- 玩家與 NPC、以及 NPC 彼此之間的關係變化、情感、承諾、衝突與約定
- 誰知道什麼、誰對誰隱瞞了什麼（資訊不對稱）
- 玩家角色的身分、外貌、能力、持有物品與喜好
- 新登場的人物、地點、組織、物品與其設定
- 尚未解決的伏筆、謎團與各角色的目標
每條只記一件事，單獨讀也看得懂：用簡潔的第三人稱陳述並寫出人名，不用代稱，保留時間、地點、數量等細節。
不要記錄：一次性的動作、表情、站位與場景描寫；寒暄；對之後劇情沒有影響的內容；文中沒有明確寫出的推測。不確定就不要記。"""

FACTS_PROMPT = """從「新劇情」擷取要長期記住的事實。
- 「已經記住的事實」裡有的不要重複；同一件事有了新的發展才記，並寫出變化後的結果。
- 「前文」只用來看懂新劇情裡的人和事，不要從中擷取。

<已經記住的事實>
{known}
</已經記住的事實>

<前文>
{before}
</前文>

<新劇情>
{transcript}
</新劇情>"""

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


IMAGE_SYSTEM = "你是小說插畫的分鏡師，替繪圖模型寫畫面描述。"

# 明確的性與裸露會被繪圖服務擋下，陣容裡也常有學生，所以一律畫成適合所有人看的畫面
IMAGE_PROMPT = """替「這一段」選一個最有代表性的瞬間，寫成給繪圖模型的英文描述。
- 只寫看得見的：場景、光線、在場的人各自的外貌、衣著、姿勢、表情，以及鏡頭的遠近與角度。
- 外貌依照設定，設定沒提到的就從簡。繪圖模型不認識角色，用外貌稱呼，不要寫名字。
- 「前文」與設定只用來看懂這一段；不要畫出還沒發生的事或角色的秘密。
- 畫面要適合所有年齡：不裸露、沒有性行為、不血腥。原文有這類內容時，改畫同一幕的表情、氣氛或環境。
- 風格是細緻的日系輕小說插畫，畫面裡不要有文字或對話框。
- 120 個英文單字以內，只輸出描述本身。

<設定>
{card}
</設定>

<前文>
{before}
</前文>

<這一段>
{reply}
</這一段>"""


READING_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "description": "每句對白一筆，順序與編號和原文相同",
            "items": _obj({"text": "日文對白", "tone": "語氣指示，英文"}, {"number": {"type": "integer"}, "voice": {"type": "integer", "description": "聲音編號"}}),
        },
    },
    "required": ["lines"],
    "additionalProperties": False,
}

READING_SYSTEM = "你是日語廣播劇的配音導演，把中文對白翻成自然的日語口語，並指導配音員怎麼說。"

READING_PROMPT = """把「對白」逐句翻成日文，並決定每句的語氣。
- text 是配音員要唸的日文：依角色的性格、身分、年齡與對聽話者的關係，選擇第一人稱、稱呼、敬語與語尾；意思不增不減。
  要翻成日文，不能照抄中文；人名與容易唸錯的漢字改寫成假名，同一個名字每次都用同樣的唸法。
- tone 用 10 個英文單字以內寫出這句的情緒、快慢與力道，例如 haughty and clipped, hiding embarrassment。
  先依角色的性格定調，再依這一刻的情境調整；不同角色要有明顯差別。只寫聲音，不寫動作、劇情或秘密。
- voice 是說這句的角色用的聲音，填「可用的聲音」的編號；要符合角色的性別、年齡與氣質。同一個角色每句都用同一個，不同角色不要選同一個。
- 「設定」「前文」「這一段」只用來看懂對白，不要翻譯。

<設定>
{card}
</設定>

<前文>
{before}
</前文>

<這一段>
{reply}
</這一段>

<可用的聲音>
{voices}
</可用的聲音>

<對白>
{lines}
</對白>"""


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


def system_prompt(card: "Card", summary: str) -> str:
    parts = [ROLEPLAY_SYSTEM, f"<設定>\n{card.render()}\n</設定>"]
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


def proper_names(card: "Card", msgs: Sequence[Message]) -> list[str]:
    """簡轉繁時不能改的名字：陣容，以及 msgs 裡署名的玩家。"""
    players = (m.text.partition("：") for m in msgs if m.role == "user")
    return list(dict.fromkeys([*card.names(), *(name for name, signed, _ in players if signed)]))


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
    made = llm.structured(CARD_SYSTEM, CARD_PROMPT.format(fmt=SCRIPT_FORMAT, idea=idea), CARD_SCHEMA)
    return _traditional(made, _new_names(made, made.get("cast")))


def create_npc(llm: Provider, card: "Card", summary: str, idea: str) -> dict:
    prompt = NPC_PROMPT.format(story=card.render(), summary=summary or "（尚無）", idea=idea)
    made = llm.structured(CARD_SYSTEM, prompt, NPC_SCHEMA)
    return _traditional(made, [*card.names(), *_new_names(made, [made])])


def transcript(msgs: Sequence[Message]) -> str:
    return "\n\n".join(f"[玩家] {m.text}" if m.role == "user" else m.text for m in msgs)


def chapter(llm: Provider, card: "Card", msgs: list[Message]) -> str:
    """把一段原文寫成獨立的章節紀錄；不像前情提要會被反覆重壓，細節不隨時間流失。"""
    text = llm.chat(CHAPTER_SYSTEM, [Message("user", CHAPTER_PROMPT.format(transcript=transcript(msgs)))])
    return to_traditional(text, proper_names(card, msgs))


def summary_prompt(summary: str, msgs: list[Message]) -> str:
    return SUMMARY_PROMPT.format(summary=summary or "（尚無）", transcript=transcript(msgs))


def summary_request(summary: str, msgs: list[Message]) -> str:
    """整個摘要請求的文字，用來估計大小。"""
    return SUMMARY_SYSTEM + summary_prompt(summary, msgs)


def summarize(llm: Provider, card: "Card", summary: str, msgs: list[Message]) -> str:
    text = llm.chat(SUMMARY_SYSTEM, [Message("user", summary_prompt(summary, msgs))])
    return to_traditional(text, proper_names(card, msgs))


def image_prompt(llm: Provider, card: "Card", before: Sequence[Message], reply: Message) -> str:
    """把一段回覆寫成繪圖模型用的英文畫面描述。"""
    prompt = IMAGE_PROMPT.format(card=card.render(), before=transcript(before) or "（無）", reply=reply.text)
    return llm.chat(IMAGE_SYSTEM, [Message("user", prompt)]).strip()


_KANA = re.compile(r"[ぁ-ヿ]")


@dataclass(frozen=True)
class Performance:
    """一句對白怎麼唸：日文、英文的語氣指示、模型替這個角色選的聲音（編號，1 起算，不保證有效）。"""

    text: str
    tone: str
    voice: int


def direct_reading(
    llm: Provider,
    card: "Card",
    before: Sequence[Message],
    reply: Message,
    lines: Sequence[tuple[str, str]],
    voices: Sequence[str],
) -> list[Performance]:
    """把對白 lines（角色、中文）寫成日文配音稿，一句對一句。

    少了哪一句、或沒有翻成日文時丟 ValueError。日文不經過簡轉繁，漢字要維持日文的寫法。
    """
    prompt = READING_PROMPT.format(
        card=card.render(),
        before=transcript(before) or "（無）",
        reply=reply.text,
        voices="\n".join(f"{i}. {v}" for i, v in enumerate(voices, 1)),
        lines="\n".join(f"{i}. {name}：{' '.join(text.split())}" for i, (name, text) in enumerate(lines, 1)),
    )
    made = llm.structured(READING_SYSTEM, prompt, READING_SCHEMA)
    try:
        # 照陣列的順序對：模型常把 number 填成角色的編號，或不從 1 開始，句子本身的順序是對的
        performed = [Performance(line["text"].strip(), line["tone"].strip(), line["voice"]) for line in made["lines"]]
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"配音稿的格式不對：{e!r}") from None
    if len(performed) != len(lines):
        raise ValueError(f"配音稿的句數不對：要 {len(lines)} 句，拿到 {len(performed)} 句")
    if not all(re.search(r"\w", text) for text in (p.text for p in performed)):
        raise ValueError("配音稿有空的對白")
    said = "".join(p.text for p in performed)
    # 「大丈夫」這種短句本來就可能沒有假名
    if len(said) > 8 and not _KANA.search(said):
        raise ValueError("對白沒有翻成日文")
    return performed


def extract_facts(
    llm: Provider, card: "Card", known: Sequence[str], before: Sequence[Message], msgs: Sequence[Message]
) -> list[str]:
    """從 msgs 擷取值得長期記住的新事實；模型的輸出不合格時丟 ValueError，不當成「沒有事實」。"""
    prompt = FACTS_PROMPT.format(
        known="\n".join(f"- {k}" for k in known) or "（尚無）",
        before=transcript(before) or "（無）",
        transcript=transcript(msgs),
    )
    facts = llm.structured(FACTS_SYSTEM, prompt, FACTS_SCHEMA).get("facts")
    if not isinstance(facts, list) or not all(isinstance(f, str) for f in facts):
        raise ValueError(f"記憶抽取的格式不對：{facts!r}")
    names = proper_names(card, [*before, *msgs])
    return [to_traditional(f.strip(), names) for f in facts if f.strip()]
