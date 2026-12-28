"""請模型寫媒體稿：角色的外觀、插畫的畫面、配音稿、影片的分鏡。"""

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace

from .blocks import fill
from .card import PLAYER, Card, Traits, object_schema
from .draft import Draft
from .figures import (
    HANDS_FREE,
    OUTFIT_FIELD,
    OUTFIT_RULES,
    Figure,
    Spot,
    cast_list,
    last_outfits,
    player_seen,
    read_outfit,
    read_spots,
    staged,
    with_portraits,
)
from .llm import Message, Provider, Refused
from .records import transcript
from .zh import to_traditional

log = logging.getLogger(__name__)

# 附上的前文則數；分鏡要看出故事現在在哪裡、每個人在做什麼，所以讀多一點
BEFORE = 4
FILM_BEFORE = 10
# 免費模型偶爾過載或寫壞；重寫不用錢
ATTEMPTS = 2
# 外貌每一輪都會放進故事的提示詞，不讓它變成一大段；要求的是 150 字以內
LONGEST_APPEARANCE = 300
# 模型偶爾把別的欄位填進來，例如 found=true
SHORTEST_LOOK, LONGEST_LOOK = 3, 80
SHORTEST_APPEARANCE = 4
# 分鏡比較長，也較常寫壞
FILM_ATTEMPTS = 3


class NotWritten(Exception):
    """沒有寫成；訊息是給玩家看的原因。"""


# 不含「・」與「ー」：中文裡的外國人名也會用到
_KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
_HAN = re.compile(r"[㐀-鿿]")


LOOK_SCHEMA = {
    "type": "object",
    "properties": {
        "looks": {
            "type": "array",
            "description": "每個角色一筆，順序和「要寫的角色」相同",
            "items": object_schema({"look": "外觀，英文，不寫名字"}, {"number": {"type": "integer"}}),
        },
    },
    "required": ["looks"],
    "additionalProperties": False,
}

LOOK_SYSTEM = "你是日本動畫的角色設計師，替每個角色定下固定的外觀。"

PLAYER_LOOK_SCHEMA = object_schema({"look": "玩家的手與袖子，英文"})
# 這一句會接在每段鏡頭的提示詞裡，而且玩家可以用 /mylook 決定內容：不讓它變成一大段。
# 提示詞要的是 25 個單字以內；模型數不準，多幾個字不值得重寫一次
LOOK_WORDS = 40

# 影片是玩家的視角，最多只看得到自己的手：只定下那裡看得到的東西
PLAYER_LOOK_PROMPT = """影片是從玩家的眼睛看出去的，玩家最多只看得到自己伸進畫面的手和前臂。替玩家寫下這一部分固定的樣子，之後每段影片都照這份畫，所以要具體到任何人畫出來都一樣。
- look 是一個英文名詞片語，25 個單字以內，依序寫：膚色與手的樣子、袖子（哪種衣服、顏色、長度；短袖或無袖就寫露出的前臂）、手上或手腕上固定的配件（沒有就不寫）。
  例如 slender light-skinned hands, the cuffs of a charcoal gray hoodie, a black digital watch on the left wrist。
- 「玩家想要的樣子」有寫時照它寫，只補上它沒提到的；沒寫時依玩家的身分與世界觀，選平常穿的衣服。
- 只寫這些：不寫臉、頭髮、身材、名字、表情、動作、手上拿的東西。衣著要適合所有年齡觀看。

<設定>
{card}
</設定>

<玩家想要的樣子>
{wish}
</玩家想要的樣子>"""

LOOK_PROMPT = """替「要寫的角色」逐一寫下固定的外觀。之後每張圖、每段影片都照這份畫，所以要具體到任何人畫出來都一樣。
- look 是一個英文名詞片語，40 個單字以內，依序寫：年齡與性別、髮色與髮型、眼睛顏色、平常的衣著與顏色、明顯的特徵。
  例如 a 22-year-old woman with a short black bob, dark brown eyes, wearing a white shirt and a deep blue work apron。
- 設定寫到的照設定；沒寫到的依性格與身分補上明確的細節。角色之間的髮型、髮色、衣著要容易分辨。
- 只寫外觀：不寫名字、表情、動作、手上的東西、性格或秘密。衣著要適合所有年齡觀看。

<設定>
{card}
</設定>

<要寫的角色>
{names}
</要寫的角色>"""

SEEN_SCHEMA = object_schema(
    {"look": "外觀，英文", "appearance": "外貌，繁體中文"},
    {"found": {"type": "boolean", "description": "圖裡看得出一個可以當成角色的人物"}},
)

# 不附上角色的設定：附了之後，模型有時會把原本的髮色或秘密一起寫進來
SEEN_PROMPT = """附上的圖是一個故事角色的立繪。照圖寫下這個角色固定的樣子，之後的故事、圖片與影片都以此為準。
- found：圖裡有一個可以當成角色的人物（動物或怪物也算）就填 true；只有風景、物品或文字時填 false，其他欄填空字串。有好幾個人時寫最主要的那一個。
- look：一個英文名詞片語，40 個單字以內，依序寫：性別、髮色與髮型、眼睛顏色、衣著與顏色、明顯的特徵。
  例如 a woman with a short black bob, dark brown eyes, wearing a white shirt and a deep blue work apron。
- appearance：同樣的內容用繁體中文寫，150 字以內，給寫小說的人看。
- 只寫圖上看得到的外觀，不猜年齡與身高；不寫表情、動作、背景或手上的東西。衣著要適合所有年齡觀看。"""

KEPT_SYSTEM = "你從文字裡摘錄資料，只照抄，不改寫。"

