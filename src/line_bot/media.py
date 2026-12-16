"""把一段劇情回覆做成圖片或語音：寫好畫面描述或配音稿，交給 OpenRouter 的繪圖、語音模型。"""

import base64
import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import Enum

import httpx

from . import story as st
from .card import Card
from .llm import Message, Provider, Refused

log = logging.getLogger(__name__)

# 高畫質的圖可能要一兩分鐘
TIMEOUT = 300
# 寫畫面描述、翻譯對白時附上的前文則數
BEFORE = 4
# 寫畫面描述、翻譯對白的嘗試次數
WRITE_ATTEMPTS = 2

EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}



@dataclass(frozen=True)
class Voice:
    id: str
    gender: str
    description: str


# 角色的日文聲音（Fish Audio 聲音庫的 ID）。女聲是使用者挑的，男聲是 Fish 官方的
VOICES = (
    Voice("5161d41404314212af1254556477c17d", "女", "年輕，親切、溫柔有禮"),
    Voice("46745543e52548238593a3962be77e3a", "女", "年輕，俐落、語速快"),
    Voice("63bc41e652214372b15d9416a30a60b4", "女", "年輕，明亮、熱情有活力"),
    Voice("297a6fd278df47c3b9da9bfdf55ac89a", "男", "年輕而沉穩，放鬆"),
    Voice("c496c7d0e93640a59a0befd78b47f39e", "男", "少年氣，熱血、堅定"),
    Voice("59a78821a8924989b70d2a63d588e8eb", "男", "年輕，冷靜、清楚"),
    Voice("d738c70d206149e69f8e3b6fc8af9d96", "男", "中年，溫暖、親切"),
)
# 旁白：雨薇，Fish 官方的中文女聲，台灣口音。多個聲音一起用時，每個都要指定
NARRATOR_VOICE = "ebfc2bf5a84747bab0bfcba1a6c63f79"
MAX_TONE = 80


class MediaKind(Enum):
    IMAGE = "圖片"
    SOUND = "語音"


@dataclass(frozen=True)
class Media:
    kind: MediaKind
    data: bytes
    filename: str


class MediaError(Exception):
    """沒有做出來；訊息是給玩家看的說明。"""


@dataclass(frozen=True)
class Line:
    """朗讀稿的一段；speaker 為 None 由旁白唸。"""

    speaker: str | None
    text: str


def _spoken(text: str, *, sentence: bool = False) -> str:
    """拿掉語音模型會當成指示的符號；sentence 時補上句號，唸到那裡才會停頓。"""
    text = re.sub(r"[\[\]【】<>|*]", "", text).strip()
    if not re.search(r"\w", text):
        return ""
    return f"{text}。" if sentence and text[-1] not in "。！？…" else text


def _split(name: str, text: str) -> Iterator[Line]:
    """把角色的一段拆成對白（角色唸）與動作、敘述（旁白唸）。完全沒有引號時，（）以外都當成對白。"""
    text = text.translate(str.maketrans("()“”", "（）「」"))
    quoted = "「" in text
    acting = speaking = False
    for part in re.split(r"([（）「」])", text):
        match part:
            case "（" | "）":
                acting = part == "（"
            case "「" | "」":
                speaking = part == "「"
            case _ if acting:
                if action := _spoken(part, sentence=True):
                    # 動作通常省略主詞
                    yield Line(None, action if action.startswith((name, "他", "她", "牠", "它")) else name + action)
            case _ if speaking or not quoted:
                yield Line(name, _spoken(part))
            case _:
                yield Line(None, _spoken(part, sentence=True))


def reading_lines(card: Card, reply: str) -> list[Line]:
    lines: list[Line] = []
    for beat in st.parse_script(reply, card.names()):
        if beat.speaker == st.NARRATOR:
            parts = [Line(None, _spoken(re.sub(r"[（）()]", "", beat.text)))]
        else:
            parts = _split(beat.speaker, beat.text)
        for line in parts:
            if not line.text:
                continue
            if lines and lines[-1].speaker == line.speaker:
                lines[-1] = Line(line.speaker, f"{lines[-1].text}\n{line.text}")
            else:
                lines.append(line)
    return lines


