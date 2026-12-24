"""請模型寫媒體稿：角色的外觀、插畫的畫面、配音稿、影片的分鏡。"""

import logging
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace

from .card import PLAYER, Card, Traits
from .llm import Message, Provider, Refused
from .story import object_schema, transcript

log = logging.getLogger(__name__)

# 附上的前文則數；分鏡要看出故事現在在哪裡、每個人在做什麼，所以讀多一點
BEFORE = 4
FILM_BEFORE = 10
# 免費模型偶爾過載或寫壞；重寫不用錢
ATTEMPTS = 2
# 分鏡比較長，也較常寫壞
FILM_ATTEMPTS = 3


class NotWritten(Exception):
    """沒有寫成；訊息是給玩家看的原因。"""


# 不含「・」與「ー」：中文裡的外國人名也會用到
_KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
_HAN = re.compile(r"[㐀-鿿]")
_CJK = re.compile(r"[ぁ-ヿ㐀-鿿]")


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


_PEOPLE = {
    "type": "array",
    "description": "畫面裡的每個人，不含玩家",
    "items": object_schema(
        {
            "position": "在畫面的哪裡，英文，例如 on the left",
            "state": "這一刻的表情、姿勢與雙手，英文，不寫名字",
        },
        {"character": {"type": "integer", "description": "「角色」的編號；不在名單上的人填 0"}},
    ),
}

_PEOPLE_RULES = """- people：這一段在場的每個人各一筆，包括沒說話的；不在場的不要寫。
  - character 是「角色」名單上的編號。長相與平常的衣著會自動照名單帶入，不要重寫；不在名單上的人填 0，並在 state 開頭寫出外貌。
  - position 與 state 都用英文寫。position 寫在畫面的哪裡，例如 on the left、in the center background；每個人都不同。
  - state 寫這一刻的表情、姿勢，以及雙手拿什麼或放在哪裡（空手也要寫）。衣著和平常不同時才寫衣著。"""

_CAST = """<角色>
{cast}
</角色>"""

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

ILLUSTRATION = """Detailed Japanese light novel illustration, clean anime line art.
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
                    "action": "這段鏡頭裡每個人的小動作與反應，英文",
                },
                {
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
  - character 是「角色」名單上的編號，長相與衣著會自動照名單帶入；不在名單上的人填 0，並在 look 寫出外貌。

再照時間順序寫每段鏡頭。每段會分開交給不同的模型，所以每一段都要單獨看得懂，而且彼此不能矛盾：
- states：people 的每個人各一句，順序相同，最多 30 個單字：那段開始那一刻的表情、手勢，以及每隻手拿什麼或放在哪裡（空手也要寫）。不寫位置，也不寫坐著、站著或走動，那些由 position 與 moves 決定；不重寫長相與衣著。
  前面幾段已經發生的動作都做完了，不要再拍一次。已經放下、交給別人或吃完的東西，就不能還在原來的人手上。原文寫別過臉、低頭時，改成只移開視線。
- 沒有對白的敘述（動作、表情）放進前後最接近的那段鏡頭的 states 或 action，用肢體演出來。
- player：玩家最多只看得到自己的手，從畫面下緣伸進來。劇情裡有東西在玩家手上（包括剛被交到手上的），就寫拿著它的那隻手，姿勢自然放鬆，並寫出東西的樣子。只有手上真的沒有東西時，才寫 the player's hands are not visible。
  膚色、袖子與配件照「玩家的樣子」，會自動帶入，不重寫，也不要寫出和它不同的衣著。
- action：最多 50 個單字。說話的人除了說話以外的小動作，只動眼神、表情、頭、肩膀或手指，不拉扯衣物；再寫其他人聽到這些話時不出聲的反應，用位置稱呼，例如 the person on the left。表情要和 states 一致。不可以出現新的人或物品，也不要改變誰拿著什麼。
- moves：people 的每個人各一筆，順序相同。位置整支影片都不變，所以幾乎都填空字串；只有原文明確寫出某個人坐下、站起來或走到別處時，才在那一段替他寫下新的 position，要是空著的地方，並寫明在左邊、中間或右邊，再在 action 演出來。那一段的 states 寫的是他走動之前的樣子，下一段起他才在新的位置。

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
FRAME = """2D Japanese anime screenshot, clean cel shading. First-person point of view: the camera is the player's own eyes.{reference}
Bottom foreground: {player}
In front of the camera, exactly {count}, each shown only once:
{people}
Place: {place}
Suitable for all ages. No text, no speech bubbles, no subtitles."""
# 接在定場圖的提示詞後面。上次的場景換了人或位置：房間照舊，人重畫
SAME_ROOM = """
Reference image {number} shows the same place earlier. Keep its room, furniture, light, camera and drawing style, but not its people: draw only the people described above."""
# 每張開頭圖都照定場圖（或上一次有人走動後的畫面）改，人和東西才不會跳來跳去
SAME_STAGE = """
Reference image {number} is this same scene. Redraw it with the same camera, composition, room, furniture, objects, light and drawing style, and with everyone in the same spot and at the same size. Change only the expressions, gestures and hands, as described below."""
HANDS_FREE = "The player's hands are not visible."
# 接在每段鏡頭對玩家的描述後面，袖子和手才不會每段都不一樣
PLAYER_LOOK = "Whatever is visible of the player always looks like this: {look}."
RESTING = "calm neutral expression, both hands empty and relaxed"

MOTION = """2D Japanese anime, clean cel shading. First-person point of view through the player's own eyes. The camera stays still.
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
        """從 asdict 存成的 JSON 還原。附不附場景圖看它是分鏡裡的哪一張，由 stage 給，不看存的值。"""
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
        # 每段的開頭圖都附場景圖
        return cls(Scene.load(saved["frame"], True), saved["motion"], saved["moves"])