KEPT_SCHEMA = object_schema(
    {}, {"kept": {"type": "array", "items": {"type": "string"}, "description": "逐字照抄的片段；沒有寫就給空清單"}}
)

KEPT_PROMPT = """從下面這段角色外貌裡，摘錄寫到角色本人年齡與身高的片段。
- 每個片段都要和原文一字不差，而且越短越好，只留年齡或身高本身。
- 年齡包括「外表十六歲」「實際三百歲」「二十出頭」「中年」「高中生」這些說法；身高包括「高挑」「嬌小」。
- 頭髮、眼睛、衣著，以及物品的尺寸都不要抄。例如「十五、六歲的銀髮少女，身高 150 公分，背著 120 公分的大劍」是「十五、六歲」與「身高 150 公分」兩段。
- 都沒有寫就給空清單。

<外貌>
{appearance}
</外貌>"""
# 抄到這些就是把舊的樣子也留下來了；單看「穿」「眼」不行，「穿越前三十歲」「一眼看去約三十歲」是對的
_OLD_LOOK = re.compile(r"[長短金銀黑白紅棕褐灰藍綠紫粉頭捲直]髮|馬尾|辮|鬍|眼睛|瞳|眸|[身著]穿|穿[著戴]|戴著")
_AGE_OR_HEIGHT = re.compile(r"[\d一二三四五六七八九十百]|歲|公分")


_PEOPLE = {
    "type": "array",
    "description": "畫面裡的每個人，不含玩家",
    "items": object_schema(
        {
            "position": "在畫面的哪裡，英文，例如 on the left",
            "outfit": OUTFIT_FIELD,
            "state": "這一刻的表情、姿勢與雙手，英文，不寫名字",
        },
        {"character": {"type": "integer", "description": "「角色」的編號；不在名單上的人填 0"}},
    ),
}

_PEOPLE_RULES = f"""- people：這一段在場的每個人各一筆，包括沒說話的；不在場的不要寫。
  - character 是「角色」名單上的編號。長相與平常的衣著會自動照名單帶入，不要重寫；不在名單上的人填 0，並在 state 開頭寫出外貌。
  - position 與 state 都用英文寫。position 寫在畫面的哪裡，例如 on the left、in the center background；每個人都不同。
{OUTFIT_RULES}
  - state 寫這一刻的表情、姿勢，以及雙手拿什麼或放在哪裡（空手也要寫），不寫衣著。"""

_CAST = """<角色>
{cast}
</角色>

<上次的衣著>
{outfits}
</上次的衣著>"""

IMAGE_SCHEMA = object_schema({"place": "場景，英文", "camera": "鏡頭的遠近與角度，英文"}, {"people": _PEOPLE})

IMAGE_SYSTEM = "你是小說插畫的分鏡師，替繪圖模型寫畫面描述。"

# 明確的性與裸露會被繪圖服務擋下，陣容裡也常有學生，所以一律畫成適合所有人看的畫面
IMAGE_PROMPT = f"""替「這一段」選一個最有代表性的瞬間，寫成給繪圖模型的描述。全部用英文，每欄 60 個單字以內，只寫看得見的，不寫名字。
- 先決定那一刻每個人在哪裡、每隻手拿著什麼，各欄照這個寫，不能矛盾。已經放下、交給別人的東西，就不在原來的人手上；同一件東西在整個畫面只出現一次。
{_PEOPLE_RULES}
- place：地點、光線、背景，以及主要物品各在哪裡；同一件東西只能在一個地方。
- camera：鏡頭的遠近與角度。
- 「前文」與設定只用來看懂這一段；不要畫出還沒發生的事或角色的秘密。
- 畫面要適合所有年齡：不裸露、沒有性行為、不血腥。原文有這類內容時，改畫同一幕的表情、氣氛或環境。

<設定>
{{card}}
</設定>

<前文>
{{before}}
</前文>

<這一段>
{{reply}}
</這一段>

{_CAST}"""

# 畫風跟著立繪；都不在角色名單上時沒有立繪可以照
LIKE_PORTRAITS = (
    "2D Japanese anime illustration in the drawing style of the character reference images: the same line work, colors, shading, "
    "skin and light. Where they differ, draw everyone in the style most of them share."
)
OWN_STYLE = "2D Japanese anime illustration, clean line art."

ILLUSTRATION = """{style}
{people}
Place: {place}
Camera: {camera}
Suitable for all ages. No text, no speech bubbles."""

PORTRAIT = """2D Japanese anime character design illustration, clean cel shading. One person only: {look}.
Standing and facing the viewer, shown from the knees up, calm neutral expression, both hands empty at the sides. Plain light gray background, even light.
Suitable for all ages. No text."""


def portrait(look: str) -> str:
    """照一句外觀畫立繪的提示詞。"""
    return PORTRAIT.format(look=look)


READING_SCHEMA = {
    "type": "object",
    "properties": {
        "lines": {
            "type": "array",
            "description": "「對白」的每一行一筆，順序與編號和原文相同",
            "items": object_schema({"text": "日文", "tone": "語氣指示，英文"}, {"number": {"type": "integer"}, "voice": {"type": "integer", "description": "聲音編號；旁白填 0"}}),
        },
    },
    "required": ["lines"],
    "additionalProperties": False,
}

READING_SYSTEM = "你是日語廣播劇的配音導演，把中文的對白與旁白翻成自然的日語，並指導配音員怎麼說。"