class Studio:
    """picture 與 reading 的 recent 是最近的對話，最後一則是要做成圖片或語音的回覆。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        writer: Provider,
        *,
        image_model: str | None = None,
        sound_model: str | None = None,
        narrator_voice: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self._client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=httpx.Timeout(TIMEOUT, connect=10),
            transport=transport,
        )
        # 寫畫面描述的模型
        self._writer = writer
        self._image_model, self._sound_model, self._narrator_voice = image_model, sound_model, narrator_voice or NARRATOR_VOICE

    def picture(self, card: Card, recent: Sequence[Message]) -> Media:
        if not self._image_model:
            raise MediaError("這個 bot 沒有開啟圖片功能（IMAGE_MODEL 沒有設定）")
        prompt = self._describe(card, recent)
        response = self._post(MediaKind.IMAGE, "images", {"model": self._image_model, "prompt": prompt})
        try:
            image = response.json()["data"][0]
            data = base64.b64decode(image["b64_json"])
            extension = EXTENSIONS[image.get("media_type", "image/png")]
        except (ValueError, KeyError, IndexError, TypeError):
            log.warning("unexpected image response: %.300s", response.text)
            raise MediaError("圖片沒有做出來，請稍後再試") from None
        return Media(MediaKind.IMAGE, data, f"scene.{extension}")

    def _describe(self, card: Card, recent: Sequence[Message]) -> str:
        # 免費模型偶爾過載；這一步還沒有花到繪圖的錢，可以重試
        for _ in range(WRITE_ATTEMPTS):
            try:
                if prompt := st.image_prompt(self._writer, card, recent[-BEFORE - 1 : -1], recent[-1]):
                    return prompt
            except Refused:
                raise MediaError("這段畫面我沒辦法畫") from None
            except Exception:
                log.warning("write image prompt failed", exc_info=True)
        raise MediaError("圖片沒有做出來：寫畫面描述的模型沒有回應，請稍後再試")

    def reading(self, card: Card, recent: Sequence[Message]) -> tuple[Media, dict[str, str]]:
        """朗讀 recent 的最後一則：旁白唸中文，角色用各自的聲音唸日文。

        一併回傳這次替還沒有聲音的角色選的聲音（Card.with_voices 要的內容），存起來之後才不會變。
        """
        if not self._sound_model:
            raise MediaError("這個 bot 沒有開啟語音功能（SOUND_MODEL 沒有設定）")
        lines = reading_lines(card, recent[-1].text)
        if not lines:
            raise MediaError("這段回覆沒有可以唸的內容")
        said = [line for line in lines if line.speaker]
        performed = self._direct(card, recent, said) if said else []
        casting = self._cast(card, [(line.speaker, p.voice) for line, p in zip(said, performed, strict=True)])
        directed = iter(performed)
        voices = card.voices() | casting
        turns = []
        for line in lines:
            if line.speaker:
                p = next(directed)
                turn = {"text": _spoken(p.text), "voice": voices[line.speaker], "instructions": _spoken(p.tone)[:MAX_TONE]}
            else:
                turn = {"text": line.text, "voice": self._narrator_voice}
            turns.append({k: v for k, v in turn.items() if v})
        # Telegram 與 Discord 都能直接播放 mp3；pcm 還要另外轉檔
        body = {"model": self._sound_model, "input": turns, "response_format": "mp3"}
        response = self._post(MediaKind.SOUND, "audio/speech", body)
        if not response.content or not response.headers.get("content-type", "").startswith("audio/"):
            log.warning("unexpected speech response: %.300s", response.text)
            raise MediaError("語音沒有做出來，請稍後再試")
        return Media(MediaKind.SOUND, response.content, "scene.mp3"), casting

    def _direct(self, card: Card, recent: Sequence[Message], said: list[Line]) -> list[st.Performance]:
        voices = [f"{v.gender}，{v.description}" for v in VOICES]
        script = [(line.speaker, line.text) for line in said]
        for _ in range(WRITE_ATTEMPTS):
            try:
                return st.direct_reading(self._writer, card, recent[-BEFORE - 1 : -1], recent[-1], script, voices)
            except Refused:
                raise MediaError("這段對白我沒辦法唸") from None
            except Exception:
                log.warning("direct reading failed", exc_info=True)
        raise MediaError("語音沒有做出來：對白沒有翻譯成功，請稍後再試")

    def _cast(self, card: Card, picks: list[tuple[str, int]]) -> dict[str, str]:
        """替還沒有聲音的角色定下聲音；picks 是每句的（角色、模型選的編號），以第一句為準。"""
        taken = set(card.voices().values())
        casting: dict[str, str] = {}
        for name, number in picks:
            if name not in card.voices() and name not in casting:
                casting[name] = self._available(number, taken).id
                taken.add(casting[name])
        return casting

    @staticmethod
    def _available(number: object, taken: set[str]) -> Voice:
        """模型選的聲音已經有人用時，換同性別還沒用過的；都用完了才重複。"""
        wanted = VOICES[number - 1] if isinstance(number, int) and 1 <= number <= len(VOICES) else None
        if wanted and wanted.id not in taken:
            return wanted
        free = (v for v in VOICES if v.id not in taken and (not wanted or v.gender == wanted.gender))
        return next(free, wanted or VOICES[0])

    def _post(self, kind: MediaKind, path: str, body: dict) -> httpx.Response:
        # 不自動重試：逾時的那一次可能已經計費
        try:
            response = self._client.post(path, json=body)
        except httpx.HTTPError as e:
            log.warning("%s request failed: %r", path, e)
            raise MediaError(f"{kind.value}沒有做出來，請稍後再試") from None
        if response.is_success:
            return response
        log.warning("%s failed: model=%s %s %.500s", path, body["model"], response.status_code, response.text)
        match response.status_code:
            case 402:
                reason = "OpenRouter 的餘額不足"
            case 429:
                reason = "請求太頻繁，或今天的免費次數用完了"
            case 400 | 403 | 404 | 422:
                reason = "服務不接受這個請求，可能是內容被擋下，或模型設定不對"
            case _:
                reason = "請稍後再試"
        raise MediaError(f"{kind.value}沒有做出來：{reason}")