@dataclass(frozen=True)
class Spot:
    """一個人在場景的哪裡。name 為 None 是不在角色名單上的人；look 是英文外觀，空字串表示以立繪為準。"""

    name: str | None
    look: str
    position: str


@dataclass(frozen=True)
class Stage:
    """影片的場景：地點、每個人的位置，以及畫出這些的圖。

    picture 是圖的檔名，空字串表示沒有相符的圖；portraits 是畫的時候每個人的立繪（角色名 → 檔名）。兩者由 Studio 填上。
    """

    place: str
    spots: tuple[Spot, ...]
    picture: str = ""
    portraits: dict[str, str] = field(default_factory=dict)

    def dump(self) -> dict:
        """存成 JSON 的樣子；load 與 restore 讀回來。"""
        return asdict(self)

    @classmethod
    def load(cls, saved: dict) -> "Stage":
        """從 dump 存成的 JSON 還原。"""
        return cls(saved["place"], tuple(Spot(**s) for s in saved["spots"]), saved["picture"], saved["portraits"])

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

    每段的開頭圖要多附一張定場圖，有人走動之後改附走動那段的最後一格。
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
        again = SAME_ROOM.format(number=len(self.opening.people) + 1)
        return Scene(self.opening.prompt + again, self.opening.people, True)


@dataclass(frozen=True)
class Speech:
    """一段鏡頭裡要說的話：同一個人依序說的幾句。lines 是原文，performances 是對應的配音稿。"""

    speaker: str
    lines: tuple[str, ...]
    performances: tuple[Performance, ...]


@dataclass(frozen=True)
class _Person:
    """畫面裡的一個人：在哪裡、長什麼樣（spot），以及這一刻的表情與手勢。"""

    spot: Spot
    state: str


