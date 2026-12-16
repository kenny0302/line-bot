"""指令與對話流程：一則玩家訊息進來，回傳 Reply；串流時邊生成邊拆段送出。"""

import hashlib
import logging
import threading
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from itertools import zip_longest
from pathlib import Path

from . import story as st
from .avatars import MAX_PIXELS, ImageTooLarge, identicon, square_png
from .card import Card
from .chronicle import Chronicler
from .content import Library
from .llm import Message, Provider, Refused
from .media import Media, MediaError, Studio
from .memory import LongTermMemory
from .store import Story, StoryStore
from .story import Beat
from .turn import Cancelled, Turn
from .window import ContextWindow
from .zh import to_traditional, traditional_stream

log = logging.getLogger(__name__)

NO_STORY = "還沒有進行中的故事。用 /list 挑選劇本，或用「/new 構想」讓 AI 創作，例如：\n/new 我是迷路的旅人，森林裡住著傲嬌魔女和她的使魔黑貓"

NO_RETRY = "沒有可以重新生成的回覆：要先有一輪對話（開場白不能重新生成）"
NO_UNDO = "沒有可以收回的對話：開場白、以及已經整理進前情提要的對話不能收回"
NO_REPLY = "還沒有可以做成圖片或語音的回覆"
# /restart 會刪資料，要明確輸入其中一個字才執行
RESTART_WORDS = ("確定", "confirm", "yes")

MAX_PLAYER_NAME = 20
CONTINUE = "（繼續）"

# 每輪附上的相關記憶條數、章節紀錄則數
MEMORY_LIMIT = 12
CHAPTER_LIMIT = 2
# 搜尋記憶時附上上一段回覆結尾的字數
QUERY_CONTEXT = 200
# 串流在送出任何段落前失敗時的總嘗試次數
STREAM_ATTEMPTS = 2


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
    MEDIA = "media"  # 最後一段回覆的圖片或語音；屬於 turn 那一輪，那一輪被收回或取代時一起收回
    UNDONE = "undone"  # 收回了 turn 那一輪：玩家那句和它的回覆都收回


@dataclass(frozen=True)
class Reply:
    beats: list[Beat]
    kind: Kind = Kind.NOTICE
    # story、retry、media、undone 是哪一輪；failed 時有值表示之後可以用 /undo 收回玩家那句
    turn: Turn | None = None
    media: Media | None = None


def notice(text: str) -> Reply:
    return Reply([sys(text)])


@dataclass(frozen=True)
class Request:
    """一則指令：發生在哪個故事空間、指令後面的參數、誰說的、串流用的 emit、取消用的 turn。"""

    chat_id: str
    arg: str
    player: "Player | None" = None
    emit: Callable[[list[Beat]], None] | None = None
    turn: Turn | None = None

    @property
    def platform(self) -> str:
        # chat_id 的前綴就是平台：discord:123、telegram:456
        return self.chat_id.partition(":")[0]


@dataclass(frozen=True)
class Command:
    """一個指令。menu 是平台指令選單的短說明，help 是 /help 裡的說明；None 表示不列出。"""

    name: str
    handler: Callable[["Bot", Request], Reply] | None
    menu: str | None = None
    help: str | None = None
    arg: str | None = None
    aliases: tuple[str, ...] = ()
    # 只在這些平台有效；None 表示全部。handler 為 None 的由平台自己處理（例如 Discord 的 /avatar 要附圖）
    platforms: frozenset[str] | None = None


def memory_queries(text: str, recent: list[Message]) -> list[str]:
    """搜尋記憶用的字串：玩家這句話，以及上一段回覆的結尾（「好」「然後呢」這種短句要靠它才找得到相關的事）。

    兩者分開搜：接成一句的話，較長的結尾會蓋過玩家真正提到的人事物。
    """
    last = next((m.text for m in reversed(recent) if m.role == "assistant"), "")
    return [q for q in ("" if text == CONTINUE else text, last[-QUERY_CONTEXT:]) if q.strip()]


def last_turn(rows: list[tuple[int, Message]]) -> tuple[tuple[int, Message], tuple[int, Message]] | None:
    """最後一輪（玩家那句、回覆）；只有開場白時是 None。"""
    if len(rows) < 2 or rows[-1][1].role != "assistant" or rows[-2][1].role != "user":
        return None
    return rows[-2], rows[-1]


def merge_ranked(results: list[list[str]], limit: int) -> list[str]:
    """依名次輪流取各次搜尋的結果，去掉重複，最多 limit 筆。"""
    ranked = (item for rank in zip_longest(*results) for item in rank if item is not None)
    return list(dict.fromkeys(ranked))[:limit]


