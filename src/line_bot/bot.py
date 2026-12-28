"""指令與對話流程：一則玩家訊息進來，回傳 Reply；串流時邊生成邊拆段送出。"""

import logging
import threading
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from .avatars import (
    MAX_PIXELS,
    PORTRAIT_MIN,
    ImageTooLarge,
    ImageTooSmall,
    identicon,
    keep_avatar,
    keep_portrait,
)
from .blocks import no_tags
from .card import PLAYER, Card, NameTaken, Traits, Underage, create_card, create_npc
from .chronicle import Chronicler
from .content import Library
from .llm import Message, Provider, Refused
from .media import Commission, Media, MediaError, Studio
from .memory import LongTermMemory
from .openrouter import ServiceError
from .reply import ReplyWriter
from .screenplay import FILM_BEFORE, NotWritten, Screenwriter, Stage
from .script import CONTINUE, NARRATOR, Beat
from .store import Story, StoryStore
from .turn import Cancelled, Turn, Turns
from .voices import find_voice, voice_menu
from .window import ContextWindow
from .zh import to_traditional

log = logging.getLogger(__name__)

# 影片的每日額度在台灣時間午夜重新計算
TAIWAN = timezone(timedelta(hours=8))

NO_STORY = "還沒有進行中的故事。用 /play 挑選劇本，或用「/new 構想」讓 AI 創作，例如：\n/new 我是迷路的旅人，森林裡住著傲嬌魔女和她的使魔黑貓"

NO_RETRY = "沒有可以重新生成的回覆：要先有一輪對話（開場白不能重新生成）"
NO_UNDO = "沒有可以收回的對話：開場白、以及已經整理進前情提要的對話不能收回"
NO_REPLY = "還沒有可以做成圖片、語音或影片的回覆"
# /restart 會刪資料，要明確輸入其中一個字才執行
RESTART_WORDS = ("確定", "confirm", "yes")
ADULT_WORDS = {"開": True, "開啟": True, "on": True, "關": False, "關閉": False, "off": False}
ADULT_ON = (
    "已開啟成人向：之後的親密場面會直接寫出來。\n"
    "只影響故事的文字：/image、/video 照樣畫成適合所有年齡的畫面。\n"
    "這類段落請不要用 /sound 或 /video：兩者都會把台詞送去配音，語音服務的條款不允許。\n"
    "「/adult 關」改回含蓄的寫法"
)
ADULT_OFF = "已關閉成人向：之後的親密場面會含蓄帶過"

MAX_PLAYER_NAME = 20

# 玩家的語音訊息最長幾秒、檔案最大多少：音檔整個放進記憶體再送出去轉文字
MAX_VOICE_SECONDS = 120
MAX_VOICE_BYTES = 5_000_000
# /avatar、/portrait 附圖的檔案大小上限
MAX_PICTURE_BYTES = 8 * 1024 * 1024
PORTRAIT_NOTE = "\n圖會傳給模型的廠商，請不要用真人照片"
# 語音訊息的 content type → 轉文字服務的格式名稱。Telegram 與 Discord 的語音訊息都是 ogg
AUDIO_FORMATS = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/webm": "webm"}


@dataclass(frozen=True)
class Player:
    """發話的玩家；name 是平台上的顯示名稱，可被 /name 設定的故事名字覆寫。"""

    id: str
    name: str


def sys(text: str) -> Beat:
    return Beat(None, text)


class Kind(Enum):
    """一次回覆是什麼，平台據此決定要不要收回訊息。"""

    STORY = "story"  # 一段新的劇情回覆，之後可以被 /retry 取代
    RETRY = "retry"  # /retry 的新回覆，取代上一段劇情回覆
    NOTICE = "notice"  # 指令回覆或開場白，不會被 /retry 取代
    FAILED = "failed"  # 這輪沒有完成（中斷、拒絕、錯誤），故事沒有改變；串流中已送出的段落不算數
    CANCELLED = "cancelled"  # 這輪在完成前被玩家收回，故事沒有改變；玩家那句和已送出的段落都收回
    MEDIA = "media"  # 最後一段回覆的圖片、語音或影片；屬於 turn 那一輪，那一輪被收回或取代時一起收回
    UNDONE = "undone"  # 收回了 turn 那一輪：玩家那句和它的回覆都收回


@dataclass(frozen=True)
class Reply:
    beats: list[Beat]
    kind: Kind = Kind.NOTICE
    # story、retry、media、undone 是哪一輪；failed 時有值表示之後可以用 /undo 收回玩家那句
    turn: Turn | None = None
    media: Media | None = None
    # 還要做很久才有結果：其他欄位都不算數，以 rest() 回傳的為準。這時已經不佔順序，後面的話可以先做
    rest: "Callable[[], Reply] | None" = None


def notice(text: str) -> Reply:
    return Reply([sys(text)])


def audio_format(content_type: str | None) -> str:
    return AUDIO_FORMATS.get((content_type or "").split(";")[0].strip(), "ogg")


@dataclass(frozen=True)
class Voice:
    """玩家的語音訊息。seconds、size 是平台給的長度與檔案大小（不知道就是 None）；fetch 下載音檔，失敗就丟例外。"""

    seconds: float | None
    size: int | None
    content_type: str | None
    fetch: Callable[[], Awaitable[bytes]]


@dataclass(frozen=True)
class Picture:
    """/avatar 或 /portrait（command）附的圖，要給角色 name。沒有附圖時 fetch 是 None。"""

    command: str
    name: str
    size: int | None = None
    fetch: Callable[[], Awaitable[bytes]] | None = None


# 把同步的工作交給執行緒做，不佔 event loop
Offload = Callable[[Callable[[], Any]], Awaitable[Any]]


def platform_of(chat_id: str) -> str:
    # chat_id 的前綴就是平台：discord:123、telegram:456
    return chat_id.partition(":")[0]