class Screenwriter:
    """recent 是最近的對話，最後一則是要做成圖片、語音或影片的回覆。

    每個方法回傳檢查過、可以直接拿去用的稿；寫不出來時丟 NotWritten。外觀取自 card，空字串表示以立繪為準。
    """

    def __init__(self, llm: Provider):
        self._llm = llm

    def _write[T](self, system: str, prompt: str, schema: dict, check: Callable[[dict], T], *, refused: str, failed: str, attempts: int = ATTEMPTS) -> T:
        """寫到 check 通過為止；check 在稿子不能用時丟 ValueError。"""
        for _ in range(attempts):
            try:
                return check(self._llm.structured(system, prompt, schema))
            except Refused:
                raise NotWritten(refused) from None
            except Exception:
                log.warning("%s", failed, exc_info=True)
        raise NotWritten(f"{failed}，請稍後再試")

    def looks(self, card: Card, names: Sequence[str]) -> list[str]:
        """替 names 各寫一句固定的英文外觀，順序相同。"""

        def check(made: dict) -> list[str]:
            try:
                # 和配音稿一樣照順序對，編號不可靠
                looks = [item["look"].strip().rstrip(".") for item in made["looks"]]
            except (KeyError, TypeError, AttributeError) as e:
                raise ValueError(f"外觀的格式不對：{e!r}") from None
            if len(looks) != len(names) or not all(looks):
                raise ValueError(f"外觀的筆數不對：要 {len(names)} 筆，拿到 {len(looks)} 筆")
            _check_english(looks)
            return looks

        failed = "角色的外觀沒有寫成功"
        prompt = LOOK_PROMPT.format(card=card.render(), names=_numbered(names))
        return self._write(LOOK_SYSTEM, prompt, LOOK_SCHEMA, check, refused=failed, failed=failed)

    def player_look(self, card: Card, wish: str = "") -> str:
        """替玩家寫一句固定的英文：影片裡看得到的手、袖子與配件。wish 是玩家自己想要的樣子。"""

        def check(made: dict) -> str:
            look = made.get("look")
            look = look.strip().rstrip(".").strip() if isinstance(look, str) else ""
            if not look:
                raise ValueError(f"玩家的樣子的格式不對：{made!r:.200}")
            if len(look.split()) > LOOK_WORDS:
                raise ValueError(f"玩家的樣子太長：{len(look.split())} 個單字")
            _check_english([look])
            return look

        failed = "你在影片裡的樣子沒有寫成功"
        prompt = PLAYER_LOOK_PROMPT.format(card=card.render(), wish=wish or "（無）")
        return self._write(LOOK_SYSTEM, prompt, PLAYER_LOOK_SCHEMA, check, refused="這個樣子我沒辦法寫", failed=failed)

    def scene(self, card: Card, recent: Sequence[Message]) -> Scene:
        """把最後一則回覆寫成插畫的描述。"""
        looks = card.looks()

        def check(made: dict) -> Scene:
            view = _fields(made, ("place", "camera"))
            people = _people(made, looks)
            if not view["place"]:
                raise ValueError("分鏡少了畫面描述")
            return Scene(ILLUSTRATION.format(people="\n".join(_staged(people)) or "Nobody is in the picture.", **view), _names(people))

        prompt = IMAGE_PROMPT.format(**_context(card, recent), cast=_cast_list(looks))
        return self._write(IMAGE_SYSTEM, prompt, IMAGE_SCHEMA, check, refused="這段畫面我沒辦法畫", failed="畫面描述沒有寫成功")

    def performances(self, card: Card, recent: Sequence[Message], lines: Sequence[tuple[str, str]], voices: Sequence[str]) -> list[Performance]:
        """把 lines（角色或旁白、中文）寫成日文配音稿，一句對一句。日文不經過簡轉繁，漢字要維持日文的寫法。"""

        def check(made: dict) -> list[Performance]:
            try:
                # 照陣列的順序對：模型常把 number 填成角色的編號，或不從 1 開始，句子本身的順序是對的
                performed = [Performance(line["text"].strip(), line["tone"].strip(), line["voice"]) for line in made["lines"]]
            except (KeyError, TypeError, AttributeError) as e:
                raise ValueError(f"配音稿的格式不對：{e!r}") from None
            if len(performed) != len(lines):
                raise ValueError(f"配音稿的句數不對：要 {len(lines)} 句，拿到 {len(performed)} 句")
            if not all(re.search(r"\w", p.text) for p in performed):
                raise ValueError("配音稿有空的句子")
            _check_japanese([p.text for p in performed])
            return performed

        prompt = READING_PROMPT.format(
            **_context(card, recent),
            voices=_numbered(voices),
            lines=_numbered([f"{name}：{' '.join(text.split())}" for name, text in lines]),
        )
        return self._write(READING_SYSTEM, prompt, READING_SCHEMA, check, refused="這段話我沒辦法唸", failed="這段話沒有翻譯成功")

    def storyboard(self, card: Card, recent: Sequence[Message], speeches: Sequence[Speech | None], last: Stage | None) -> Storyboard:
        """替最後一則回覆寫分鏡，speeches 的每一項拍一段；None 是沒有人說話的鏡頭。last 是這個故事上次拍片的場景。"""
        looks = card.looks()

        def check(made: dict) -> Storyboard:
            place = _fields(made, ("place",))["place"]
            kept, spots = _spots(made, looks)
            drafts = made.get("shots")
            if not (place and spots):
                raise ValueError("分鏡少了場景或人物")
            if not isinstance(drafts, list) or len(drafts) != len(speeches):
                raise ValueError(f"分鏡的段數不對：要 {len(speeches)} 段，拿到 {drafts!r:.200}")
            # 位置由這裡一段一段往下傳，所以只有寫在 moves 的人會換位置
            shots, now = [], spots
            for draft, speech in zip(drafts, speeches, strict=True):
                after = _moved(draft, kept, now)
                shots.append(_shot(draft, place, speech, kept, now, after, card.look(PLAYER)))
                now = after
            same = last if last and made.get("same_place") is True else None
            opening = _frame([_Person(s, RESTING) for s in spots], place, HANDS_FREE)
            return Storyboard(Stage(place, spots), Stage(place, now), same, opening, tuple(shots), card.look(PLAYER))

        said = [f"{s.speaker}：「{' '.join(s.lines)}」" if s else "（沒有人說話）" for s in speeches]
        prompt = FILM_PROMPT.format(
            **_context(card, recent, FILM_BEFORE),
            last=_stage_notes(last, list(looks)) if last else "（無）",
            cast=_cast_list(looks),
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


def _cast_list(looks: Mapping[str, str]) -> str:
    return _numbered([f"{name}：{look or '（外觀以立繪為準）'}" for name, look in looks.items()])


def _fields(made: dict, keys: Sequence[str]) -> dict[str, str]:
    try:
        view = {k: made[k].strip() for k in keys}
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"分鏡的格式不對：{e!r}") from None
    _check_english(list(view.values()))
    return view


