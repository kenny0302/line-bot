"""把一段劇情回覆做成圖片、語音或影片：決定角色的聲音與樣子，排好每個步驟，並守住花費。"""

import hashlib
import json
import logging
import math
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Protocol

import httpx

from . import story as st
from .avatars import portrait_jpg
from .card import PLAYER, Card, Traits
from .dub import GAP, dub, join, last_frame, speech_seconds, split_text
from .llm import Message, Provider
from .openrouter import LONGEST_CLIP, OpenRouter, OrderLost, Picture, ServiceError
from .screenplay import (
    BEFORE,
    PORTRAIT,
    SAME_ROOM,
    NotWritten,
    Performance,
    Scene,
    Screenwriter,
    Shot,
    Speech,
    Stage,
    Storyboard,
)
from .takes import Takes
from .turn import Cancelled

log = logging.getLogger(__name__)

# 免費的語音模型偶爾過載
SPEAK_ATTEMPTS = 3
SPEAK_WAIT = 5
# 一段鏡頭最短幾秒；對白前後留一點不說話的時間
SHORTEST_SHOT = 5
BREATH = 1.0
# 一次錄一句，太長的對白先切開，才不會超過一段鏡頭
LINE_CHARS = 40
# 一支影片最長幾秒：再長檔案會塞不進 Discord，費用也會失控
FILM_SECONDS = 150
# 同時拍幾段
SHOTS_AT_ONCE = 3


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
    VIDEO = "影片"


@dataclass(frozen=True)
class Media:
    """做好的檔案。resend 表示成品還留著，送到聊天室之後要呼叫 delivered；沒有送到時，再下一次指令會拿到同一份。"""

    kind: MediaKind
    data: bytes
    filename: str
    resend: bool = field(default=False, compare=False)
    delivered: Callable[[], None] = field(default=lambda: None, compare=False)


class MediaError(Exception):
    """沒有做出來；訊息是給玩家看的說明。"""


class Commission(Protocol):
    """一次指令的委託人，替 Studio 連到故事、玩家與每日額度。"""

    def keep(self, traits: Traits) -> Card:
        """存下剛替角色決定的聲音、外觀或立繪，或替玩家決定的樣子，回傳補好的設定。做到一半失敗時，已經存下的下次不會重做。"""

    def check(self) -> None:
        """玩家已經收回指令或那段回覆時丟 Cancelled；每次要花錢之前都會問。"""

    def stage(self) -> Stage | None:
        """這段回覆之前，故事上次拍片的場景。"""

    def keep_stage(self, stage: Stage) -> None:
        """記住拍完這段回覆之後的場景，之後的影片從這裡接下去。"""

    def claim(self) -> None:
        """佔用今天的一支影片；用完時丟 MediaError。一次指令最多佔用一支。"""

    def release(self) -> None:
        """這次沒有花錢拍影片，把 claim 佔用的還回去。"""


@contextmanager
def _making(kind: MediaKind) -> Iterator[None]:
    """裡面不管出什麼錯，外面都只會看到 MediaError 或 Cancelled。"""
    try:
        yield
    except (MediaError, Cancelled):
        raise
    except (NotWritten, ServiceError) as e:
        raise MediaError(f"{kind.value}沒有做出來：{e}") from None
    except Exception:
        log.exception("making %s failed", kind.name)
        raise MediaError(f"{kind.value}沒有做出來，請稍後再試") from None


@dataclass(frozen=True)
class Line:
    """朗讀稿的一段；speaker 為 None 由旁白唸。"""

    speaker: str | None
    text: str


_sleep = time.sleep


def find_voice(key: str) -> str | None:
    """VOICES 的編號或 Fish Audio 的聲音 ID → 聲音 ID；都不是時回傳 None。"""
    if re.fullmatch(r"[0-9a-f]{32}", key):
        return key
    return VOICES[int(key) - 1].id if re.fullmatch(r"[1-9]", key) and int(key) <= len(VOICES) else None


def _voice_list() -> list[str]:
    return [f"{v.gender}，{v.description}" for v in VOICES]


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


def _reference(portrait: Path) -> str:
    """立繪當成參考圖時的 data URL。"""
    return Picture(portrait.read_bytes(), "image/jpeg").url