@dataclass(frozen=True)
class Request:
    """一則指令：發生在哪個故事空間、指令後面的參數、誰說的、串流用的 emit、取消用的 turn。"""

    chat_id: str
    arg: str
    player: "Player | None" = None
    emit: Callable[[list[Beat]], None] | None = None
    turn: Turn | None = None


@dataclass(frozen=True)
class Command:
    """一個指令。menu 是平台指令選單的短說明，help 是 /help 裡的說明；None 表示不列出。"""

    name: str
    handler: Callable[["Bot", Request], Reply] | None
    menu: str | None = None
    help: str | None = None
    arg: str | None = None
    # 參數可以不填，例如 /play 不帶編號會列出劇本
    arg_optional: bool = False
    aliases: tuple[str, ...] = ()
    # 只在這些平台有效；None 表示全部。handler 為 None 的是要附圖的指令，參數是角色名，由 Bot._picture 處理
    platforms: frozenset[str] | None = None
    # 只是查看、不會改故事的不用等前面的話做完
    views: Callable[[Request], bool] = lambda r: False
    # 一收到就先做、不能等待的事；有結果就直接回覆，不再排隊執行 handler
    at_once: Callable[["Bot", Request], Reply | None] | None = None
    # 會開始一輪回覆（/continue、/retry）：和打字一樣，一收到就能被 /undo 中斷
    opens: bool = False


@dataclass
class Job:
    """收到的一則訊息要做的事。waits 時要等這個聊天前面的話都做完才能執行 run。

    用 with 包住：離開時這句話若沒有做（出錯、放棄），/undo 不會以為它還在等。
    """

    run: Callable[[], Reply]
    waits: bool = True
    # 排好位置後、輪到之前先做的事（下載、轉文字），同步的部分交給 Offload；回傳 Reply 時這一輪就以它結束，不執行 run
    prepare: Callable[[Offload], Awaitable[Reply | None]] | None = None
    # 語音轉成的文字（prepare 之後才有）：輪到時先顯示給玩家確認
    heard: str | None = None
    close: Callable[[], None] = lambda: None

    def __enter__(self) -> "Job":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def now(self) -> Reply:
        """不排隊直接做完；要先下載的（語音、附圖）只能交給 ChannelSession。"""
        assert not self.prepare, "Voice、Picture 要經過 ChannelSession.handle"
        with self:
            reply = self.run()
            return reply.rest() if reply.rest else reply


def last_turn(rows: list[tuple[int, Message]]) -> tuple[tuple[int, Message], tuple[int, Message]] | None:
    """最後一輪（玩家那句、回覆）；只有開場白時是 None。"""
    if len(rows) < 2 or rows[-1][1].role != "assistant" or rows[-2][1].role != "user":
        return None
    return rows[-2], rows[-1]


def under_18(where: list[str]) -> str:
    """where 是 Card.minors() 找到的地方。"""
    return f"{'、'.join(where)}的設定寫著未成年或中小學生"


def adult_status(card: Card) -> str:
    if not card.adult:
        return "成人向：關，親密場面會含蓄帶過。\n「/adult 開」開啟：只影響故事的文字，角色必須都是成年人"
    if not card.explicit():
        return f"成人向：開著，但沒有作用，因為{under_18(card.minors())}"
    return "成人向：開，親密場面會直接寫出來。\n「/adult 關」關閉"


def unknown_character(name: str, card: Card) -> str:
    return f"這個故事沒有「{name}」，目前角色：{'、'.join(card.names())}"


class _Command:
    """Studio 的委託人（media.Commission）：一次 /image、/sound 或 /video。"""

    def __init__(self, bot: "Bot", story: Story, turn: Turn, reply_id: int, reply: Message):
        self._bot, self._story, self._turn = bot, story, turn
        self._reply_id, self._reply = reply_id, reply
        self._card = story.card
        self._day = ""
        self._lapsed = False

    def keep(self, traits: Traits) -> Card:
        kept: list[Card] = []

        def fill(s: Story) -> tuple[Card, str]:
            # 製作期間設定可能被 /addnpc、/avatar、/voice 改過：補在最新的設定上
            kept.append(s.card.with_traits(traits))
            self._lapsed = self._lapsed or (s.card.explicit() and not kept[0].explicit())
            return kept[0], ""

        self._bot._change_card(self._story.chat_id, fill, story_id=self._story.id)
        # 故事已經刪掉時只用在這一次
        self._card = kept[0] if kept else self._card.with_traits(traits)
        return self._card

    def told(self) -> list[Beat]:
        """製作時補上的外觀讓成人向不再作用時，要告訴玩家的話。成品收回了也要說：外觀已經存下來了。

        要送出時才看現在的設定：製作期間又改回來的話就不用說。
        """
        s = self._bot.stories.get(self._story.id) if self._lapsed else None
        return [sys(f"（成人向不再作用：{under_18(s.card.minors())}）")] if s and s.card.adult and not s.card.explicit() else []

    def check(self) -> None:
        if self._turn.cancelled or self.stale():
            raise Cancelled()

    def stale(self) -> bool:
        """那段回覆已經被 /undo、/retry 或 /restart 收回或換掉了。"""
        return self._bot.stories.before(self._story.id, self._reply_id + 1, 1) != [self._reply]

    def stage(self, *, filmed: bool = False) -> Stage | None:
        before = self._reply_id + 1 if filmed else self._reply_id
        return Stage.restore(self._bot.stories.stage_before(self._story.id, before))

    def keep_stage(self, stage: Stage) -> None:
        self._bot.stories.set_stage(self._reply_id, self._reply.text, stage.dump())

    def claim(self) -> None:
        self._day, limit = datetime.now(TAIWAN).date().isoformat(), self._bot.video_daily_limit
        if not self._bot.stories.claim_video(self._day, limit):
            raise MediaError(f"今天的影片額度用完了（每天 {limit} 支），明天再試")

    def release(self) -> None:
        self._bot.stories.release_video(self._day)


class Ears(Protocol):
    def transcribe(self, audio: bytes, audio_format: str) -> str: ...