def _listed(made: dict, looks: Mapping[str, str]) -> list[tuple[int, str | None, dict]]:
    """模型寫的 people：每個人是（第幾筆，從 0 算起；角色名，不在名單上的是 None；模型寫的那一筆）。

    模型有時把玩家也寫進來，編號填負的，那幾筆不算。同一個角色不能出現兩次。
    """
    names = [None, *looks]
    try:
        listed = [(i, names[p["character"]], p) for i, p in enumerate(made["people"]) if p["character"] >= 0]
    except (KeyError, IndexError, TypeError) as e:
        raise ValueError(f"分鏡的人物不對：{e!r}") from None
    known = [name for _, name, _ in listed if name]
    if len(known) != len(set(known)):
        raise ValueError(f"同一個角色在畫面裡出現兩次：{known}")
    return listed


def _written(person: dict, field: str) -> str:
    try:
        return person[field].strip()
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"分鏡的人物不對：{e!r}") from None


def _people(made: dict, looks: Mapping[str, str]) -> list[_Person]:
    people = [
        _Person(Spot(name, looks[name] if name else "", _written(p, "position").rstrip(".")), _written(p, "state"))
        for _, name, p in _listed(made, looks)
    ]
    if not all(p.spot.position and p.state for p in people):
        raise ValueError("分鏡沒有寫人物的位置或姿勢")
    _check_english([text for p in people for text in (p.spot.position, p.state)])
    return people


def _names(people: Sequence[_Person]) -> tuple[str, ...]:
    """有立繪的人，依畫面裡的順序。"""
    return tuple(p.spot.name for p in people if p.spot.name)


def _staged(people: Sequence[_Person]) -> Iterator[str]:
    """每個人一行：位置、照哪張立繪、外觀、這一刻的樣子。"""
    image = 0
    for p in people:
        spot = p.spot
        who = f"{spot.look}. " if spot.look else ""
        if spot.name:
            image += 1
            look = f", {spot.look}" if spot.look else ""
            who = f"the person in reference image {image}{look}. Keep the face, hair and clothes exactly as in that image. "
        yield f"{_capital(spot.position)}: {who}{p.state}"


def _check_english(texts: Sequence[str]) -> None:
    # 繪圖與影片模型不認識角色的名字
    if named := [text for text in texts if _CJK.search(text)]:
        raise ValueError(f"不是英文的外貌描述：{named}")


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