class _Interrupted(Exception):
    """串流中途失敗且已送出部分段落。"""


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
        studio: Studio | None = None,
    ):
        self.llm = llm
        self.stories = stories
        self.memory = memory
        self.chronicler = chronicler
        self.library = library or Library({}, [])
        # 頭像網址前綴（https），Discord 要能從外部取得圖片
        self.public_url = public_url.rstrip("/")
        self.avatar_dir = avatar_dir
        self.window = window
        # 做圖片與語音；None 表示沒有開啟
        self.studio = studio
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        # 每個聊天空間等待中與生成中的各輪（舊到新），以及最近一句沒有得到回覆的話
        self._open: defaultdict[str, list[Turn]] = defaultdict(list)
        self._failed: dict[str, Turn] = {}

    def respond(
        self,
        text: str,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        player: Player | None = None,
        turn: Turn | None = None,
    ) -> Reply:
        """回傳尚未送出的段落；有 emit 時串流生成，每段寫好就先透過 emit 送出。給了 turn 就能在途中取消。"""
        head, _, arg = text.partition(" ")
        cmd = ALIASES.get(head.lower())
        if cmd is None:
            return self.chat(text, chat_id, emit, self.player_name(chat_id, player), turn)
        req = Request(chat_id, arg.strip(), player, emit, turn)
        if cmd.handler is None or (cmd.platforms and req.platform not in cmd.platforms):
            where = "、".join(PLATFORM_NAMES.get(p, p) for p in sorted(cmd.platforms or ()))
            return notice(f"這個指令只在 {where} 有效")
        return cmd.handler(self, req)

    def new_story(self, chat_id: str, idea: str) -> list[Beat]:
        if not idea:
            return [sys("請在 /new 後面描述想要的故事與角色，例如：\n/new 我是新來的騎士，傲嬌公主和她腹黑的宰相")]
        with self._locks[chat_id]:
            try:
                card = Card.from_dict(st.create_card(self.llm, idea))
            except Refused:
                return [sys("抱歉，這個設定我沒辦法寫")]
            except Exception:
                log.exception("create card failed")
                return [sys("建立故事失敗，請稍後再試")]
            card = replace(card, title=card.title or "未命名")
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
        sc = self.library.find(key)
        if not sc:
            return [sys("找不到這個劇本，用 /list 查看編號")]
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
        files.setdefault(st.NARRATOR, "")
        if self.avatar_dir:
            files = {name: f or identicon(name, self.avatar_dir) for name, f in files.items()}
        return {name: f"{self.public_url}/avatars/{f}" for name, f in files.items() if f}

    def set_avatar(self, chat_id: str, name: str, image: bytes) -> str:
        """替目前故事的角色換頭像（只影響這個故事）。"""
        if not self.avatar_dir:
            return "伺服器沒有設定頭像目錄"
        with self._locks[chat_id]:
            s = self.stories.active(chat_id)
            if not s:
                return NO_STORY
            if name not in s.card.names():
                return f"這個故事沒有「{name}」，目前角色：{'、'.join(s.card.names())}"
            filename = f"story{s.id}-{hashlib.sha256(image).hexdigest()[:12]}.png"
            try:
                square_png(image, self.avatar_dir / filename)
            except ImageTooLarge:
                return f"圖片尺寸太大，請縮到 {MAX_PIXELS // 1_000_000} 百萬像素以內（例如 4000×4000）"
            except Exception:
                return "無法讀取這張圖片，請改用 PNG、JPG 或 WebP"
            self.stories.update_card(s.id, s.card.with_avatar(name, filename))
        return f"已更新「{name}」的頭像"

    def add_npc(self, chat_id: str, idea: str) -> str:
        if not idea:
            return "請在 /addnpc 後面描述新角色，例如：\n/addnpc 神秘的流浪吟遊詩人，似乎認識公主"
        with self._locks[chat_id]:
            s = self.stories.active(chat_id)
            if not s:
                return NO_STORY
            try:
                npc = st.create_npc(self.llm, s.card, s.summary, idea)
                card = s.card.with_npc(npc)
            except Refused:
                return "抱歉，這個角色我沒辦法寫"
            except Exception:
                log.exception("create npc failed")
                return "建立角色失敗，請稍後再試"
            if npc["name"] in s.card.names():
                return f"已經有叫「{npc['name']}」的角色了，換個構想試試"
            self.stories.update_card(s.id, card)
        return f"新角色加入：{npc['name']}\n{npc.get('appearance', '')}\n\n他會在合適的時機登場。"

    def _generate(
        self, system: str, history: list[Message], card: Card, keep: list[str], emit, turn: Turn
    ) -> tuple[str, list[Beat]]:
        """回傳（完整回覆、尚未送出的段落）。keep 是簡轉繁時不能改的名字。"""
        names = card.names()
        if emit is None or not hasattr(self.llm, "stream"):
            answer = to_traditional(self.llm.chat(system, history), keep)
            return answer, st.parse_script(answer, names)
        for attempt in range(STREAM_ATTEMPTS):
            answer, sent = "", 0
            try:
                for piece in traditional_stream(turn.read(self.llm.stream(system, history)), keep):
                    answer += piece
                    # parse_script 會合併同角色的連續段落，所以除了最後一段，其餘都已定稿
                    done = st.parse_script(answer, names)[:-1]
                    if len(done) > sent:
                        try:
                            emit(done[sent:])
                        except Exception:
                            # 平台送到一半失敗：畫面上可能已有部分段落，不能當成還沒送出就重來
                            log.exception("emit failed after %d beats", sent)
                            raise _Interrupted() from None
                        sent = len(done)
            except (Refused, Cancelled, _Interrupted):
                raise
            except Exception:
                if sent:
                    # 已經送出部分內容，這輪不存檔，提示玩家重來
                    log.exception("stream interrupted after %d beats", sent)
                    raise _Interrupted() from None
                if attempt + 1 == STREAM_ATTEMPTS:
                    raise
                # 上游（尤其免費模型）偶爾一開頭就斷線；還沒送出任何內容，重送玩家不會察覺
                log.warning("stream failed before any beat, retrying", exc_info=True)
                continue
            return answer, st.parse_script(answer, names)[sent:]
        raise AssertionError("unreachable")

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
        """登記這一輪並等前面的做完；等待中、生成中都可以被 undo 取消。"""
        self._open[chat_id].append(turn)
        try:
            with self._locks[chat_id]:
                yield
        finally:
            self._open[chat_id].remove(turn)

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
            answer, beats = self._produce(s, said, text, recent, emit, turn)
            if not turn.settle():
                return Reply([], Kind.CANCELLED)
            if answer is None:
                self._failed[chat_id] = turn
                return Reply(beats, Kind.FAILED, turn)
            turn.id = self.stories.record_turn(s.id, said, answer)
            self._failed.pop(chat_id, None)

        # 記憶抽取與摘要都要再呼叫 LLM，放背景執行不拖慢回覆
        self.chronicler.turn_finished(chat_id, s.id)
        return Reply(beats, Kind.STORY, turn)

    def _produce(
        self, s, said: str, query: str, recent: list[Message], emit, turn: Turn
    ) -> tuple[str | None, list[Beat]]:
        """對玩家的 said 生成回覆。成功回傳（完整回覆、尚未送出的段落）；失敗回傳（None、要給玩家看的說明）。"""
        memories, chapters = self._recall(s, memory_queries(query, recent))
        system, history = self.window.prompt(s, recent, said, memories, chapters)
        try:
            answer, beats = self._generate(system, history, s.card, st.proper_names(s.card, [*recent, Message("user", said)]), emit, turn)
        except Cancelled:
            return None, []
        except _Interrupted:
            return None, [sys("（回覆中斷了，這段不會記錄，請再傳一次）")]
        except Refused:
            return None, [sys("（這段劇情我沒辦法寫，換個方向試試？）")]
        except Exception:
            log.exception("llm chat failed")
            return None, [sys("（AI 暫時無法回應，請稍後再試）")]
        if not answer.strip():
            return None, [sys("（AI 沒有產生回覆）")]
        return answer, beats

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
            answer, beats = self._produce(s, user_msg.text, user_msg.text, recent, emit, turn)
            if not turn.settle():
                return Reply([], Kind.CANCELLED)
            if answer is None:
                return Reply([*beats, sys("（原本那段回覆保留著，可以再 /retry 一次）")], Kind.FAILED)
            self.stories.replace_reply(reply_id, answer)
            self._failed.pop(chat_id, None)
        # 舊回覆可能已經整理進長期記憶：這一輪用新內容再整理一次
        self.chronicler.reply_replaced(chat_id, s.id, user_id)
        return Reply(beats, Kind.RETRY, turn)

    def undo(self, chat_id: str, turn: Turn | None = None) -> Reply:
        """收回最近的一輪：還沒有結果就中斷，已經存檔就從故事刪除。指定 turn 時只收回那一輪，它不是最近的就不動。"""
        waiting = [t for t in reversed(self._open[chat_id][:]) if not t.cancelled]
        if turn is None:
            if waiting and waiting[0].cancel():
                return notice("（已中斷）")
        elif turn.cancel():
            return notice("（已中斷）")
        elif turn.id is not None:
            # 這一輪正在重新生成：整輪都要收回，不用等它寫完
            for t in waiting:
                if t.id == turn.id:
                    t.cancel()
        with self._locks[chat_id]:
            failed = self._failed.get(chat_id)
            if failed and turn in (None, failed):
                # 最近一句沒有得到回覆，故事裡沒有它；不能往前收回到上一輪
                del self._failed[chat_id]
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
        self, chat_id: str, make: Callable[[Story, list[Message]], Media], turn: Turn | None = None
    ) -> Reply:
        """把最後一段回覆做成圖片或語音（make 是 _picture 或 _reading）。對話不會改變。"""
        turn = turn or Turn()
        if not self.studio:
            return notice("這個 bot 沒有開啟圖片與語音功能（IMAGE_MODEL、SOUND_MODEL 沒有設定）")
        # 還在生成的那一輪寫完才知道最後一段是什麼；做圖要幾十秒，期間不佔著鎖，故事可以繼續
        with self._locks[chat_id]:
            s, rows = self.stories.active_with_recent(chat_id)
        if not s:
            return notice(NO_STORY)
        if not rows or rows[-1][1].role != "assistant":
            return notice(NO_REPLY)
        reply_id, reply = rows[-1]
        try:
            media = make(s, [m for _, m in rows])
        except MediaError as e:
            return notice(f"（{e}）")
        with self._locks[chat_id]:
            # 做的期間那段回覆被 /undo 或 /retry 換掉了
            stale = self.stories.before(s.id, reply_id + 1, 1) != [reply]
            if not turn.settle() or stale:
                return Reply([], Kind.CANCELLED)
            if last := last_turn(rows):
                turn.id = last[0][0]
        return Reply([], Kind.MEDIA, turn, media)

    def _picture(self, s: Story, recent: list[Message]) -> Media:
        return self.studio.picture(s.card, recent)

    def _reading(self, s: Story, recent: list[Message]) -> Media:
        media, casting = self.studio.reading(s.card, recent)
        if casting:
            # 製作期間設定可能被 /addnpc、/avatar 改過：補在最新的設定上
            with self._locks[s.chat_id]:
                if latest := self.stories.get(s.id):
                    self.stories.update_card(s.id, latest.card.with_voices(casting))
        return media

    def _recall(self, s, queries: list[str]) -> tuple[list[str], list[str]]:
        """回傳（相關記憶、相關章節紀錄）；搜尋失敗就當作沒有，不擋對話。"""
        try:
            memories = [self.memory.search(s.chat_id, s.id, q, limit=MEMORY_LIMIT) for q in queries]
            # 章節紀錄在舊對話併入前情提要時才產生，還沒摘要過就不用找
            chapters = [
                self.memory.search_chapters(s.chat_id, s.id, q, limit=CHAPTER_LIMIT) for q in queries if s.summary
            ]
        except Exception:
            log.exception("memory search failed")
            return [], []
        return merge_ranked(memories, MEMORY_LIMIT), merge_ranked(chapters, CHAPTER_LIMIT)

    def _cast(self, chat_id: str) -> str:
        s = self.stories.active(chat_id)
        # 陣容不顯示秘密，保留懸念
        return f"《{s.title}》\n{s.card.render(full=False)}" if s else NO_STORY

    def _recap(self, chat_id: str) -> str:
        s = self.stories.active(chat_id)
        if not s:
            return NO_STORY
        return f"《{s.title}》前情提要：\n{s.summary}" if s.summary else "劇情還不長，還沒有前情提要"

    def _memories(self, chat_id: str) -> str:
        s = self.stories.active(chat_id)
        if not s:
            return NO_STORY
        items = self.memory.list(chat_id, s.id)
        return "故事記得：\n" + "\n".join(f"- {m}" for m in items) if items else "還沒有記住的事"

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
        stories = self.stories.list(chat_id)
        if not arg.isdigit() or not 1 <= int(arg) <= len(stories):
            return "請輸入正確的編號，例如 /switch 1（用 /stories 查看）"
        with self._locks[chat_id]:
            s = self.stories.switch(chat_id, stories[int(arg) - 1].id)
        return f"已切換到《{s.title}》\n\n用 /recap 回顧前情"