class Unheard(Exception):
    """語音沒有變成文字；訊息是給玩家看的原因。"""


class Bot:
    def __init__(
        self,
        llm: Provider,
        stories: StoryStore,
        memory: LongTermMemory,
        chronicler: Chronicler,
        window: ContextWindow,
        library: Library | None = None,
        public_url: str = "",
        avatar_dir: Path | None = None,
        portrait_dir: Path | None = None,
        studio: Studio | None = None,
        video_daily_limit: int = 10,
        ears: Ears | None = None,
        eyes: Screenwriter | None = None,
    ):
        self.llm = llm
        self.stories = stories
        self.memory = memory
        self.chronicler = chronicler
        self.library = library or Library({}, [])
        # 頭像網址前綴（https），Discord 要能從外部取得圖片
        self.public_url = public_url.rstrip("/")
        self.avatar_dir = avatar_dir
        # 立繪只給繪圖模型參考，不對外公開
        self.portrait_dir = portrait_dir
        self.replies = ReplyWriter(llm, memory, window)
        # 做圖片、語音與影片；None 表示沒有開啟
        self.studio = studio
        # 每天最多做幾段影片，所有聊天共用
        self.video_daily_limit = video_daily_limit
        # 把玩家的語音訊息轉成文字；None 表示沒有開啟
        self.ears = ears
        # 看著玩家傳來的立繪寫下角色的樣子；None 表示沒有開啟，只換圖
        self.eyes = eyes
        # 同一個故事同時只有一處在改。先後順序由呼叫端排好（TurnQueue），鎖不保證先到先得
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self.turns = Turns()

    def _hear(self, chat_id: str, audio: bytes, audio_format: str) -> str:
        """玩家的語音訊息 → 繁體中文的文字。聽不出內容時丟 Unheard。"""
        assert self.ears
        try:
            text = self.ears.transcribe(audio, audio_format)
        except ServiceError as e:
            raise Unheard(f"語音沒有轉成文字：{e}") from None
        if not text:
            raise Unheard("沒有聽到說話的內容，請再說一次或用打字")
        s = self.stories.active(chat_id)
        return no_tags(to_traditional(text, s.card.names() if s else ()))

    def respond(
        self,
        text: str,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        player: Player | None = None,
        turn: Turn | None = None,
    ) -> Reply:
        """回傳尚未送出的段落；有 emit 時串流生成，每段寫好就先透過 emit 送出。給了 turn 就能在途中取消。"""
        return self.receive(text, chat_id, emit, player, turn).now()

    def receive(
        self,
        said: str | Voice | Picture,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        player: Player | None = None,
        turn: Turn | None = None,
    ) -> Job:
        """同 respond，但分成兩步：訊息一到就依序呼叫這個（不會等待），輪到時再執行回傳的 Job。

        文字可能是指令；語音轉成文字後一律是故事裡說的話；Picture 是 /avatar、/portrait 附的圖。
        從這時起這句話就能被 /undo 中斷；/undo 也在這裡就中斷還沒有結果的那一輪。
        """
        turn = turn or Turn()
        # 玩家打的字會放進各種提示詞：名字、指令的參數、故事裡說的話。Picture 的 name 只用來找角色，不進提示詞
        if player:
            player = replace(player, name=no_tags(player.name))
        if isinstance(said, Voice):
            return self._voice(said, chat_id, emit, player, turn)
        if isinstance(said, Picture):
            return self._elsewhere(COMMANDS[said.command], chat_id) or self._picture(said, chat_id)
        said = no_tags(said)
        cmd, arg = command_in(said)
        if cmd is None:
            return self._opened(chat_id, turn, lambda: self.chat(said, chat_id, emit, self.player_name(chat_id, player), turn))
        if elsewhere := self._elsewhere(cmd, chat_id):
            return elsewhere
        handler = cmd.handler
        if handler is None:
            return self._picture(Picture(cmd.name, arg), chat_id)
        req = Request(chat_id, arg, player, emit, turn)
        if cmd.at_once and (reply := cmd.at_once(self, req)):
            return Job(lambda: reply, waits=False)
        if cmd.opens:
            return self._opened(chat_id, turn, lambda: handler(self, req))
        return Job(lambda: handler(self, req), waits=not cmd.views(req))

    @staticmethod
    def _elsewhere(cmd: Command, chat_id: str) -> Job | None:
        """指令在這個平台無效時，說明它在哪裡有效。"""
        if cmd.platforms is None or platform_of(chat_id) in cmd.platforms:
            return None
        where = "、".join(PLATFORM_NAMES.get(p, p) for p in sorted(cmd.platforms))
        return Job(lambda: notice(f"這個指令只在 {where} 有效"), waits=False)

    def _opened(self, chat_id: str, turn: Turn, run: Callable[[], Reply], **job: Any) -> Job:
        """登記 turn：從這時起能被 /undo 中斷，Job 結束時登記一併取消。"""
        self.turns.open(chat_id, turn)
        return Job(run, close=lambda: self.turns.close(chat_id, turn), **job)

    def _voice(
        self, voice: Voice, chat_id: str, emit: Callable[[list[Beat]], None] | None, player: Player | None, turn: Turn
    ) -> Job:
        """排好位置就下載並轉成文字，不用等前面的話做完；輪到時和打字一樣。像指令的話也只是故事裡說的話。"""
        if not self.ears:
            return Job(lambda: notice("（這個 bot 沒有開啟語音輸入（TRANSCRIBE_MODEL 沒有設定），請用打字）"), waits=False)
        if (voice.seconds or 0) > MAX_VOICE_SECONDS:
            return Job(lambda: notice(f"（語音太長了，最長 {MAX_VOICE_SECONDS} 秒）"), waits=False)
        too_big = notice(f"（語音檔太大了，最大 {MAX_VOICE_BYTES // 1_000_000}MB）")
        if (voice.size or 0) > MAX_VOICE_BYTES:
            return Job(lambda: too_big, waits=False)

        async def prepare(offload: Offload) -> Reply | None:
            try:
                audio = await voice.fetch()
            except Exception:
                # 平台的下載錯誤已經去掉含 token 的網址
                log.exception("voice download failed")
                return notice("（語音下載失敗，請再傳一次）")
            if len(audio) > MAX_VOICE_BYTES:
                return too_big
            if turn.cancelled:
                # 下載期間就被 /undo 或刪除訊息收回了
                return Reply([], Kind.CANCELLED)
            try:
                job.heard = await offload(lambda: self._hear(chat_id, audio, audio_format(voice.content_type)))
            except Unheard as e:
                return notice(f"（{e}）")
            return None

        def run() -> Reply:
            assert job.heard
            return self.chat(job.heard, chat_id, emit, self.player_name(chat_id, player), turn)

        job = self._opened(chat_id, turn, run, prepare=prepare)
        return job

    def _picture(self, picture: Picture, chat_id: str) -> Job:
        """排好位置就下載附圖，輪到時才換上，前面的話還在改故事時不會插隊。"""
        fetch, command = picture.fetch, picture.command
        if not picture.name or not fetch:
            other = "對一張圖片回覆這句話" if platform_of(chat_id) == "telegram" else f"用斜線指令 /{command}"
            usage = f"用法：傳一張圖片，並在同一則訊息裡打「/{command} 角色名」（或{other}）"
            return Job(lambda: notice(usage), waits=False)
        too_big = notice(f"圖片太大，請小於 {MAX_PICTURE_BYTES // 1024 // 1024}MB")
        if (picture.size or 0) > MAX_PICTURE_BYTES:
            return Job(lambda: too_big, waits=False)
        change = {"avatar": self.set_avatar, "portrait": self.set_portrait}[command]
        image = b""

        async def prepare(offload: Offload) -> Reply | None:
            nonlocal image
            try:
                image = await fetch()
            except Exception:
                log.exception("picture download failed")
                return notice("（圖片下載失敗，請再傳一次）")
            return too_big if len(image) > MAX_PICTURE_BYTES else None

        return Job(lambda: notice(change(chat_id, picture.name, image)), prepare=prepare)

    def new_story(self, chat_id: str, idea: str) -> list[Beat]:
        if not idea:
            return [sys("請在 /new 後面描述想要的故事與角色，例如：\n/new 我是新來的騎士，傲嬌公主和她腹黑的宰相")]
        with self._locks[chat_id]:
            try:
                card = Card.from_dict(create_card(self.llm, idea))
            except Refused:
                return [sys("抱歉，這個設定我沒辦法寫")]
            except Exception:
                log.exception("create card failed")
                return [sys("建立故事失敗，請稍後再試")]
            # 成人向只由玩家用 /adult 開，模型寫的不算
            card = replace(card, title=card.title or "未命名", adult=False)
            self.stories.start(chat_id, card)
        return [sys(card.intro("開始")), *card.opening_beats()]

    def _list_scenarios(self) -> str:
        if not self.library.scenarios:
            return "目前沒有劇本，可以用「/new 構想」讓 AI 創作"
        lines = [
            f"{i}. 《{sc.title}》{'、'.join(c.name for c in sc.cast)}" + (f"\n　 {sc.intro}" if sc.intro else "")
            for i, sc in enumerate(self.library.scenarios, 1)
        ]
        return "劇本列表：\n" + "\n".join(lines) + "\n\n用「/play 編號」開始"

    def play(self, chat_id: str, key: str) -> list[Beat]:
        """沒有 key 時列出劇本。"""
        if not key:
            return [sys(self._list_scenarios())]
        sc = self.library.find(key)
        if not sc:
            return [sys("找不到這個劇本，只打 /play 可以查看編號")]
        card = sc.to_card()
        with self._locks[chat_id]:
            self.stories.start(chat_id, card)
        return [sys(card.intro("開始")), *card.opening_beats()]

    def restart(self, chat_id: str, arg: str) -> list[Beat]:
        """目前的故事用同一份設定從頭開始；舊的那份（對話、提要、長期記憶）整個刪除。"""
        with self._locks[chat_id]:
            old = self.stories.active(chat_id)
            if not old:
                return [sys(NO_STORY)]
            if arg.lower() not in RESTART_WORDS:
                return [
                    sys(
                        f"這會讓《{old.title}》從頭開始：目前的 {self.stories.count_messages(old.id)} 則對話、"
                        "前情提要和記憶都會刪除，無法復原。\n"
                        "確定的話請輸入：/restart 確定\n"
                        "（想保留這份進度，改用 /play 或 /new 另開一個故事，之後可用 /switch 切回來）"
                    )
                ]
            # 用故事目前的設定（含 /addnpc 加入的角色）
            card = self.stories.restart(old).card
        self.chronicler.forget(chat_id, old.id)
        return [sys(card.intro("重新開始，先前的進度已刪除")), *card.opening_beats()]

    def icons(self, chat_id: str) -> dict[str, str]:
        """角色名 → 頭像網址；沒有頭像的角色（含旁白）用依名字產生的圖案頭像。"""
        s = self.stories.active(chat_id)
        if not s or not self.public_url.startswith("https://"):
            return {}
        files = s.card.avatars()
        files.setdefault(NARRATOR, "")
        if self.avatar_dir:
            files = {name: f or identicon(name, self.avatar_dir) for name, f in files.items()}
        return {name: f"{self.public_url}/avatars/{f}" for name, f in files.items() if f}

    def set_avatar(self, chat_id: str, name: str, image: bytes) -> str:
        """替目前故事的角色換頭像（只影響這個故事）。"""
        return self._set_image(chat_id, name, image, "頭像", self.avatar_dir, lambda card, f: (card.with_fields(name, avatar=f), ""), keep_avatar)

    def set_portrait(self, chat_id: str, name: str, image: bytes) -> str:
        """替目前故事的角色換立繪（只影響這個故事），故事裡的外貌也照圖改。"""
        folder = self.portrait_dir

        def put(card: Card, filename: str) -> tuple[Card, str]:
            if not self.eyes:
                back = "，故事裡的外貌回到角色原本的設定" if card.redrawn(name) else ""
                return card.with_portrait(name, filename), back + PORTRAIT_NOTE
            assert folder
            try:
                seen = self.eyes.seen((folder / filename).read_bytes(), card.appearance(name))
            except NotWritten as e:
                return card.with_portrait(name, filename), f"，但故事裡的外貌照角色原本的設定：{e}{PORTRAIT_NOTE}"
            changed = card.with_portrait(name, filename, seen.look, seen.appearance)
            return changed, f"，故事裡的外貌也改成：\n{seen.appearance}{PORTRAIT_NOTE}"

        return self._set_image(chat_id, name, image, "立繪", folder, put, keep_portrait)

    def _set_image(
        self,
        chat_id: str,
        name: str,
        image: bytes,
        label: str,
        folder: Path | None,
        put: Callable[[Card, str], tuple[Card, str]],
        store: Callable[[bytes, Path], str],
    ) -> str:
        """store 存好圖、回傳檔名；put 把它放進設定，回傳新的設定與接在成功訊息後面的話。"""
        if not folder:
            return f"伺服器沒有設定{label}目錄"

        def change(s: Story) -> tuple[Card, str] | str:
            try:
                filename = store(image, folder)
            except ImageTooLarge:
                return f"圖片尺寸太大，請縮到 {MAX_PIXELS // 1_000_000} 百萬像素以內（例如 4000×4000）"
            except ImageTooSmall:
                return f"圖片太小或太細長，短邊至少要 {PORTRAIT_MIN} 像素"
            except Exception:
                return "無法讀取這張圖片，請改用 PNG、JPG 或 WebP"
            card, note = put(s.card, filename)
            return card, f"已更新「{name}」的{label}{note}"

        return self._change_card(chat_id, change, name)

    def set_voice(self, chat_id: str, arg: str) -> str:
        """「角色 編號」或「角色 Fish 聲音 ID」；沒有參數時列出目前的聲音。"""
        *names, key = arg.rsplit(None, 1) or [""]
        name = "".join(names)
        if not name:
            s = self.stories.active(chat_id)
            return f"《{s.title}》的聲音\n{voice_menu(s.card)}" if s else NO_STORY

        def change(s: Story) -> tuple[Card, str] | str:
            voice = find_voice(key)
            if not voice:
                return f"沒有「{key}」這個聲音\n{voice_menu(s.card)}"
            return s.card.with_fields(name, voice=voice), f"已更新「{name}」的聲音，下一次 /sound、/video 開始使用"

        return self._change_card(chat_id, change, name)

    def set_player_look(self, chat_id: str, wish: str) -> str:
        """玩家在影片裡的樣子（手、袖子、配件）；沒有參數時顯示目前的。"""
        if not wish:
            s = self.stories.active(chat_id)
            if not s:
                return NO_STORY
            now = s.card.look(PLAYER) or "還沒決定，第一次 /video 時會依你的身分寫好"
            return f"影片裡你的手與袖子：{now}\n想換就在 /mylook 後面描述，例如：\n/mylook 深藍色風衣的袖子，黑色皮手套"
        studio = self.studio
        if not studio:
            return "這個 bot 沒有開啟影片功能（VIDEO_MODEL 沒有設定）"

        def change(s: Story) -> tuple[Card, str] | str:
            try:
                look = studio.player_look(s.card, wish)
            except MediaError as e:
                return str(e)
            return s.card.with_fields(PLAYER, look=look), f"已更新影片裡你的手與袖子，下一次 /video 開始使用：\n{look}"

        return self._change_card(chat_id, change)

    def add_npc(self, chat_id: str, idea: str) -> str:
        if not idea:
            return "請在 /addnpc 後面描述新角色，例如：\n/addnpc 神秘的流浪吟遊詩人，似乎認識公主"

        def change(s: Story) -> tuple[Card, str] | str:
            try:
                npc = create_npc(self.llm, s.card, s.summary, idea)
                card = s.card.with_npc(npc)
            except Refused:
                return "抱歉，這個角色我沒辦法寫"
            except NameTaken as e:
                return f"已經有叫「{e.name}」的角色了，換個構想試試"
            except Exception:
                log.exception("create npc failed")
                return "建立角色失敗，請稍後再試"
            return card, f"新角色加入：{npc['name']}\n{npc.get('appearance', '')}\n\n他會在合適的時機登場。"

        return self._change_card(chat_id, change)

    def set_adult(self, chat_id: str, arg: str) -> str:
        """成人向只改故事的文字；沒有參數（或不是開、關）時顯示目前的。設定裡有未成年的故事開不了。"""
        want = ADULT_WORDS.get(arg.lower())
        if want is None:
            s = self.stories.active(chat_id)
            return adult_status(s.card) if s else NO_STORY

        def change(s: Story) -> tuple[Card, str] | str:
            try:
                return s.card.with_adult(want), ADULT_ON if want else ADULT_OFF
            except Underage as e:
                return f"這個故事不能開成人向：{under_18(e.where)}。成人向只給角色全是成年人的故事"

        return self._change_card(chat_id, change)

    def _change_card(
        self,
        chat_id: str,
        change: Callable[[Story], tuple[Card, str] | str],
        name: str | None = None,
        *,
        story_id: int | None = None,
    ) -> str:
        """改故事設定的唯一一步，在這個聊天室的鎖裡。change 回傳（新的設定，改好後要告訴玩家的話），或不改的原因。

        改的是進行中的故事；給了 story_id 就改那一個，它可能已經不是進行中的。
        name 是要改的角色，故事裡沒有就不呼叫 change。回傳要告訴玩家的話：改好了的那句，或沒有改的原因。
        """
        with self._locks[chat_id]:
            s = self.stories.get(story_id) if story_id is not None else self.stories.active(chat_id)
            if not s:
                return NO_STORY
            if name is not None and name not in s.card.names():
                return unknown_character(name, s.card)
            changed = change(s)
            if isinstance(changed, str):
                return changed
            card, said = changed
            if card.adult and s.card.adult and s.card.explicit() != card.explicit():
                # 新角色、照立繪寫的外貌、製作時補上的外觀……任何一種改動都可能讓設定寫著未成年，或不再寫著
                said += f"\n\n（成人向不再作用：{under_18(card.minors())}）" if s.card.explicit() else "\n\n（成人向恢復作用）"
            self.stories.update_card(s.id, card)
        return said

    def player_name(self, chat_id: str, player: Player | None) -> str | None:
        if not player:
            return None
        return self.stories.player_name(chat_id, player.id) or player.name or None

    def _name(self, chat_id: str, player: Player | None, arg: str) -> str:
        if not player:
            return "無法辨識你是誰"
        if not arg:
            return f"你在這個頻道的故事裡叫「{self.player_name(chat_id, player)}」。用「/name 名字」更改"
        if arg in ("重設", "reset"):
            self.stories.set_player_name(chat_id, player.id, None)
            return f"已改回你原本的顯示名稱「{player.name}」"
        name = arg[:MAX_PLAYER_NAME]
        self.stories.set_player_name(chat_id, player.id, name)
        return f"好的，在這個頻道的故事裡，大家會叫你「{name}」"

    @contextmanager
    def _taking(self, chat_id: str, turn: Turn) -> Iterator[None]:
        """做這一輪的期間不讓別人改這個故事；等待中、生成中都可以被 undo 取消。"""
        self.turns.open(chat_id, turn)
        try:
            with self._locks[chat_id]:
                yield
        finally:
            self.turns.close(chat_id, turn)

    def chat(
        self,
        text: str,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        speaker: str | None = None,
        turn: Turn | None = None,
    ) -> Reply:
        turn = turn or Turn()
        # 玩家訊息加上署名，NPC 才知道是誰在說話（多人同頻道也分得出來）；存檔也用署名版，歷史前綴保持穩定
        said = f"{speaker}：{text}" if speaker and text != CONTINUE else text
        with self._taking(chat_id, turn):
            s, rows = self.stories.active_with_recent(chat_id)
            if not s:
                return Reply([sys(NO_STORY)])
            recent = [m for _, m in rows]
            answer, beats = self.replies.write(s, recent, said, emit, turn, query=text)
            if not turn.settle():
                return Reply([], Kind.CANCELLED)
            if answer is None:
                self.turns.failed(chat_id, turn)
                return Reply(beats, Kind.FAILED, turn)
            turn.id = self.stories.record_turn(s.id, said, answer)
            self.turns.answered(chat_id)

        # 記憶抽取與摘要都要再呼叫 LLM，放背景執行不拖慢回覆
        self.chronicler.turn_finished(chat_id, s.id)
        return Reply(beats, Kind.STORY, turn)

    def regenerate(
        self, chat_id: str, emit: Callable[[list[Beat]], None] | None = None, turn: Turn | None = None
    ) -> Reply:
        """重新生成最後一段回覆：玩家那句不變；新回覆成功才取代舊的，失敗時故事裡的舊回覆原樣保留。"""
        turn = turn or Turn()
        with self._taking(chat_id, turn):
            s, rows = self.stories.active_with_recent(chat_id)
            if not s:
                return Reply([sys(NO_STORY)])
            if not (last := last_turn(rows)):
                return Reply([sys(NO_RETRY)])
            (user_id, user_msg), (reply_id, _) = last
            turn.id = user_id
            recent = [m for _, m in rows[:-2]]
            answer, beats = self.replies.write(s, recent, user_msg.text, emit, turn)
            if not turn.settle():
                return Reply([], Kind.CANCELLED)
            if answer is None:
                return Reply([*beats, sys("（原本那段回覆保留著，可以再 /retry 一次）")], Kind.FAILED)
            self.stories.replace_reply(reply_id, answer)
            self.turns.answered(chat_id)
        # 舊回覆可能已經整理進長期記憶：這一輪用新內容再整理一次
        self.chronicler.reply_replaced(chat_id, s.id, user_id)
        return Reply(beats, Kind.RETRY, turn)

    def undo(self, chat_id: str, turn: Turn | None = None) -> Reply:
        """收回最近的一輪：還沒有結果就中斷，已經存檔就從故事刪除。指定 turn 時只收回那一輪，它不是最近的就不動。"""
        return self.withdraw(chat_id, turn).now()

    def withdraw(self, chat_id: str, turn: Turn | None = None) -> Job:
        """同 undo，但像 receive 一樣分成兩步：能中斷的在這裡就中斷，要從故事刪除的排隊做。"""
        if reply := self._interrupt(chat_id, turn):
            return Job(lambda: reply, waits=False)
        return Job(lambda: self._take_back(chat_id, turn))

    def _interrupt(self, chat_id: str, turn: Turn | None = None) -> Reply | None:
        """中斷還沒有結果的那一輪，不會等待；沒有可以中斷的就是 None。"""
        return notice("（已中斷）") if self.turns.interrupt(chat_id, turn) else None

    def _take_back(self, chat_id: str, turn: Turn | None = None) -> Reply:
        """從故事刪除最近的一輪。"""
        with self._locks[chat_id]:
            if failed := self.turns.take_failed(chat_id, turn):
                # 最近一句沒有得到回覆，故事裡沒有它；不能往前收回到上一輪
                return Reply([sys("（已收回，那句話本來就沒有記進故事）")], Kind.UNDONE, failed)
            s, rows = self.stories.active_with_recent(chat_id)
            if not s:
                return notice(NO_STORY)
            last = last_turn(rows)
            if not last or (turn and turn.id != last[0][0]):
                return notice(NO_UNDO)
            user_id = last[0][0]
            self.stories.delete_from(s.id, user_id)
            self.chronicler.turn_undone(chat_id, s.id, user_id)
        return Reply([sys("（已收回上一輪，故事回到那句話之前）")], Kind.UNDONE, Turn(user_id))

    def depict(
        self,
        chat_id: str,
        make: Callable[[Studio], Callable[[Card, list[Message], Commission], Media]],
        turn: Turn | None = None,
    ) -> Reply:
        """把最後一段回覆做成圖片、語音或影片（make 選出 Studio 的 picture、reading 或 film）。對話不會改變。

        這裡只確定要做哪一段；做圖要幾十秒，放在 Reply.rest，期間不佔著鎖與順序，故事可以繼續。
        """
        turn = turn or Turn()
        if not self.studio:
            return notice("這個 bot 沒有開啟圖片、語音與影片功能（IMAGE_MODEL、SOUND_MODEL、VIDEO_MODEL 沒有設定）")
        with self._locks[chat_id]:
            s, rows = self.stories.active_with_recent(chat_id)
            # 不受前情提要影響：兩次 /video 之間舊對話被摘要掉時，仍然認得出是同一支影片
            recent = self.stories.before(s.id, rows[-1][0] + 1, FILM_BEFORE + 1) if rows else []
        if turn.cancelled:
            return Reply([], Kind.CANCELLED)
        if not s:
            return notice(NO_STORY)
        if not rows or rows[-1][1].role != "assistant":
            return notice(NO_REPLY)
        command = _Command(self, s, turn, *rows[-1])
        work = partial(make(self.studio), s.card, recent, command)
        turn_id = last[0][0] if (last := last_turn(rows)) else None
        return Reply([], rest=lambda: self._make(chat_id, work, command, turn, turn_id))

    def _make(
        self, chat_id: str, make: Callable[[], Media], command: _Command, turn: Turn, turn_id: int | None
    ) -> Reply:
        """turn_id 是成品屬於哪一輪；開場白沒有。"""
        try:
            # 等著要做的時候可能已經被收回
            command.check()
            media = make()
        except Cancelled:
            return Reply(command.told(), Kind.CANCELLED)
        except MediaError as e:
            # 做到一半失敗時，已經補上的外觀還是存下來了
            return Reply([sys(f"（{e}）"), *command.told()])
        with self._locks[chat_id]:
            if command.stale() or not turn.settle():
                return Reply(command.told(), Kind.CANCELLED)
            if turn_id is not None:
                turn.id = turn_id
        return Reply(command.told(), Kind.MEDIA, turn, media)

    def _cast(self, chat_id: str) -> str:
        s = self.stories.active(chat_id)
        # 陣容不顯示秘密，保留懸念
        return f"《{s.title}》\n{s.card.render(full=False)}" if s else NO_STORY

    def _recap(self, chat_id: str) -> str:
        """前情提要，以及長期記憶記住的事。"""
        s = self.stories.active(chat_id)
        if not s:
            return NO_STORY
        recap = f"《{s.title}》前情提要：\n{s.summary}" if s.summary else f"《{s.title}》劇情還不長，還沒有前情提要"
        try:
            items = self.memory.list(chat_id, s.id)
        except Exception:
            # 讀不到記憶時，前情提要還是要給
            log.exception("memory list failed")
            return f"{recap}\n\n（記住的事暫時讀不到，請稍後再試）"
        return f"{recap}\n\n" + ("故事記得：\n" + "\n".join(f"- {m}" for m in items) if items else "還沒有記住的事")

    def _list_stories(self, chat_id: str) -> str:
        stories = self.stories.list(chat_id)
        if not stories:
            return NO_STORY
        active = self.stories.active(chat_id)
        lines = [
            f"{'▶' if active and s.id == active.id else '　'}{i}. 《{s.title}》{'、'.join(s.card.names())}"
            for i, s in enumerate(stories, 1)
        ]
        return "你的故事：\n" + "\n".join(lines) + "\n\n用「/switch 編號」切換"

    def _switch(self, chat_id: str, arg: str) -> str:
        """沒有編號時列出故事。"""
        if not arg:
            return self._list_stories(chat_id)
        stories = self.stories.list(chat_id)
        if not arg.isdigit() or not 1 <= int(arg) <= len(stories):
            return "請輸入正確的編號，例如 /switch 1（只打 /switch 可以查看）"
        with self._locks[chat_id]:
            s = self.stories.switch(chat_id, stories[int(arg) - 1].id)
        return f"已切換到《{s.title}》\n\n用 /recap 回顧前情"