READING_PROMPT = """把「對白」逐句翻成日文，並決定每句的語氣。
- text 是配音員要唸的日文：依角色的性格、身分、年齡與對聽話者的關係，選擇第一人稱、稱呼、敬語與語尾；意思不增不減。
  要翻成日文，不能照抄中文；人名與容易唸錯的漢字改寫成假名，同一個名字每次都用同樣的唸法。
- tone 用 10 個英文單字以內寫出這句的情緒、快慢與力道，例如 haughty and clipped, hiding embarrassment。
  先依角色的性格定調，再依這一刻的情境調整；不同角色要有明顯差別。只寫聲音，不寫動作、劇情或秘密。
- voice 是說這句的角色用的聲音，填「可用的聲音」的編號；要符合角色的性別、年齡與氣質。同一個角色每句都用同一個，不同角色不要選同一個。
- 「對白」裡標成「旁白」的那幾行是敘述：翻成朗讀小說用的日文，用常體；敘述裡稱玩家的「你」一律翻成「あなた」。tone 平靜，隨場面調整快慢；只有旁白的 voice 填 0。
- 「設定」「前文」「這一段」只用來看懂要翻的句子，裡面的句子不要另外加進來。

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


FILM_SCHEMA = object_schema(
    {
        "plan": "先用三到六句話想清楚：地點、誰在場、各在哪裡、每隻手拿著什麼、依序發生什麼；只給你自己看，可以用中文",
        "place": "場景，英文；整支影片共用",
        "player_outfit": "玩家現在的衣著，英文；和「玩家的樣子」一樣時填空字串",
    },
    {
        "same_place": {"type": "boolean", "description": "故事現在的地點和「上次的場景」是不是同一個地方；沒有上次的場景時填 false"},
        "people": {
            "type": "array",
            "description": "整支影片會看到的每個人，不含玩家",
            "items": object_schema(
                {
                    "position": "影片開始時在畫面的哪裡、坐著或站著，英文，例如 on the left, seated at the table",
                    "look": "只有不在「角色」名單上的人才寫外貌，英文；其他人留空",
                    "outfit": OUTFIT_FIELD,
                },
                {"character": {"type": "integer", "description": "「角色」的編號；不在名單上的人填 0"}},
            ),
        },
        "shots": {
            "type": "array",
            "description": "照「鏡頭」的順序，每段一筆",
            "items": object_schema(
                {
                    "player": "鏡頭開始時看得到玩家的什麼，英文",
                    "action": "這段鏡頭裡說話的人的小動作，英文；沒有人說話時寫每個人的",
                    "reactions": "其他人的反應，英文；沒有就填空字串",
                },
                {
                    "wide": {"type": "boolean", "description": "這段是不是一定要看到說話的人以外的人，或玩家的手"},
                    "states": {
                        "type": "array",
                        "description": "鏡頭開始時每個人的表情、手勢與雙手，英文；筆數和順序與 people 相同",
                        "items": {"type": "string"},
                    },
                    "moves": {
                        "type": "array",
                        "description": "這段鏡頭裡每個人換到哪裡、坐著或站著，英文；筆數和順序與 people 相同，沒有換位置的填空字串",
                        "items": {"type": "string"},
                    },
                },
            ),
        },
    },
)

FILM_SYSTEM = "你是日本動畫的導演，把小說的一段拍成連續的第一人稱鏡頭。你最在意的是連貫：同一個地方、同一群人、位置不會無故改變。"

FILM_PROMPT = f"""把「這一段」拍成 {{count}} 段連續的鏡頭，依序接起來就是整段劇情。每段要說的對白已經排好，列在「鏡頭」；shots 要剛好 {{count}} 筆，順序相同。鏡頭就是玩家的眼睛，從頭到尾都在同一個位置、朝同一個方向。
先讀完「前文」與「這一段」，在 plan 想好整段怎麼演，再定下場景與每個人的位置，最後才寫每段鏡頭。除了 plan，所有欄位都只能用英文寫，一個中文字都不能有，不寫名字，只寫看得見的。

先定下整支影片不變的東西：
- place：30～60 個單字，地點、光線、背景，以及主要物品各在哪裡。同一件東西只能在一個地方；會被拿走、吃完的東西不寫。
- same_place：故事還在「上次的場景」那個地方時填 true，place 照抄上次的，只改劇情真的改變的地方；people 裡的人也從上次最後的位置開始，用一樣的寫法。
- people：這一段出現的每個人都從第一段鏡頭到最後一段都在畫面裡，包括還沒說話的；中途才進來的人，一開始就站在門口或畫面邊緣。
  - position 最多 12 個單字，例如 on the left, seated at the table。每個人都不同，不互相遮住，臉都朝著鏡頭、看得到嘴；說話最多的人離鏡頭最近。
  - character 是「角色」名單上的編號，長相與平常的衣著會自動照名單帶入；不在名單上的人填 0，並在 look 寫出外貌。
{OUTFIT_RULES}
- player_outfit：玩家現在穿的和「玩家的樣子」不同時才寫，規則和 outfit 一樣，但只寫手和前臂看得到的部分，例如 the sleeves of a black raincoat；一樣就填空字串。

再照時間順序寫每段鏡頭。每段會分開交給不同的模型，所以每一段都要單獨看得懂，而且彼此不能矛盾：
- states：people 的每個人各一句，順序相同，最多 30 個單字：那段開始那一刻的表情、手勢，以及每隻手拿什麼或放在哪裡（空手也要寫）。不寫位置，也不寫坐著、站著或走動，那些由 position 與 moves 決定；不重寫長相與衣著。
  前面幾段已經發生的動作都做完了，不要再拍一次。已經放下、交給別人或吃完的東西，就不能還在原來的人手上。原文寫別過臉、低頭時，改成只移開視線。