@dataclass(frozen=True)
class _Take:
    """錄好的一句對白。"""

    line: Line
    performance: Performance
    audio: bytes
    seconds: float


def _group(takes: Sequence[_Take]) -> list[list[_Take]]:
    """哪幾句拍在同一段鏡頭：同一個人連著說的放一起，換人說話或放不下時換下一段。"""
    shots: list[list[_Take]] = []
    for take in takes:
        if shots and shots[-1][0].line.speaker == take.line.speaker and _length([*shots[-1], take]) <= LONGEST_CLIP:
            shots[-1].append(take)
        else:
            shots.append([take])
    return shots


def _length(takes: Sequence[_Take]) -> float:
    return sum(t.seconds for t in takes) + GAP * (len(takes) - 1) + BREATH if takes else 0


def _duration(takes: Sequence[_Take]) -> int:
    return min(max(math.ceil(_length(takes)), SHORTEST_SHOT), LONGEST_CLIP)


@dataclass
class _Attempt:
    """一次 film：做到哪裡、角色目前的設定、這次有沒有花錢拍影片。

    used 是影片實際用到的聲音、外觀、立繪：角色名 → 欄位 → 值；PLAYER 是玩家的樣子。
    """

    done: Takes
    commission: Commission
    card: Card
    claimed: bool = False
    paid: bool = False
    used: dict[str, dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    _claiming: threading.Lock = field(default_factory=threading.Lock)

    def keep(self, traits: Traits) -> Card:
        self.card = self.commission.keep(traits)
        return self.card

    def check(self) -> None:
        """每次要花錢之前都會問：玩家沒有收回，而且今天還有額度。"""
        self.commission.check()
        self.claim()

    def claim(self) -> None:
        with self._claiming:
            if not self.claimed:
                self.commission.claim()
                self.claimed = True

    def finish(self, film: bytes, stage: Stage) -> bytes:
        self.done.put("stage", json.dumps(asdict(stage)).encode())
        self.done.put(["film", self.used], film)
        self.done.put("used", json.dumps(self.used).encode())
        return film

    def finished(self) -> bytes | None:
        """已經拍好的成品；片中的角色後來換了聲音或樣子就不算。"""
        if not (saved := self.done.find("used")):
            return None
        looks = self.card.looks() | {PLAYER: self.card.user_look}
        now = {"voice": self.card.voices(), "look": looks, "portrait": self.card.portraits()}
        self.used = json.loads(saved)
        if all(now[trait].get(name) == value for name, traits in self.used.items() for trait, value in traits.items()):
            return self.done.find(["film", self.used])
        self.used = defaultdict(dict)
        return None

    def keep_stage(self) -> None:
        """記住成品的場景。內容相同的對話共用一支影片，所以拿現成的影片時也要記。"""
        try:
            self.commission.keep_stage(Stage.load(json.loads(self.done.find("stage") or b"{}")))
        except (KeyError, TypeError):
            log.warning("finished film has no usable stage")

    def deliver(self, film: bytes) -> None:
        self.done.close(["film", self.used], film)


class Studio:
    """picture、reading、film 的 recent 是最近的對話，最後一則是要做成圖片、語音或影片的回覆。

    三者失敗時都只丟 MediaError，玩家收回指令時丟 Cancelled。角色第一次用到的聲音、外觀、立繪，以及玩家在影片裡的樣子，在這裡決定。
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        writer: Provider,
        *,
        image_model: str | None = None,
        sound_model: str | None = None,
        video_model: str | None = None,
        narrator_voice: str | None = None,
        portrait_dir: Path,
        stage_dir: Path,
        film_dir: Path,
        transport: httpx.BaseTransport | None = None,
    ):
        self._writer = Screenwriter(writer)
        self._service = OpenRouter(
            base_url, api_key, image_model=image_model, sound_model=sound_model, video_model=video_model, transport=transport
        )
        self._narrator_voice = narrator_voice or NARRATOR_VOICE
        self._portrait_dir, self._stage_dir, self._film_dir = portrait_dir, stage_dir, film_dir
        # 同一段回覆同時只拍一支
        self._filming: defaultdict[tuple[str, ...], threading.Lock] = defaultdict(threading.Lock)
        # 同一張立繪或定場圖同時只畫一次
        self._drawing: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)

    def picture(self, card: Card, recent: Sequence[Message], commission: Commission) -> Media:
        if not self._service.image_model:
            raise MediaError("這個 bot 沒有開啟圖片功能（IMAGE_MODEL 沒有設定）")
        with _making(MediaKind.IMAGE):
            card = self._design(card, commission)
            scene = self._writer.scene(card, recent)
            portraits = self._portraits(card, scene.people, commission)
            commission.check()
            picture = self._service.draw(scene.prompt, [_reference(portraits[name]) for name in scene.people])
            return Media(MediaKind.IMAGE, picture.data, f"scene.{picture.extension}")

    def _design(self, card: Card, commission: Commission) -> Card:
        """替還沒有外觀也沒有立繪的角色寫下固定的外觀。"""
        names = [name for name, look in card.looks().items() if not look and not self._portrait(card, name)]
        if not names:
            return card
        looks = self._writer.looks(card, names)
        return commission.keep({name: {"look": look} for name, look in zip(names, looks, strict=True)})

    def outfit(self, card: Card, wish: str) -> str:
        """照玩家想要的樣子，寫下影片裡固定的那一句英文。"""
        if not self._service.video_model:
            raise MediaError("這個 bot 沒有開啟影片功能（VIDEO_MODEL 沒有設定）")
        try:
            return self._writer.player_look(card, wish)
        except NotWritten as e:
            raise MediaError(str(e)) from None

    def _portrait(self, card: Card, name: str) -> Path | None:
        filename = card.portraits().get(name)
        path = self._portrait_dir / filename if filename else None
        return path if path and path.is_file() else None

    def _portraits(self, card: Card, people: Sequence[str], commission: Commission) -> dict[str, Path]:
        """每個人的立繪；還沒有立繪的先畫一張存起來。"""
        portraits = {}
        for name in people:
            path = self._portrait(card, name)
            if not path:
                look = card.looks()[name]
                # 立繪的檔案不見時用原本的檔名補回去
                filename = card.portraits().get(name) or f"auto-{hashlib.sha256(look.encode()).hexdigest()[:16]}.jpg"
                path = self._portrait_dir / filename
                self._paint(path, commission, PORTRAIT.format(look=look), [], "3:4")
                card = commission.keep({name: {"portrait": filename}})
                # 同時有另一個指令先畫好時，以先存下的為準
                path = self._portrait(card, name) or path
            portraits[name] = path
        return portraits

    def _paint(self, path: Path, commission: Commission, prompt: str, references: Sequence[str], aspect_ratio: str) -> None:
        """畫一張之後會一直拿來參考的圖，存成 path；已經有了就不畫。"""
        with self._drawing[path]:
            if not path.is_file():
                commission.check()
                portrait_jpg(self._service.draw(prompt, references, aspect_ratio).data, path)

    def reading(self, card: Card, recent: Sequence[Message], commission: Commission) -> Media:
        """朗讀 recent 的最後一則：旁白唸中文，角色用各自的聲音唸日文。"""
        if not self._service.sound_model:
            raise MediaError("這個 bot 沒有開啟語音功能（SOUND_MODEL 沒有設定）")
        lines = reading_lines(card, recent[-1].text)
        if not lines:
            raise MediaError("這段回覆沒有可以唸的內容")
        with _making(MediaKind.SOUND):
            said = [line for line in lines if line.speaker]
            performed = self._direct(card, recent, said) if said else []
            voices = self._cast(card, [(line.speaker, p.voice) for line, p in zip(said, performed, strict=True)], commission)
            directed = iter(performed)
            turns = []
            for line in lines:
                if line.speaker:
                    turns.append(self._turn(next(directed), voices[line.speaker]))
                else:
                    turns.append({"text": line.text, "voice": self._narrator_voice})
            commission.check()
            return Media(MediaKind.SOUND, self._service.speak(turns), "scene.mp3")

    def _direct(self, card: Card, recent: Sequence[Message], said: Sequence[Line]) -> list[Performance]:
        return self._writer.performances(card, recent, [(line.speaker, line.text) for line in said], _voice_list())

    @staticmethod
    def _turn(p: Performance, voice: str) -> dict[str, str]:
        turn = {"text": _spoken(p.text), "voice": voice, "instructions": _spoken(p.tone)[:MAX_TONE]}
        return {k: v for k, v in turn.items() if v}

    def film(self, card: Card, recent: Sequence[Message], commission: Commission) -> Media:
        """把 recent 的最後一則拍成玩家視角的影片：保留每一句對白，角色用自己的聲音說日文，敘述用肢體演出來。

        做好的每一步都留在 film_dir：失敗後再拍同一段回覆就從中斷的地方接著做，拍好但沒有送到的直接再給一次。
        有送出影片請求的那一次才算一支額度，所以額度用完之後仍然可以來拿已經付過錢的影片。
        """
        if not (self._service.video_model and self._service.image_model and self._service.sound_model):
            raise MediaError("這個 bot 沒有開啟影片功能（VIDEO_MODEL 沒有設定）")
        key = tuple(m.text for m in recent[-BEFORE - 1 :])
        with _making(MediaKind.VIDEO), self._filming[key]:
            attempt = _Attempt(Takes(self._film_dir, key), commission, card)
            film = attempt.finished()
            if not film:
                try:
                    if not attempt.done.started():
                        # 從頭開始拍一定會花錢：先確認有額度，不要讓玩家白等
                        attempt.claim()
                    film = self._produce(attempt, recent)
                finally:
                    if attempt.claimed and not attempt.paid:
                        commission.release()
            attempt.keep_stage()
            return Media(MediaKind.VIDEO, film, "scene.mp4", resend=True, delivered=partial(attempt.deliver, film))

    def _produce(self, attempt: _Attempt, recent: Sequence[Message]) -> bytes:
        # 外觀、配音與分鏡是免費的：都能用了才開始花錢
        self._design(attempt.card, attempt)
        if not attempt.card.user_look:
            attempt.keep({PLAYER: {"look": self._writer.player_look(attempt.card)}})
        groups = _group(self._rehearse(attempt, recent)) or [[]]
        seconds = sum(map(_duration, groups))
        if seconds > FILM_SECONDS:
            raise MediaError(f"這段的對白太多，拍起來約 {seconds} 秒，超過上限 {FILM_SECONDS} 秒")
        board = self._storyboard(attempt, recent, groups)
        log.info("filming %d shots, %d seconds", len(board.shots), seconds)
        files = self._portraits(attempt.card, board.opening.people, attempt)
        for name, path in files.items():
            attempt.used[name]["portrait"] = path.name
        portraits = {name: _reference(path) for name, path in files.items()}
        clips, stage = self._shoot(attempt, board.shots, groups, portraits, self._set_up(attempt, board, files))
        try:
            film = join([self._voice_over(clip, group) for clip, group in zip(clips, groups, strict=True)])
        except Exception:
            log.exception("join failed")
            raise MediaError("影片拍好了但沒有接起來，再打一次 /video 會直接用拍好的片段") from None
        portraits_used = {name: path.name for name, path in files.items()}
        return attempt.finish(film, replace(board.end, picture=stage.name if stage else "", portraits=portraits_used))

    def _rehearse(self, attempt: _Attempt, recent: Sequence[Message]) -> list[_Take]:
        """翻譯並錄好每一句對白；沒有人說話時是空的。"""
        said = [
            Line(line.speaker, piece)
            for line in reading_lines(attempt.card, recent[-1].text)
            if line.speaker
            for piece in split_text(line.text, LINE_CHARS)
        ]
        if not said:
            return []
        performed = attempt.done.value(
            ["script", [asdict(line) for line in said]],
            lambda: self._direct(attempt.card, recent, said),
            lambda saved: [Performance(**p) for p in saved],
        )
        voices = self._cast(attempt.card, [(line.speaker, p.voice) for line, p in zip(said, performed, strict=True)], attempt)
        takes = []
        for line, p in zip(said, performed, strict=True):
            attempt.used[line.speaker]["voice"] = voices[line.speaker]
            turn = self._turn(p, voices[line.speaker])
            audio = attempt.done.get(["speech", self._service.sound_model, turn], lambda turn=turn: self._record(attempt, turn))
            takes.append(_Take(line, p, audio, speech_seconds(audio)))
        return takes

    def _record(self, attempt: _Attempt, turn: dict[str, str]) -> bytes:
        """錄一句；服務忙不過來，或錄到的不能用時再錄。"""
        for left in reversed(range(SPEAK_ATTEMPTS)):
            attempt.check()
            try:
                audio = self._service.speak([turn])
            except ServiceError as e:
                if not (e.retry and left):
                    raise
                _sleep(SPEAK_WAIT)
                continue
            try:
                if speech_seconds(audio):
                    return audio
                log.warning("silent speech: voice %s", turn["voice"])
            except Exception:
                log.warning("unreadable speech: voice %s", turn["voice"], exc_info=True)
        raise MediaError("影片沒有做出來：配音沒有聲音，請稍後再試")

    def _storyboard(self, attempt: _Attempt, recent: Sequence[Message], groups: list[list[_Take]]) -> Storyboard:
        speeches = [
            Speech(g[0].line.speaker, tuple(t.line.text for t in g), tuple(t.performance for t in g)) if g else None
            for g in groups
        ]
        card, looks = attempt.card, attempt.card.looks()

        def load(saved: dict) -> Storyboard:
            board = Storyboard.load(saved)
            # 分鏡裡寫了每個人的外觀；沒有入鏡的人改了不用重拍
            if any(looks.get(s.name) != s.look for s in board.start.spots if s.name):
                raise ValueError("角色的外觀改了")
            return board

        board = attempt.done.value(
            # 分鏡裡寫了玩家的樣子：改了就重寫
            ["board", [s and asdict(s) for s in speeches], card.user_look],
            lambda: self._writer.storyboard(card, recent, speeches, attempt.commission.stage()),
            load,
        )
        for spot in board.start.spots:
            if spot.name:
                attempt.used[spot.name]["look"] = spot.look
        attempt.used[PLAYER]["look"] = card.user_look
        return board

    def _set_up(self, attempt: _Attempt, board: Storyboard, portraits: dict[str, Path]) -> Path:
        """定場圖：全部的人都在自己的位置上，每段的開頭圖都照它改。場景和上次完全相同時用上次那張。"""
        last, prompt = board.last, board.opening.prompt
        references = [_reference(portraits[name]) for name in board.opening.people]
        if last and (earlier := self._stage_dir / last.picture).is_file():
            same_people = last.portraits == {name: path.name for name, path in portraits.items()}
            if same_people and (last.place, last.spots) == (board.start.place, board.start.spots):
                return earlier
            references.append(_reference(earlier))
            prompt += SAME_ROOM.format(number=len(references))
        request = json.dumps([self._service.image_model, prompt, references])
        path = self._stage_dir / f"{hashlib.sha256(request.encode()).hexdigest()[:32]}.jpg"
        self._paint(path, attempt, prompt, references, "16:9")
        return path

    def _after(self, attempt: _Attempt, clip: bytes) -> Path | None:
        """有人走動之後的場景：那段影片的最後一格；取不出來時是 None。"""
        digest = hashlib.sha256(clip).hexdigest()[:32]
        path = self._stage_dir / f"{digest}.jpg"

        def read() -> bytes:
            try:
                portrait_jpg(last_frame(clip), path)
                return path.read_bytes()
            except Exception:
                log.exception("last frame failed")
                return b""

        # 取不出來也記下來：補拍時如果又取得出來，後面拍好的幾段會因為參考圖不同而重新付費
        frame = attempt.done.get(["last frame", digest], read)
        if frame and not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(frame)
        return path if frame else None

    def _frame(self, attempt: _Attempt, scene: Scene, portraits: dict[str, str], stage: str) -> str:
        """一段鏡頭的開頭圖（data URL），照定場圖 stage 改。"""
        references = [*(portraits[name] for name in scene.people), stage]

        def draw() -> bytes:
            attempt.check()
            return self._service.draw(scene.prompt, references, "16:9").url.encode()

        return attempt.done.get(["frame", self._service.image_model, scene.prompt, references], draw).decode()

    def _shoot(
        self, attempt: _Attempt, shots: Sequence[Shot], groups: list[list[_Take]], portraits: dict[str, str], stage: Path
    ) -> tuple[list[bytes], Path | None]:
        """把每一段拍好，回傳（每一段，結束時的場景圖；沒有相符的圖時是 None）。有一段失敗時其他段照樣拍完留著，下次只補失敗的。

        幾段可以同時拍；有人走動時，後面的要等那段拍好，從它的最後一格接下去，取不出來時沿用走動之前的圖。
        """

        def one(i: int, stage: str) -> bytes:
            frame = self._frame(attempt, shots[i].frame, portraits, stage)
            return self._clip(attempt, shots[i].motion, frame, _duration(groups[i]))

        clips: list[bytes] = []
        failed: list[BaseException] = []
        latest: Path | None = stage
        ends = [i + 1 for i, shot in enumerate(shots) if shot.moves and i + 1 < len(shots)]
        for first, end in pairwise([0, *ends, len(shots)]):
            with ThreadPoolExecutor(SHOTS_AT_ONCE) as pool:
                jobs = [pool.submit(one, i, _reference(stage)) for i in range(first, end)]
            failed += [e for job in jobs if (e := job.exception())]
            clips += [job.result() for job in jobs if not job.exception()]
            if jobs[-1].exception():
                break
            if shots[end - 1].moves:
                latest = self._after(attempt, jobs[-1].result())
                stage = latest or stage
        if not failed:
            return clips, latest
        # 收回指令或額度用完時不用再說哪裡失敗
        stopped = next((e for e in failed if isinstance(e, (Cancelled, MediaError))), None)
        if stopped or len(shots) == 1:
            raise stopped or failed[0]
        for e in failed:
            if not isinstance(e, ServiceError):
                log.error("shot failed", exc_info=e)
        reason = next((e for e in failed if isinstance(e, ServiceError)), "請稍後再試")
        raise MediaError(f"影片只拍好 {len(clips)}/{len(shots)} 段（{reason}）。再打一次 /video 只會補拍剩下的")

    def _clip(self, attempt: _Attempt, motion: str, frame: str, seconds: int) -> bytes:
        request = [self._service.video_model, motion, frame, seconds]
        order = ["order", *request]

        def shoot() -> bytes:
            # 等太久或下載失敗時訂單還留著，下次接著等，不再付一次錢
            placed = attempt.done.get(order, lambda: self._order(attempt, motion, frame, seconds))
            try:
                return self._service.collect_video(placed)
            except OrderLost:
                attempt.done.forget(order)
                raise

        return attempt.done.get(["clip", *request], shoot)

    def _order(self, attempt: _Attempt, motion: str, frame: str, seconds: int) -> bytes:
        """唯一花錢拍影片的地方。"""
        attempt.check()
        try:
            placed = self._service.order_video(motion, frame, seconds)
        except ServiceError as e:
            if e.billed:
                attempt.paid = True
            raise
        attempt.paid = True
        return placed

    @staticmethod
    def _voice_over(clip: bytes, takes: list[_Take]) -> bytes:
        if not takes:
            return clip
        try:
            return dub(clip, [t.audio for t in takes], [t.line.text for t in takes])
        except Exception:
            # 影片的錢已經花了：留著影片模型自己配的聲音
            log.exception("dub failed")
            return clip

    def _cast(self, card: Card, picks: list[tuple[str, int]], commission: Commission) -> dict[str, str]:
        """替還沒有聲音的角色定下聲音，回傳每個角色的聲音；picks 是每句的（角色、模型選的編號），以第一句為準。"""
        taken = set(card.voices().values())
        casting: dict[str, str] = {}
        for name, number in picks:
            if name not in card.voices() and name not in casting:
                casting[name] = self._available(number, taken).id
                taken.add(casting[name])
        return (commission.keep({name: {"voice": voice} for name, voice in casting.items()}) if casting else card).voices()

    @staticmethod
    def _available(number: object, taken: set[str]) -> Voice:
        """模型選的聲音已經有人用時，換同性別還沒用過的；都用完了才重複。"""
        wanted = VOICES[number - 1] if isinstance(number, int) and 1 <= number <= len(VOICES) else None
        if wanted and wanted.id not in taken:
            return wanted
        free = (v for v in VOICES if v.id not in taken and (not wanted or v.gender == wanted.gender))
        return next(free, wanted or VOICES[0])