PLATFORM_NAMES = {"discord": "Discord", "telegram": "Telegram"}


def _whoami(bot: Bot, r: Request) -> Reply:
    return notice(f"名稱：{r.player.name}\nID：{r.player.id}" if r.player else "無法辨識你是誰")


def _always(r: Request) -> bool:
    return True


def _without_arg(r: Request) -> bool:
    return not r.arg


# 所有指令。/help 的內容、各平台的指令選單與 respond 的分派都由這張表產生
COMMANDS: dict[str, Command] = {
    c.name: c
    for c in [
        Command(
            "play",
            lambda b, r: Reply(b.play(r.chat_id, r.arg)),
            "劇本列表；加上編號就開始那個劇本",
            "開始劇本；不加編號會列出劇本",
            arg="編號",
            arg_optional=True,
            aliases=("/list",),
            views=_without_arg,
        ),
        Command(
            "new",
            lambda b, r: Reply(b.new_story(r.chat_id, r.arg)),
            "讓 AI 依構想開新故事",
            "開新故事，可描述多位角色，例如「/new 我是新來的騎士，傲嬌公主和她腹黑的宰相」",
            arg="構想",
        ),
        Command("addnpc", lambda b, r: notice(b.add_npc(r.chat_id, r.arg)), "在目前故事加入新角色", "在目前故事加入新角色", arg="構想"),
        Command("cast", lambda b, r: notice(b._cast(r.chat_id)), "角色陣容", "查看角色陣容", views=_always),
        Command(
            "continue",
            lambda b, r: b.chat(CONTINUE, r.chat_id, r.emit, turn=r.turn),
            "你暫不行動，讓角色們推進劇情",
            "你暫不行動，讓角色們自己推進劇情",
            opens=True,
        ),
        Command(
            "retry",
            lambda b, r: b.regenerate(r.chat_id, r.emit, r.turn),
            "對上一段回覆不滿意，重新生成",
            "對上一段回覆不滿意，重新生成（你說的那句不變）",
            opens=True,
        ),
        Command(
            "undo",
            lambda b, r: b._take_back(r.chat_id),
            "收回你剛才那句話和它的回覆；還在生成就中斷",
            "收回你剛才那句話和它的回覆，可以連續往回收；還在生成就直接中斷",
            at_once=lambda b, r: b._interrupt(r.chat_id),
        ),
        Command(
            "image",
            lambda b, r: b.depict(r.chat_id, lambda studio: studio.picture, r.turn),
            "把上一段回覆畫成圖片",
            "把上一段回覆畫成圖片",
        ),
        Command(
            "sound",
            lambda b, r: b.depict(r.chat_id, lambda studio: studio.reading, r.turn),
            "把上一段回覆用日文唸出來",
            "把上一段回覆用日文唸出來：旁白和每個角色各有自己的聲音",
        ),
        Command(
            "video",
            lambda b, r: b.depict(r.chat_id, lambda studio: studio.film, r.turn),
            "把上一段回覆拍成動畫（你的視角）",
            "把上一段回覆拍成動畫：你的視角，角色用日文說出每一句對白，附中文字幕；要等幾分鐘，每天有次數上限",
        ),
        # 選單裡沒有參數：點下去只會看到確認說明，要再輸入「/restart 確定」才會刪
        Command(
            "restart",
            lambda b, r: Reply(b.restart(r.chat_id, r.arg)),
            "目前的故事從頭開始，並刪除舊進度（會先確認）",
            "目前的故事從頭開始，並刪除舊的對話與記憶（會先請你確認）",
        ),
        Command(
            "recap",
            lambda b, r: notice(b._recap(r.chat_id)),
            "前情提要與故事記住的事",
            "前情提要與故事記住的事",
            aliases=("/memory",),
            views=_always,
        ),
        Command(
            "switch",
            lambda b, r: notice(b._switch(r.chat_id, r.arg)),
            "這個頻道的所有故事；加上編號就切換",
            "切換故事；不加編號會列出所有故事",
            arg="編號",
            arg_optional=True,
            aliases=("/stories",),
            views=_without_arg,
        ),
        Command(
            "avatar",
            None,
            "替目前故事的角色換頭像",
            "換角色頭像（僅 Discord）",
            arg="角色名（附圖片）",
            platforms=frozenset({"discord"}),
        ),
        Command(
            "portrait",
            None,
            "替目前故事的角色換立繪，/image 與 /video 會照著畫",
            "換角色立繪，/image 與 /video 會照著畫；圖會傳給模型的廠商，請不要用真人照片",
            arg="角色名（附圖片）",
        ),
        Command(
            "voice",
            lambda b, r: notice(b.set_voice(r.chat_id, r.arg)),
            "查看或更換角色的聲音",
            "查看角色的聲音；「/voice 角色 編號」更換",
            arg="角色與編號",
            views=_without_arg,
        ),
        Command(
            "mylook",
            lambda b, r: notice(b.set_player_look(r.chat_id, r.arg)),
            "查看或更換影片裡你的手與袖子",
            "查看影片裡你的手與袖子；「/mylook 描述」更換",
            arg="描述",
            arg_optional=True,
            views=_without_arg,
        ),
        Command(
            "name",
            lambda b, r: notice(b._name(r.chat_id, r.player, r.arg)),
            "設定你在這個頻道故事裡的名字（重設：改回原本的顯示名稱）",
            "設定你在這個頻道故事裡的名字（/name 重設 改回原本的顯示名稱）",
            arg="名字",
            views=_without_arg,
        ),
        Command(
            "adult",
            lambda b, r: notice(b.set_adult(r.chat_id, r.arg)),
            "查看或切換成人向（只影響故事的文字）",
            "成人向：「/adult 開」之後親密場面會直接寫出來，「/adult 關」改回含蓄；只影響文字，角色必須都是成年人",
            arg="開或關",
            arg_optional=True,
            views=_without_arg,
        ),
        Command("help", lambda b, r: notice(HELP_TEXT), "指令說明", aliases=("help", "說明", "/start"), views=_always),
        # Discord 自己有 /me，打了不會傳到 bot；/me 只在 Telegram 有用
        Command("whoami", _whoami, aliases=("/me",), views=_always),
    ]
}