- 沒有對白的敘述（動作、表情）放進前後最接近的那段鏡頭的 states、action 或 reactions，用肢體演出來。
- player：玩家最多只看得到自己的手，從畫面下緣伸進來。劇情裡有東西在玩家手上（包括剛被交到手上的），就寫拿著它的那隻手，姿勢自然放鬆，並寫出東西的樣子。只有手上真的沒有東西時，才寫 the player's hands are not visible。
  膚色、袖子與配件會自動帶入，這裡不要寫。
- wide：填 false 的那段只拍說話的人，看不到別人，也看不到玩家的手。只有這兩種情形填 true：說話的人以外，有人做了劇情裡重要的動作，例如拔劍、倒下、抱住別人；或玩家的手拿著東西、碰到別人、正在接或遞東西。
  別人只是聽著、點頭、換表情，或玩家的手只是放著、垂著時，都填 false。
  重要的動作在那段的 states 寫成剛做完的樣子，例如劍已經握在手上，開頭圖才畫得出來。
- action：最多 30 個單字。說話的人除了說話以外的小動作，只動眼神、表情、頭、肩膀或手指，不拉扯衣物。只寫說話的人，不要提到其他人；沒有人說話的鏡頭才寫每個人的動作。
- reactions：最多 30 個單字。其他人不出聲的反應與動作，用位置稱呼，例如 the person on the left；沒有別人就填空字串。
  action 與 reactions 的表情要和 states 一致，不可以出現新的人或物品，也不要改變誰拿著什麼。
- moves：people 的每個人各一筆，順序相同。位置整支影片都不變，所以幾乎都填空字串；只有原文明確寫出某個人坐下、站起來或走到別處時，才在那一段替他寫下新的 position，要是空著的地方，並寫明在左邊、中間或右邊，再演出來：說話的人寫在 action，其他人寫在 reactions。那一段的 states 寫的是他走動之前的樣子，下一段起他才在新的位置。

- 「前文」與設定只用來看懂這一段；不要畫出還沒發生的事或角色的秘密。
- 畫面要適合所有年齡：不裸露、沒有性行為、不血腥。原文有這類內容時，改拍同一幕的表情或氣氛。

<設定>
{{card}}
</設定>

<前文>
{{before}}
</前文>

<這一段>
{{reply}}
</這一段>

<上次的場景>
{{last}}
</上次的場景>

{_CAST}

<玩家的樣子>
{{player}}
</玩家的樣子>