def _spots(made: dict, looks: Mapping[str, str]) -> tuple[list[int], tuple[Spot, ...]]:
    """回傳（每個人是 people 的第幾筆，從 0 算起；每個人的位置）。"""
    listed = _listed(made, looks)
    kept = [i for i, _, _ in listed]
    spots = tuple(
        Spot(name, looks[name] if name else _written(p, "look").rstrip("."), _written(p, "position").rstrip("."))
        for _, name, p in listed
    )
    _check_positions(spots)
    if not all(s.name or s.look for s in spots):
        raise ValueError("分鏡沒有寫不在名單上的人的外貌")
    _check_english([s.look for s in spots if not s.name])
    return kept, spots


def _check_positions(spots: Sequence[Spot]) -> None:
    positions = [s.position.lower() for s in spots]
    if not all(positions) or len(set(positions)) != len(positions):
        raise ValueError(f"有人沒有位置，或兩個人在同一個位置：{positions}")
    _check_english(positions)


def _moved(draft: dict, kept: list[int], spots: tuple[Spot, ...]) -> tuple[Spot, ...]:
    """這段鏡頭結束時每個人的位置。"""
    if not (moves := draft.get("moves")):
        return spots
    if not isinstance(moves, list):
        raise ValueError(f"分鏡的走位不是清單：{moves!r:.200}")
    try:
        # 照順序對：請模型填「第幾個人」時，它會從 0 或從 1 算
        to = [moves[i].strip().rstrip(".") for i in kept]
    except (IndexError, TypeError, AttributeError, KeyError) as e:
        raise ValueError(f"分鏡的走位不對：{e!r}") from None
    after = tuple(replace(s, position=position or s.position) for s, position in zip(spots, to, strict=True))
    _check_positions(after)
    return after


def _people_count(number: int) -> str:
    return "1 person" if number == 1 else f"{number} people"


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _frame(people: Sequence[_Person], place: str, player: str, stage: str = "") -> Scene:
    """stage 是提到場景圖的那一句（有 {number}），圖接在立繪後面；空字串表示不附場景圖。"""
    names, staging = _names(people), "\n".join(_staged(people))
    reference = stage.format(number=len(names) + 1) if stage else ""
    prompt = FRAME.format(reference=reference, player=player, count=_people_count(len(people)), people=staging, place=place)
    return Scene(prompt, names, bool(stage))


def _player(seen: str, look: str) -> str:
    """seen 是這段鏡頭看得到玩家的什麼；看得到時附上玩家固定的樣子。"""
    # 模型不一定照抄那一句：引號、大小寫、後面多寫幾個字都算
    unseen = seen.replace("’", "'").lower().startswith(HANDS_FREE.rstrip(".").lower())
    if not look or unseen:
        return seen
    return f"{seen.rstrip('.')}. {PLAYER_LOOK.format(look=look)}"


def _shot(
    draft: dict, place: str, speech: Speech | None, kept: list[int], now: Sequence[Spot], after: Sequence[Spot], player_look: str
) -> Shot:
    """now、after 是這段開始與結束時每個人的位置；player_look 是玩家固定的樣子，空字串表示沒有。"""
    view = _fields(draft, ("player", "action"))
    if not isinstance(draft.get("states"), list):
        raise ValueError("分鏡的 states 不是清單")
    try:
        states = [draft["states"][i].strip() for i in kept]
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise ValueError(f"分鏡沒有寫每個人的樣子：{e!r}") from None
    if not (view["player"] and all(states)):
        raise ValueError("分鏡少了畫面描述")
    _check_english(states)
    view["player"] = _player(view["player"], player_look)
    people = [_Person(s, state) for s, state in zip(now, states, strict=True)]
    moving = [f"The person {a.position} moves during this shot and ends up {b.position}." for a, b in zip(now, after, strict=True) if a != b]
    staying = " ".join([*moving, STAYING.format(who="Everyone else" if moving else "Everyone")])
    said = SILENCE
    if speech:
        speaker = next((s for s in now if s.name == speech.speaker), None)
        if not speaker:
            raise ValueError("說話的人不在畫面裡")
        look = f" ({speaker.look})" if speaker.look else ""
        lines = ", then ".join(f"{p.tone or 'naturally'}: 「{p.text}」" for p in speech.performances)
        said = SPEECH.format(speaker=f"The person {speaker.position}{look}", lines=lines)
    motion = MOTION.format(count=_people_count(len(people)), staying=staying, speech=said, **view)
    return Shot(_frame(people, place, view["player"], SAME_STAGE), motion, bool(moving))
