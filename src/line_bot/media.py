"""把一段劇情回覆做成圖片、語音或影片：決定角色的聲音與樣子，排好每個步驟，並守住花費。"""

import hashlib
import json
import logging
import math
import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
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
from .appearance import Appearances, Keeper
from .avatars import portrait_jpg
from .card import Card, Traits
from .dub import GAP, dub, join, last_frame, speech_seconds, split_text
from .llm import Message, Provider
from .openrouter import LONGEST_CLIP, OpenRouter, OrderLost, Picture, ServiceError
from .screenplay import (
    BEFORE,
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
from .voices import NARRATOR_VOICE, VOICES, cast_voices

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


class Commission(Keeper, Protocol):
    """一次指令的委託人，替 Studio 連到故事、玩家與每日額度。"""

    def keep(self, traits: Traits) -> Card:
        """存下剛替角色決定的聲音、外觀或立繪，或替玩家決定的樣子，回傳補好的設定。做到一半失敗時，已經存下的下次不會重做。"""

    def check(self) -> None:
        """玩家已經收回指令或那段回覆時丟 Cancelled；每次要花錢之前都會問。"""

    def stage(self, *, filmed: bool = False) -> Stage | None:
        """這段回覆之前，故事上次拍片的場景；filmed 時，這段回覆自己拍成的影片也算。"""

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


def _references(scene: Scene, portraits: Mapping[str, str], stage: str = "") -> list[str]:
    """scene 要附的參考圖，順序就是它的提示詞裡的編號。portraits 是每個人的立繪，stage 是場景圖（都是 data URL）。"""
    return [*(portraits[name] for name in scene.people), *([stage] if scene.stage else [])]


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
    """一次 film：做到哪裡（done）、角色目前的設定（card），以及這支影片用了誰的什麼、有沒有花錢。

    成品只在它用到的聲音、外觀、立繪都還和設定一樣時才算數；沒有花錢的那一次要把佔用的額度還回去。
    """

    done: Takes
    commission: Commission
    card: Card
    _claimed: bool = field(default=False, init=False)
    _paid: bool = field(default=False, init=False)
    # 影片實際用到的：角色名 → 欄位 → 值；PLAYER 是玩家的樣子
    _used: Traits = field(default_factory=lambda: defaultdict(dict), init=False)
    _claiming: threading.Lock = field(default_factory=threading.Lock, init=False)

    def keep(self, traits: Traits) -> Card:
        self.card = self.commission.keep(traits)
        return self.card

    def check(self) -> None:
        """每次要花錢之前都會問：玩家沒有收回，而且今天還有額度。"""
        self.commission.check()
        self.claim()

    def claim(self) -> None:
        with self._claiming:
            if not self._claimed:
                self.commission.claim()
                self._claimed = True

    def order(self, place: Callable[[], bytes]) -> bytes:
        """送出一張影片訂單，唯一花錢拍影片的地方；有可能被收費就算花了。"""
        self.check()
        try:
            placed = place()
        except ServiceError as e:
            if e.billed:
                self._paid = True
            raise
        self._paid = True
        return placed

    def refund(self) -> None:
        """這次沒有花錢拍影片：把佔用的額度還回去。"""
        if self._claimed and not self._paid:
            self.commission.release()

    def _use(self, traits: Traits) -> None:
        for name, fields in traits.items():
            self._used[name].update(fields)

    # 影片要用的聲音、立繪、分鏡都從這三個方法拿，拿到的同時就記下用了什麼

    def voice(self, name: str) -> str:
        voice = self.card.voices()[name]
        self._use({name: {"voice": voice}})
        return voice

    def portraits(self, looks: Appearances, people: Sequence[str]) -> dict[str, Path]:
        files = looks.portraits(self.card, people, self)
        self._use({name: {"portrait": path.name} for name, path in files.items()})
        return files

    def storyboard(self, speeches: Sequence[Speech | None], write: Callable[[], Storyboard]) -> Storyboard:
        """做過就拿做好的分鏡。它照抄了入鏡的人與玩家的外觀，那些改了才重寫；沒有入鏡的人改了不用。"""

        def load(saved: dict) -> Storyboard:
            board = Storyboard.load(saved)
            if not self.card.same(board.looks()):
                raise ValueError("分鏡裡的人換了樣子")
            return board

        board = self.done.value(["board", [s and asdict(s) for s in speeches]], write, load)
        self._use(board.looks())
        return board

    def finish(self, film: bytes, stage: Stage) -> bytes:
        self.done.put("stage", json.dumps(stage.dump()).encode())
        self.done.put(["film", self._used], film)
        self.done.put("used", json.dumps(self._used).encode())
        return film

    def finished(self) -> bytes | None:
        """已經拍好的成品；片中的角色後來換了聲音或樣子就不算。"""
        if not (saved := self.done.find("used")):
            return None
        used = json.loads(saved)
        if not self.card.same(used):
            return None
        self._used = used
        return self.done.find(["film", used])

    def keep_stage(self) -> None:
        """記住成品的場景。內容相同的對話共用一支影片，所以拿現成的影片時也要記。"""
        if stage := Stage.restore(json.loads(self.done.find("stage") or b"null")):
            self.commission.keep_stage(stage)

    def deliver(self, film: bytes) -> None:
        self.done.close(["film", self._used], film)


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
        self._stage_dir, self._film_dir = stage_dir, film_dir
        # 同一段回覆同時只拍一支
        self._filming: defaultdict[tuple[str, ...], threading.Lock] = defaultdict(threading.Lock)
        # 同一張立繪或定場圖同時只畫一次
        self._drawing: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)
        self._looks = Appearances(self._writer, portrait_dir, self._paint)

    def picture(self, card: Card, recent: Sequence[Message], commission: Commission) -> Media:
        if not self._service.image_model:
            raise MediaError("這個 bot 沒有開啟圖片功能（IMAGE_MODEL 沒有設定）")
        with _making(MediaKind.IMAGE):
            card = self._looks.settle(card, commission)
            scene = self._writer.scene(card, recent, commission.stage(filmed=True))
            portraits = self._looks.portraits(card, scene.people, commission)
            commission.check()
            faces = {name: _reference(path) for name, path in portraits.items()}
            picture = self._service.draw(scene.prompt, _references(scene, faces))
            return Media(MediaKind.IMAGE, picture.data, f"scene.{picture.extension}")

    def player_look(self, card: Card, wish: str) -> str:
        """照玩家想要的樣子，寫下影片裡固定的那一句英文。"""
        if not self._service.video_model:
            raise MediaError("這個 bot 沒有開啟影片功能（VIDEO_MODEL 沒有設定）")
        try:
            return self._writer.player_look(card, wish)
        except NotWritten as e:
            raise MediaError(str(e)) from None

    def _paint(self, path: Path, keeper: Keeper, prompt: str, references: Sequence[str], aspect_ratio: str) -> None:
        """畫一張之後會一直拿來參考的圖，存成 path；已經有了就不畫。"""
        with self._drawing[path]:
            if not path.is_file():
                keeper.check()
                portrait_jpg(self._service.draw(prompt, references, aspect_ratio).data, path)

    def reading(self, card: Card, recent: Sequence[Message], commission: Commission) -> Media:
        """朗讀 recent 的最後一則：旁白與角色都唸日文，角色用各自的聲音。"""
        if not self._service.sound_model:
            raise MediaError("這個 bot 沒有開啟語音功能（SOUND_MODEL 沒有設定）")
        lines = reading_lines(card, recent[-1].text)
        if not lines:
            raise MediaError("這段回覆沒有可以唸的內容")
        with _making(MediaKind.SOUND):
            script = list(zip(lines, self._direct(card, recent, lines), strict=True))
            picks = [(line.speaker, p.voice) for line, p in script if line.speaker]
            voices = cast_voices(card, picks, self._narrator_voice, commission.keep)
            turns = [self._turn(p, voices[line.speaker] if line.speaker else self._narrator_voice) for line, p in script]
            commission.check()
            return Media(MediaKind.SOUND, self._service.speak(turns), "scene.mp3")

    def _direct(self, card: Card, recent: Sequence[Message], said: Sequence[Line]) -> list[Performance]:
        return self._writer.performances(card, recent, [(line.speaker or st.NARRATOR, line.text) for line in said], [str(v) for v in VOICES])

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
            # card 是下指令時的設定。同一段回覆的上一個指令可能剛拍完，也補過設定（例如玩家的樣子）：
            # 輪到這裡才拿最新的，不然會把它付過錢的分鏡當成對不上而重拍
            attempt = _Attempt(Takes(self._film_dir, key), commission, commission.keep({}))
            film = attempt.finished()
            if not film:
                try:
                    if not attempt.done.started():
                        # 從頭開始拍一定會花錢：先確認有額度，不要讓玩家白等
                        attempt.claim()
                    film = self._produce(attempt, recent)
                finally:
                    attempt.refund()
            attempt.keep_stage()
            return Media(MediaKind.VIDEO, film, "scene.mp4", resend=True, delivered=partial(attempt.deliver, film))

    def _produce(self, attempt: _Attempt, recent: Sequence[Message]) -> bytes:
        # 外觀、配音與分鏡是免費的：都能用了才開始花錢
        self._looks.settle(attempt.card, attempt)  # 補好的設定留在 attempt.card
        groups = _group(self._rehearse(attempt, recent)) or [[]]
        seconds = sum(map(_duration, groups))
        if seconds > FILM_SECONDS:
            raise MediaError(f"這段的對白太多，拍起來約 {seconds} 秒，超過上限 {FILM_SECONDS} 秒")
        board = self._storyboard(attempt, recent, groups)
        log.info("filming %d shots, %d seconds", len(board.shots), seconds)
        files = attempt.portraits(self._looks, board.opening.people)
        portraits = {name: _reference(path) for name, path in files.items()}
        # 每段都是中近景時用不到定場圖，不花這個錢
        stage = self._set_up(attempt, board, files) if any(shot.frame.stage for shot in board.shots) else None
        clips, stage = self._shoot(attempt, board.shots, groups, portraits, stage)
        try:
            film = join([self._voice_over(clip, group) for clip, group in zip(clips, groups, strict=True)])
        except Exception:
            log.exception("join failed")
            raise MediaError("影片拍好了但沒有接起來，再打一次 /video 會直接用拍好的片段") from None
        if not stage and board.last:
            # 這次沒有畫場景：記著上次的圖，下一支才認得這個房間。不記立繪，圖裡的人才會重畫
            return attempt.finish(film, replace(board.end, picture=board.last.picture))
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
        picks = [(line.speaker, p.voice) for line, p in zip(said, performed, strict=True)]
        cast_voices(attempt.card, picks, self._narrator_voice, attempt.keep)
        takes = []
        for line, p in zip(said, performed, strict=True):
            turn = self._turn(p, attempt.voice(line.speaker))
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

        def write() -> Storyboard:
            # 玩家的樣子在要寫分鏡時才決定：拍到一半的影片照存下的分鏡拍完，不用先寫
            card = self._looks.settle(attempt.card, attempt, player=True)
            return self._writer.storyboard(card, recent, speeches, attempt.commission.stage())

        return attempt.storyboard(speeches, write)

    def _set_up(self, attempt: _Attempt, board: Storyboard, portraits: dict[str, Path]) -> Path:
        """定場圖：全部的人都在自己的位置上，每段的開頭圖都照它改。場景和上次完全相同時用上次那張。"""
        last = board.last
        earlier = self._stage_dir / last.picture if last else None
        if not (earlier and earlier.is_file()):
            earlier = None
        elif last.portraits == {name: path.name for name, path in portraits.items()} and (last.place, last.spots, last.style) == (
            board.start.place,
            board.start.spots,
            board.start.style,
        ):
            return earlier
        scene = board.establishing(bool(earlier))
        faces = {name: _reference(path) for name, path in portraits.items()}
        references = _references(scene, faces, _reference(earlier) if earlier else "")
        request = json.dumps([self._service.image_model, scene.prompt, references])
        path = self._stage_dir / f"{hashlib.sha256(request.encode()).hexdigest()[:32]}.jpg"
        self._paint(path, attempt, scene.prompt, references, "16:9")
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
        references = _references(scene, portraits, stage)

        def draw() -> bytes:
            attempt.check()
            return self._service.draw(scene.prompt, references, "16:9").url.encode()

        return attempt.done.get(["frame", self._service.image_model, scene.prompt, references], draw).decode()

    def _shoot(
        self, attempt: _Attempt, shots: Sequence[Shot], groups: list[list[_Take]], portraits: dict[str, str], stage: Path | None
    ) -> tuple[list[bytes], Path | None]:
        """把每一段拍好，回傳（每一段，結束時的場景圖；沒有相符的圖時是 None）。有一段失敗時其他段照樣拍完留著，下次只補失敗的。

        stage 是定場圖，沒有一段用得到時是 None。幾段可以同時拍；有人走動時，後面的要等那段拍好，從它的最後一格接下去，取不出來時沿用走動之前的圖。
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
                jobs = [pool.submit(one, i, _reference(stage) if stage else "") for i in range(first, end)]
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
            placed = attempt.done.get(order, lambda: attempt.order(lambda: self._service.order_video(motion, frame, seconds)))
            try:
                return self._service.collect_video(placed)
            except OrderLost:
                attempt.done.forget(order)
                raise

        return attempt.done.get(["clip", *request], shoot)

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