PLATFORM_NAMES = {"discord": "Discord", "telegram": "Telegram"}


def _me(bot: Bot, r: Request) -> Reply:
    return notice(f"名稱：{r.player.name}\nID：{r.player.id}" if r.player else "無法辨識你是誰")


# 所有指令。/help 的內容、各平台的指令選單與 respond 的分派都由這張表產生
COMMANDS: dict[str, Command] = {
    c.name: c
    for c in [
        Command("list", lambda b, r: notice(b._list_scenarios()), "劇本列表", "劇本列表"),
        Command("play", lambda b, r: Reply(b.play(r.chat_id, r.arg)), "開始劇本", "開始劇本", arg="編號"),
        Command(
            "new",
            lambda b, r: Reply(b.new_story(r.chat_id, r.arg)),
            "讓 AI 依構想開新故事",
            "開新故事，可描述多位角色，例如「/new 我是新來的騎士，傲嬌公主和她腹黑的宰相」",
            arg="構想",
        ),
        Command("addnpc", lambda b, r: notice(b.add_npc(r.chat_id, r.arg)), "在目前故事加入新角色", "在目前故事加入新角色", arg="構想"),
        Command("cast", lambda b, r: notice(b._cast(r.chat_id)), "角色陣容", "查看角色陣容", aliases=("/character",)),
        Command(
            "continue",
            lambda b, r: b.chat(CONTINUE, r.chat_id, r.emit, turn=r.turn),
            "你暫不行動，讓角色們推進劇情",
            "你暫不行動，讓角色們自己推進劇情",
            aliases=("/next",),
        ),
        Command(
            "retry",
            lambda b, r: b.regenerate(r.chat_id, r.emit, r.turn),
            "對上一段回覆不滿意，重新生成",
            "對上一段回覆不滿意，重新生成（你說的那句不變）",
            aliases=("/regen", "/reroll"),
        ),
        Command(
            "undo",
            lambda b, r: b.undo(r.chat_id),
            "收回你剛才那句話和它的回覆；還在生成就中斷",
            "收回你剛才那句話和它的回覆，可以連續往回收；還在生成就直接中斷",
        ),
        Command(
            "image",
            lambda b, r: b.depict(r.chat_id, b._picture, r.turn),
            "把上一段回覆畫成圖片",
            "把上一段回覆畫成圖片",
        ),
        Command(
            "sound",
            lambda b, r: b.depict(r.chat_id, b._reading, r.turn),
            "把上一段回覆唸出來（對白是日文）",
            "把上一段回覆唸出來：旁白唸中文，角色用各自的聲音唸日文",
        ),
        # 選單裡沒有參數：點下去只會看到確認說明，要再輸入「/restart 確定」才會刪
        Command(
            "restart",
            lambda b, r: Reply(b.restart(r.chat_id, r.arg)),
            "目前的故事從頭開始，並刪除舊進度（會先確認）",
            "目前的故事從頭開始，並刪除舊的對話與記憶（會先請你確認）",
        ),
        Command("recap", lambda b, r: notice(b._recap(r.chat_id)), "前情提要", "前情提要"),
        Command("memory", lambda b, r: notice(b._memories(r.chat_id)), "故事記住的事", "故事記住的事"),
        Command("stories", lambda b, r: notice(b._list_stories(r.chat_id)), "這個頻道的所有故事", "所有故事"),
        Command("switch", lambda b, r: notice(b._switch(r.chat_id, r.arg)), "切換故事", "切換故事", arg="編號"),
        Command(
            "avatar",
            None,
            help="換角色頭像（僅 Discord）",
            arg="角色名（附圖片）",
            platforms=frozenset({"discord"}),
        ),
        Command(
            "name",
            lambda b, r: notice(b._name(r.chat_id, r.player, r.arg)),
            "設定你在這個頻道故事裡的名字（重設：改回原本的顯示名稱）",
            "設定你在這個頻道故事裡的名字（/name 重設 改回原本的顯示名稱）",
            arg="名字",
        ),
        Command("help", lambda b, r: notice(HELP_TEXT), "指令說明", aliases=("help", "說明", "/start")),
        Command("me", _me),
        Command("ping", lambda b, r: notice("pong")),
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
        if c.menu and c.handler and (c.platforms is None or platform in c.platforms)
    ]


HELP_TEXT = (
    "沈浸式小說指令：\n"
    + "\n".join(f"/{c.name}{' ' + c.arg if c.arg else ''} - {c.help}" for c in COMMANDS.values() if c.help)
    + "\n直接打字就是你在故事中的行動或對白；「@角色名 …」對特定角色說話；「（OOC: …）」跟作者場外對話。"
)