ALIASES: dict[str, Command] = {
    alias: c for c in COMMANDS.values() for alias in (f"/{c.name}", *c.aliases)
}


def menu(platform: str) -> list[Command]:
    """這個平台的指令選單要註冊的指令。"""
    return [
        c
        for c in COMMANDS.values()
        if c.menu and (c.platforms is None or platform in c.platforms)
    ]


def command_in(text: str) -> tuple[Command | None, str]:
    """文字開頭的指令與後面的參數；不是指令時是 None。中間隔的可以是換行或全形空白。

    沒有斜線的別名（help、說明）要單獨一句才算，後面還有字的是故事裡說的話。
    """
    head, *rest = text.split(None, 1) or [""]
    if rest and not head.startswith("/"):
        return None, ""
    return ALIASES.get(head.lower()), rest[0].strip() if rest else ""


def picture_command(text: str) -> tuple[str, str] | None:
    """「/portrait 公主」這類要附圖的指令 →（指令, 角色名）；其他文字是 None。"""
    cmd, name = command_in(text)
    return (cmd.name, name) if cmd and cmd.handler is None else None


HELP_TEXT = (
    "沈浸式小說指令：\n"
    + "\n".join(f"/{c.name}{' ' + c.arg if c.arg else ''} - {c.help}" for c in COMMANDS.values() if c.help)
    + "\n直接打字就是你在故事中的行動或對白；「@角色名 …」對特定角色說話；「（OOC: …）」跟作者場外對話。"
)