<鏡頭>
{{shots}}
</鏡頭>"""

# 定場圖、開頭圖與動作用同一份欄位組成，才不會一個說碗在桌上、一個說在手上
FRAME = """{style} First-person point of view: the camera is the player's own eyes.{reference}
Bottom foreground: {player}
In front of the camera, exactly {count}, each shown only once:
{people}
Place: {place}
Suitable for all ages. No text, no speech bubbles, no subtitles."""
# 接在定場圖的提示詞後面。上次的場景換了人或位置：房間照舊，人重畫
SAME_ROOM = """
Reference image {number} shows the same place earlier. Keep its room, furniture, light and camera, but not its people or its drawing style: draw only the people described above."""
# 畫風還固定的那一版寫的分鏡要用原本的文字：定場圖照整段提示詞認，差一個字就會重畫，拍好的片段也要重新付費。
# 半成品只留兩天，這一版部署滿兩天後可以刪掉
SAME_ROOM_BEFORE = """
Reference image {number} shows the same place earlier. Keep its room, furniture, light, camera and drawing style, but not its people: draw only the people described above."""
# 每張開頭圖都照定場圖（或上一次有人走動後的畫面）改，人和東西才不會跳來跳去
SAME_STAGE = """
Reference image {number} is this same scene. Redraw it with the same camera, composition, room, furniture, objects, light and drawing style, and with everyone in the same spot and at the same size. Change only the expressions, gestures and hands, as described below."""
RESTING = "calm neutral expression, both hands empty and relaxed"

# 說話者的中近景。人在畫面裡太小時，影片模型會自己把他拉到鏡頭前，臉也重新編一張，所以一開始就畫近。
# 不附定場圖：附了會照遠景的構圖畫，或是同一個人畫兩次
CLOSE = """{style} First-person point of view: the camera is the player's own eyes, looking straight at one person.
Medium close-up of exactly 1 person, shown only once, filling the middle of the picture from the waist up, with the whole head in the picture and the face large, clear and turned to the camera.
This person is {person}
In the room this person is here: {position}. The view has already moved close to them, so they are large in the middle of the picture, not far away.
Place: {place}
Only the part of the place right behind this person is visible, softly out of focus.
{player}
Suitable for all ages. No text, no speech bubbles, no subtitles."""

MOTION = """2D Japanese anime in exactly the drawing style of the first frame: the same line work, colors, shading, skin and light. First-person point of view through the player's own eyes. The camera stays still.
There are exactly {count}, the same as in the first frame; nobody else ever appears and nobody is shown twice. {staying}
Everyone's face, hair and clothes stay exactly as in the first frame. Everyone keeps holding exactly what they hold in it, and nothing new appears. {player}
{action}
{speech}
Suitable for all ages. No music, no subtitles, no text."""

# 只寫「留在原地」時，動作大的人會整個撲到鏡頭前
STAYING = (
    "{who} stays in place, seated or standing as in the first frame, at the same distance from the camera "
    "and at the same size until the last frame; nobody leans or comes toward the camera, however lively the gesture."
)

SPEECH = """{speaker} says in Japanese, {lines}. Only this person's mouth moves; everyone else stays silent with their mouth closed.
Sound: only this voice, with almost no background noise."""
SILENCE = "Nobody speaks and every mouth stays closed. Sound: quiet ambience of the place."


@dataclass(frozen=True)
class Scene:
    """繪圖用的提示詞，以及它提到哪些參考圖：people 是畫面裡的角色名，他們的立繪依序是 reference image 1、2…；
    stage 表示後面還接一張場景圖。"""

    prompt: str
    people: tuple[str, ...]
    stage: bool = False

    @classmethod
    def load(cls, saved: dict, stage: bool) -> "Scene":
        """從 asdict 存成的 JSON 還原。附不附場景圖由 stage 給。"""
        return cls(saved["prompt"], tuple(saved["people"]), stage)


@dataclass(frozen=True)
class Performance:
    """一句對白或旁白怎麼唸：日文、英文的語氣指示、模型替這個角色選的聲音（編號，1 起算，不保證有效；旁白不使用）。"""

    text: str
    tone: str
    voice: int


@dataclass(frozen=True)
class Shot:
    """一段鏡頭的開頭圖與動作，都是英文提示詞。moves 表示有人在這段換了位置。"""

    frame: Scene
    motion: str
    moves: bool

    @classmethod
    def load(cls, saved: dict) -> "Shot":
        """從 asdict 存成的 JSON 還原。"""
        # 還沒有中近景的那一版沒有記附不附場景圖：每段都附
        return cls(Scene.load(saved["frame"], saved["frame"].get("stage", True)), saved["motion"], saved["moves"])


@dataclass(frozen=True)
class Stage:
    """影片的場景：地點、每個人的位置與衣著，以及畫出這些的圖。player_outfit 是玩家的衣著，空字串表示和平常一樣；
    player_look 是那時玩家固定的樣子。away 是不在這支影片裡、但之前換過衣服的人，position 是上次入鏡的位置。

    style 是畫圖時要求的畫風，空字串是畫風還固定的那一版畫的。
    picture 是圖的檔名，空字串表示沒有相符的圖；portraits 是畫的時候每個人的立繪（角色名 → 檔名）。兩者由 Studio 填上。
    """

    place: str
    spots: tuple[Spot, ...]
    picture: str = ""
    portraits: dict[str, str] = field(default_factory=dict)
    player_outfit: str = ""
    player_look: str = ""
    away: tuple[Spot, ...] = ()
    style: str = ""

    def outfits(self, card: Card) -> tuple[tuple[Spot, ...], str]:
        """現在還算數的衣著：（換過衣服的人，玩家的衣著）。衣著是和當時的外觀比的，所以外觀改過的人從平常的衣著重新開始。"""
        looks = card.looks()
        changed = tuple(s for s in (*self.spots, *self.away) if s.outfit and s.name in looks and looks[s.name] == s.look)
        return changed, self.player_outfit if self.player_look == card.look(PLAYER) else ""

    def shows(self, start: "Stage", portraits: dict[str, str]) -> bool:
        """這個場景的圖能不能直接當 start 的定場圖：地點、每個人的位置與衣著、畫風都一樣，照的也是同一批立繪（角色名 → 檔名）。"""
        return self.portraits == portraits and (self.place, self.spots, self.style) == (start.place, start.spots, start.style)

    def drawn(self, picture: str, portraits: dict[str, str]) -> "Stage":
        """畫好了：picture 是圖的檔名（沒有圖是空字串），portraits 是畫的時候每個人的立繪檔名。"""
        return replace(self, picture=picture, portraits=portraits)

    def undrawn(self, last: "Stage") -> "Stage":
        """這次沒有畫場景：記著 last 的圖，下一支才認得這個房間。不記立繪，下次圖裡的人才會重畫。"""
        return replace(self, picture=last.picture)

    def dump(self) -> dict:
        """存成 JSON 的樣子；load 與 restore 讀回來。"""
        return asdict(self)

    @classmethod
    def load(cls, saved: dict) -> "Stage":
        """從 dump 存成的 JSON 還原。"""
        spots, away = (tuple(Spot(**s) for s in people) for people in (saved["spots"], saved.get("away", ())))
        # 還沒有衣著的那一版存的場景沒有 outfit、away 與玩家的兩項
        player = saved.get("player_outfit", ""), saved.get("player_look", "")
        return cls(saved["place"], spots, saved["picture"], saved["portraits"], *player, away, saved.get("style", ""))

    @classmethod
    def restore(cls, saved: object) -> "Stage | None":
        """存下的場景；沒有存，或是另一版的格式時是 None，影片就從新的場景開始。"""
        if not saved:
            return None
        try:
            return cls.load(saved)
        except (KeyError, TypeError):
            log.warning("saved stage has another format", exc_info=True)
            return None


@dataclass(frozen=True)
class Storyboard:
    """整支影片的稿。start、end 是影片開始與結束時的場景，opening 是畫 start 的定場圖用的；
    last 是劇情還在同一個地方時，上次影片的場景；player 是寫的時候玩家固定的樣子，
    空字串表示那時還沒有。

    看得到全部的人的鏡頭，開頭圖要多附一張定場圖，有人走動之後改附走動那段的最後一格；說話者的中近景不附。
    """

    start: Stage
    end: Stage
    last: Stage | None
    opening: Scene
    shots: tuple[Shot, ...]
    player: str

    @classmethod
    def load(cls, saved: dict) -> "Storyboard":
        """從 asdict 存成的 JSON 還原。"""
        return cls(
            Stage.load(saved["start"]),
            Stage.load(saved["end"]),
            saved["last"] and Stage.load(saved["last"]),
            # 定場圖要不要附之前的圖，畫的時候才知道：見 establishing
            Scene.load(saved["opening"], False),
            tuple(Shot.load(s) for s in saved["shots"]),
            # 玩家還沒有固定樣子的那一版寫的稿沒有這一項
            saved.get("player", ""),
        )

    def looks(self) -> Traits:
        """提示詞裡照抄了誰的外觀：設定裡的改了，這份稿就不能用。沒有入鏡的人不在裡面。"""
        return {s.name: {"look": s.look} for s in self.start.spots if s.name} | {PLAYER: {"look": self.player}}

    def establishing(self, earlier: bool) -> Scene:
        """定場圖。earlier 表示附上同一個地方之前的圖：房間照它畫，人重畫。"""
        if not earlier:
            return self.opening
        again = (SAME_ROOM if self.start.style else SAME_ROOM_BEFORE).format(number=len(self.opening.people) + 1)
        return Scene(self.opening.prompt + again, self.opening.people, True)


@dataclass(frozen=True)
class Speech:
    """一段鏡頭裡要說的話：同一個人依序說的幾句。lines 是原文，performances 是對應的配音稿。"""

    speaker: str
    lines: tuple[str, ...]
    performances: tuple[Performance, ...]


@dataclass(frozen=True)
class Seen:
    """照立繪寫下的樣子：look 給圖片與影片（英文），appearance 給故事（中文）。"""

    look: str
    appearance: str


def _one_line(text: str) -> str:
    """換行會讓它看起來像設定的另一欄，改成標點。"""
    return re.sub(r"([，。、；：！？]?)[^\S\n]*\n\s*", lambda m: m[1] or "，", to_traditional(text))


class Screenwriter:
    """recent 是最近的對話，最後一則是要做成圖片、語音或影片的回覆。

    每個方法回傳檢查過、可以直接拿去用的稿；寫不出來時丟 NotWritten。外觀取自 card，空字串表示以立繪為準。
    """

    def __init__(self, llm: Provider):
        self._llm = llm

    def _write[T](self, system: str, prompt: str, schema: dict, check: Callable[[Draft], T], *, refused: str, failed: str, attempts: int = ATTEMPTS, **attached: bytes) -> T:
        """寫到 check 通過為止；check 在稿子不能用時丟 ValueError。attached 是附給模型的圖（picture）。"""
        for _ in range(attempts):
            try:
                return check(Draft(self._llm.structured(system, prompt, schema, **attached)))
            except Refused:
                raise NotWritten(refused) from None
            except Exception:
                log.warning("%s", failed, exc_info=True)
        raise NotWritten(f"{failed}，請稍後再試")

    def looks(self, card: Card, names: Sequence[str]) -> list[str]:
        """替 names 各寫一句固定的英文外觀，順序相同。"""

        def check(draft: Draft) -> list[str]:
            # 和配音稿一樣照順序對，編號不可靠
            looks = [item.phrase("look") for item in draft.drafts("looks")]
            if len(looks) != len(names):
                raise ValueError(f"外觀的筆數不對：要 {len(names)} 筆，拿到 {len(looks)} 筆")
            return looks

        failed = "角色的外觀沒有寫成功"
        prompt = fill(LOOK_PROMPT, card=card.render(), names=_numbered(names))
        return self._write(LOOK_SYSTEM, prompt, LOOK_SCHEMA, check, refused=failed, failed=failed)

    def seen(self, picture: bytes, before: str = "") -> Seen:
        """看著立繪（JPEG）寫下角色的樣子。模型要看得懂圖。before 是會被取代的外貌：裡面的年齡與身高留在新的外貌開頭。"""

        def check(draft: Draft) -> Seen | None:
            if draft.value("found") is False:
                return None
            appearance = _one_line(draft.raw("appearance"))
            if len(_HAN.findall(appearance)) < SHORTEST_APPEARANCE or len(appearance) > LONGEST_APPEARANCE:
                raise ValueError(f"外貌太短、太長或不是中文：{appearance:.200}")
            look = draft.phrase("look")
            if not SHORTEST_LOOK <= len(look.split()) <= LONGEST_LOOK:
                raise ValueError(f"外觀太短或太長：{look:.200}")
            return Seen(look, appearance)

        seen = self._write(
            LOOK_SYSTEM, SEEN_PROMPT, SEEN_SCHEMA, check, refused="模型不願意描述這張圖，可以換一張試試", failed="沒有看懂這張圖", picture=picture
        )
        if not seen:
            raise NotWritten("圖裡看不出角色的樣子，可以換一張試試")
        kept = self._age_and_height(before) if before else ""
        return replace(seen, appearance=f"{kept}。{seen.appearance}") if kept else seen

    def _age_and_height(self, appearance: str) -> str:
        """外貌裡圖上看不出來的年齡與身高；沒有寫是空字串。"""

        def check(draft: Draft) -> str:
            made = draft.value("kept")
            if not isinstance(made, list) or not all(isinstance(piece, str) for piece in made):
                raise ValueError(f"不是文字的清單：{made!r:.200}")
            pieces = []
            for piece in (piece.strip(" \n，。、；") for piece in made):
                if piece not in appearance:
                    if _AGE_OR_HEIGHT.search(piece):
                        raise ValueError(f"原文沒有寫：{piece:.200}")
                    # 沒有可以抄的時候，模型有時會寫「無」
                    continue
                if found := _OLD_LOOK.search(piece):
                    raise ValueError(f"抄到了圖上看得到的「{found.group()}」：{piece:.200}")
                if piece:
                    pieces.append(piece)
            return _one_line("，".join(pieces))

        failed = "原本的年齡與身高沒有整理成功"
        return self._write(KEPT_SYSTEM, fill(KEPT_PROMPT, appearance=appearance), KEPT_SCHEMA, check, refused=failed, failed=failed)

    def player_look(self, card: Card, wish: str = "") -> str:
        """替玩家寫一句固定的英文：影片裡看得到的手、袖子與配件。wish 是玩家自己想要的樣子。"""

        def check(draft: Draft) -> str:
            look = draft.phrase("look")
            if len(look.split()) > LOOK_WORDS:
                raise ValueError(f"玩家的樣子太長：{len(look.split())} 個單字")
            return look

        failed = "你在影片裡的樣子沒有寫成功"
        prompt = fill(PLAYER_LOOK_PROMPT, card=card.render(), wish=wish or "（無）")
        return self._write(LOOK_SYSTEM, prompt, PLAYER_LOOK_SCHEMA, check, refused="這個樣子我沒辦法寫", failed=failed)

    def scene(self, card: Card, recent: Sequence[Message], last: Stage | None = None) -> Scene:
        """把最後一則回覆寫成插畫的描述。last 是這個故事上次拍片的場景，衣著從那裡接下去。"""
        looks = card.looks()
        changed = last.outfits(card)[0] if last else ()

        def check(draft: Draft) -> Scene:
            view = {"place": draft.english("place"), "camera": draft.english("camera", blank=True)}
            figures = [Figure(spot, person.english("state")) for _, spot, person in read_spots(draft, looks, changed)]
            people = "\n".join(staged(figures)) or "Nobody is in the picture."
            names = with_portraits([f.spot for f in figures])
            return Scene(ILLUSTRATION.format(style=_style(names), people=people, **view), names)

        prompt = fill(IMAGE_PROMPT, **_context(card, recent), cast=cast_list(looks), outfits=last_outfits(changed))
        return self._write(IMAGE_SYSTEM, prompt, IMAGE_SCHEMA, check, refused="這段畫面我沒辦法畫", failed="畫面描述沒有寫成功")

    def performances(self, card: Card, recent: Sequence[Message], lines: Sequence[tuple[str, str]], voices: Sequence[str]) -> list[Performance]:
        """把 lines（角色或旁白、中文）寫成日文配音稿，一句對一句。日文不經過簡轉繁，漢字要維持日文的寫法。"""

        def check(draft: Draft) -> list[Performance]:
            # 照陣列的順序對：模型常把 number 填成角色的編號，或不從 1 開始，句子本身的順序是對的
            performed = [Performance(line.raw("text"), line.raw("tone"), line.value("voice")) for line in draft.drafts("lines")]
            if len(performed) != len(lines):
                raise ValueError(f"配音稿的句數不對：要 {len(lines)} 句，拿到 {len(performed)} 句")
            if not all(re.search(r"\w", p.text) for p in performed):
                raise ValueError("配音稿有空的句子")
            _check_japanese([p.text for p in performed])
            return performed

        prompt = fill(
            READING_PROMPT,
            **_context(card, recent),
            voices=_numbered(voices),
            lines=_numbered([f"{name}：{' '.join(text.split())}" for name, text in lines]),
        )
        return self._write(READING_SYSTEM, prompt, READING_SCHEMA, check, refused="這段話我沒辦法唸", failed="這段話沒有翻譯成功")

    def storyboard(self, card: Card, recent: Sequence[Message], speeches: Sequence[Speech | None], last: Stage | None) -> Storyboard:
        """替最後一則回覆寫分鏡，speeches 的每一項拍一段；None 是沒有人說話的鏡頭。last 是這個故事上次拍片的場景。"""
        looks = card.looks()
        changed, player_outfit = last.outfits(card) if last else ((), "")

        def check(draft: Draft) -> Storyboard:
            place, wearing = draft.english("place"), read_outfit(draft, "player_outfit", player_outfit)
            people = read_spots(draft, looks, changed)
            # 每個人是 people 的第幾筆：shots 裡的清單照同樣的順序
            kept, spots = [i for i, _, _ in people], tuple(spot for _, spot, _ in people)
            if not spots:
                raise ValueError("分鏡裡沒有人")
            if not all(s.name or s.look for s in spots):
                raise ValueError("分鏡沒有寫不在名單上的人的外貌")
            _check_apart(spots)
            drafts = draft.drafts("shots")
            if len(drafts) != len(speeches):
                raise ValueError(f"分鏡的段數不對：要 {len(speeches)} 段，拿到 {len(drafts)} 段")
            # 位置由這裡一段一段往下傳，所以只有寫在 moves 的人會換位置
            shots, now = [], spots
            for shot, speech in zip(drafts, speeches, strict=True):
                after = _moved(shot, kept, now)
                player = player_seen(shot.english("player"), card.look(PLAYER), wearing)
                # 有好幾個人時，第一段先讓玩家看到誰在哪裡
                wide = shot.flag("wide") or (not shots and len(spots) > 1)
                shots.append(_shot(shot, place, speech, kept, now, after, player, wide))
                now = after
            same = last if last and draft.flag("same_place") else None
            opening = _frame([Figure(s, RESTING) for s in spots], place, HANDS_FREE)
            present = with_portraits(spots)
            away = tuple(s for s in changed if s.name not in present)
            start = Stage(place, spots, player_outfit=wearing, player_look=card.look(PLAYER), away=away, style=_style(present))
            return Storyboard(start, replace(start, spots=now), same, opening, tuple(shots), card.look(PLAYER))

        said = [f"{s.speaker}：「{' '.join(s.lines)}」" if s else "（沒有人說話）" for s in speeches]
        prompt = fill(
            FILM_PROMPT,
            **_context(card, recent, FILM_BEFORE),
            last=_stage_notes(last, list(looks)) if last else "（無）",
            cast=cast_list(looks),
            outfits=last_outfits(changed, player_outfit),
            player=card.look(PLAYER) or "（還沒決定）",
            count=len(said),
            shots=_numbered(said),
        )
        return self._write(
            FILM_SYSTEM, prompt, FILM_SCHEMA, check, refused="這段畫面我沒辦法拍", failed="分鏡沒有寫成功", attempts=FILM_ATTEMPTS
        )


def _context(card: Card, recent: Sequence[Message], before: int = BEFORE) -> dict[str, str]:
    """每份提示詞共用的欄位：設定、前文、這一段。"""
    return {"card": card.render(), "before": transcript(recent[-before - 1 : -1]) or "（無）", "reply": recent[-1].text}


def _numbered(items: Sequence[str]) -> str:
    return "\n".join(f"{i}. {item}" for i, item in enumerate(items, 1))


def _check_japanese(texts: Sequence[str]) -> None:
    # 「大丈夫」這種短句本來就可能沒有假名，所以短的合起來看；長的逐句看，才不會被其他句的假名蓋過
    for said in ["".join(texts), *texts]:
        if len(_HAN.findall(said)) > 6 and not _KANA.search(said):
            raise ValueError(f"沒有翻成日文：{said:.20}")


def _stage_notes(stage: Stage, names: list[str]) -> str:
    """上次的場景，寫成和 people 一樣的格式。"""
    people = [
        f"character {names.index(s.name) + 1 if s.name in names else 0}: {s.position}{f' ({s.look})' if not s.name else ''}"
        for s in stage.spots
    ]
    return f"place: {stage.place}\n上次最後每個人的位置：\n" + "\n".join(people)


def _check_apart(spots: Sequence[Spot]) -> None:
    positions = [s.position.lower() for s in spots]
    if len(set(positions)) != len(positions):
        raise ValueError(f"兩個人在同一個位置：{positions}")


def _moved(shot: Draft, kept: list[int], spots: tuple[Spot, ...]) -> tuple[Spot, ...]:
    """這段鏡頭結束時每個人的位置。"""
    if not shot.given("moves"):
        return spots
    # 照順序對：請模型填「第幾個人」時，它會從 0 或從 1 算
    after = tuple(replace(s, position=to or s.position) for s, to in zip(spots, shot.phrases("moves", kept), strict=True))
    _check_apart(after)
    return after


def _people_count(number: int) -> str:
    return "1 person" if number == 1 else f"{number} people"


def _style(names: Sequence[str]) -> str:
    """names 是附了立繪的人。"""
    return LIKE_PORTRAITS if names else OWN_STYLE


def _frame(figures: Sequence[Figure], place: str, player: str, stage: str = "") -> Scene:
    """stage 是提到場景圖的那一句（有 {number}），圖接在立繪後面；空字串表示不附場景圖。"""
    names, people = with_portraits([f.spot for f in figures]), "\n".join(staged(figures))
    reference = stage.format(number=len(names) + 1) if stage else ""
    prompt = FRAME.format(style=_style(names), reference=reference, player=player, count=_people_count(len(figures)), people=people, place=place)
    return Scene(prompt, names, bool(stage))


def _close(figure: Figure, place: str) -> Scene:
    """只有 figure 一個人的中近景；他要在角色名單上。"""
    spot, names = figure.spot, with_portraits([figure.spot])
    person = f"{spot.drawn(1)}{figure.state}"
    return Scene(CLOSE.format(style=_style(names), person=person, position=spot.position, place=place, player=HANDS_FREE), names)


def _shot(
    shot: Draft, place: str, speech: Speech | None, kept: list[int], now: Sequence[Spot], after: Sequence[Spot], player: str, wide: bool
) -> Shot:
    """now、after 是這段開始與結束時每個人的位置；player 是看得到玩家的什麼。

    wide 是要看到全部的人；沒有人說話或有人走動時也是，下一段才接得下去。其他的只拍說話的人。
    """
    figures = [Figure(s, state) for s, state in zip(now, shot.sentences("states", kept), strict=True)]
    moving = [f"The person {a.position} moves during this shot and ends up {b.position}." for a, b in zip(now, after, strict=True) if a != b]
    action, reactions = shot.english("action", blank=True), shot.english("reactions", blank=True)
    speaker = next((f for f in figures if speech and f.spot.name == speech.speaker), None)
    if speech and not speaker:
        raise ValueError("說話的人不在畫面裡")
    if speaker and not wide and not moving:
        # 畫面裡只有他一個人，不用位置認人
        frame, seen, player, who = _close(speaker, place), [speaker], HANDS_FREE, ""
    else:
        frame, seen, action = _frame(figures, place, player, SAME_STAGE), figures, f"{action}\n{reactions}".strip()
        who = f" {speaker.spot.position}" if speaker else ""
    said = SILENCE
    if speaker:
        lines = ", then ".join(f"{p.tone or 'naturally'}: 「{p.text}」" for p in speech.performances)
        said = SPEECH.format(speaker=f"The person{who}{speaker.spot.aside()}", lines=lines)
    staying = " ".join([*moving, STAYING.format(who="Everyone else" if moving else "Everyone")])
    motion = MOTION.format(count=_people_count(len(seen)), staying=staying, player=player, action=action, speech=said)
    return Shot(frame, motion, bool(moving))
