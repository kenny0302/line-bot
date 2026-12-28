"""劇本格式：模型的一段回覆怎麼分段、標出誰說的，以及怎麼拆回段落。"""

import re
from dataclasses import dataclass

NARRATOR = "旁白"

# /continue 時記下的玩家那句
CONTINUE = "（繼續）"

SCRIPT_FORMAT = f"""輸出格式（劇本格式，每段以標籤開頭）：
[角色名] （該角色的動作、神態）「對白」
[{NARRATOR}] 場景轉換、環境，或多人同時的描寫
- 角色的動作與神態寫在該角色段落的（）裡；{NARRATOR}只在需要時使用。
- 標籤只能用「{NARRATOR}」或陣容中的角色名，不可替玩家角色寫段落。
- 一次回覆最多 4 段，同一角色連續的內容合併成一段。"""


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
