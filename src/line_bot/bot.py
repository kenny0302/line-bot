import hashlib
import logging
import threading
from collections import defaultdict
from concurrent.futures import Executor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import story as st
from .avatars import MAX_PIXELS, ImageTooLarge, identicon, square_png
from .content import Library
from .llm import Message, Provider, Refused
from .memory import LongTermMemory
from .store import StoryStore
from .story import Beat

log = logging.getLogger(__name__)

HELP_TEXT = """沈浸式小說指令：
/list - 劇本列表
/play 編號 - 開始劇本
/new 構想 - 開新故事，可描述多位角色，例如「/new 我是新來的騎士，傲嬌公主和她腹黑的宰相」
/addnpc 構想 - 在目前故事加入新角色
/cast - 查看角色陣容
/continue - 你暫不行動，讓角色們自己推進劇情
/retry - 對上一段回覆不滿意，重新生成（你說的那句不變）
/restart - 目前的故事從頭開始，並刪除舊的對話與記憶（會先請你確認）
/recap - 前情提要
/memory - 故事記住的事
/stories - 所有故事
/switch 編號 - 切換故事
/avatar 角色名（附圖片）- 換角色頭像（僅 Discord）
/name 名字 - 設定你在這個頻道故事裡的名字（/name 重設 改回原本的顯示名稱）
直接打字就是你在故事中的行動或對白；「@角色名 …」對特定角色說話；「（OOC: …）」跟作者場外對話。"""

# 各平台註冊的指令：名稱 → （說明、參數名稱）；都對應到同名的文字指令
COMMANDS: dict[str, tuple[str, str | None]] = {
    "list": ("劇本列表", None),
    "play": ("開始劇本", "編號"),
    "new": ("讓 AI 依構想開新故事", "構想"),
    "addnpc": ("在目前故事加入新角色", "構想"),
    "cast": ("角色陣容", None),
    "continue": ("你暫不行動，讓角色們推進劇情", None),
    "retry": ("對上一段回覆不滿意，重新生成", None),
    # 沒有參數：選單點下去只會看到確認說明，要再輸入「/restart 確定」才會刪
    "restart": ("目前的故事從頭開始，並刪除舊進度（會先確認）", None),
    "recap": ("前情提要", None),
    "memory": ("故事記住的事", None),
    "stories": ("這個頻道的所有故事", None),
    "switch": ("切換故事", "編號"),
    "name": ("設定你在這個頻道故事裡的名字（重設：改回原本的顯示名稱）", "名字"),
    "help": ("指令說明", None),
}

NO_STORY = "還沒有進行中的故事。用 /list 挑選劇本，或用「/new 構想」讓 AI 創作，例如：\n/new 我是迷路的旅人，森林裡住著傲嬌魔女和她的使魔黑貓"

NO_RETRY = "沒有可以重新生成的回覆：要先有一輪對話（開場白不能重新生成）"
# /restart 會刪資料，要明確輸入其中一個字才執行
RESTART_WORDS = ("確定", "confirm", "yes")

MAX_PLAYER_NAME = 20
STORY_START = "（故事開始）"
CONTINUE = "（繼續）"

# 每輪附上的相關記憶條數、章節紀錄則數
MEMORY_LIMIT = 12
CHAPTER_LIMIT = 2
# 搜尋記憶時附上上一段回覆結尾的字數
QUERY_CONTEXT = 200
# 一次交給記憶抽取的訊息數（三輪左右），補做積壓時不會超出模型的 context
MEMORY_BATCH = 6
# 串流在送出任何段落前失敗時的總嘗試次數
STREAM_ATTEMPTS = 2


@dataclass(frozen=True)
class Player:
    """發話的玩家；name 是平台上的顯示名稱，可被 /name 設定的故事名字覆寫。"""

    id: str
    name: str


def sys(text: str) -> Beat:
    return Beat(None, text)


def estimate_tokens(text: str) -> int:
    """保守估計：中文約 1 字 1 token，英文會高估，寧可少送也不要超出 context。"""
    return len(text)


def fit_history(system: str, history: list[Message], budget: int | None) -> list[Message]:
    """從最舊的訊息開始丟，直到 system + 歷史放得進 budget；最新一則一定保留。"""
    if budget is None:
        return history
    remaining = budget - estimate_tokens(system)
    kept: list[Message] = []
    for m in reversed(history):
        cost = estimate_tokens(m.text)
        if kept and cost > remaining:
            break
        kept.append(m)
        remaining -= cost
    kept.reverse()
    if kept[0].role == "assistant":
        kept.insert(0, Message("user", STORY_START))
    return kept


def memory_query(text: str, recent: list[Message]) -> str:
    """搜尋記憶用的字串：玩家這句話加上上一段回覆的結尾，「好」「然後呢」這種短句才找得到相關的事。"""
    last = next((m.text for m in reversed(recent) if m.role == "assistant"), "")
    tail = last[-QUERY_CONTEXT:]
    if text == CONTINUE:
        return tail
    return f"{text}\n{tail}" if tail else text


class _Interrupted(Exception):
    """串流中途失敗且已送出部分段落。"""


class Bot:
    def __init__(
        self,
        llm: Provider,
        stories: StoryStore,
        memory: LongTermMemory,
        background: Executor,
        history_turns: int = 10,
        library: Library | None = None,
        public_url: str = "",
        memory_delay: float = 0,
        avatar_dir: Path | None = None,
    ):
        self.llm = llm
        self.stories = stories
        self.memory = memory
        self.background = background
        self.library = library or Library({}, [])
        # 頭像網址前綴（https），Discord 要能從外部取得圖片
        self.public_url = public_url.rstrip("/")
        self.avatar_dir = avatar_dir
        # 近期原文保留則數；超過兩倍時把較舊的部分併入前情提要
        self.keep = history_turns * 2
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        # >0 時等聊天室閒置這麼多秒才整理記憶與摘要，避免與下一輪對話搶並行額度
        self.memory_delay = memory_delay
        self._timers: dict[tuple[str, int], threading.Timer] = {}
        self._pending_lock = threading.Lock()
        # 有 context 上限的模型（例如 12K）要預留輸出空間
        max_context = getattr(llm, "max_context", None)
        self.budget = max_context - getattr(llm, "max_tokens", 2048) - 512 if max_context else None

    def respond(
        self,
        text: str,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        player: Player | None = None,
        on_replace: Callable[[], None] | None = None,
    ) -> list[Beat]:
        """回傳尚未送出的段落；有 emit 時串流生成，每段寫好就先透過 emit 送出。

        on_replace：/retry 的新回覆即將送出、上一段回覆作廢時呼叫一次，平台可藉此收回舊訊息。
        """
        cmd, _, arg = text.partition(" ")
        arg = arg.strip()
        match cmd.lower():
            case "/help" | "help" | "說明":
                return [sys(HELP_TEXT)]
            case "/ping":
                return [sys("pong")]
            case "/list":
                return [sys(self._list_scenarios())]
            case "/play":
                return self.play(chat_id, arg)
            case "/new":
                return self.new_story(chat_id, arg)
            case "/addnpc":
                return [sys(self.add_npc(chat_id, arg))]
            case "/cast" | "/character":
                s = self.stories.active(chat_id)
                # 陣容不顯示秘密，保留懸念
                return [sys(f"《{s.title}》\n{st.render_card(s.card, full=False)}")] if s else [sys(NO_STORY)]
            case "/continue" | "/next":
                return self.chat(CONTINUE, chat_id, emit)
            case "/retry" | "/regen" | "/reroll":
                return self.regenerate(chat_id, emit, on_replace)
            case "/restart":
                return self.restart(chat_id, arg)
            case "/recap":
                s = self.stories.active(chat_id)
                if not s:
                    return [sys(NO_STORY)]
                return [sys(f"《{s.title}》前情提要：\n{s.summary}" if s.summary else "劇情還不長，還沒有前情提要")]
            case "/memory":
                s = self.stories.active(chat_id)
                if not s:
                    return [sys(NO_STORY)]
                items = self.memory.list(chat_id, s.id)
                return [sys("故事記得：\n" + "\n".join(f"- {m}" for m in items) if items else "還沒有記住的事")]
            case "/stories":
                return [sys(self._list_stories(chat_id))]
            case "/switch":
                return [sys(self._switch(chat_id, arg))]
            case "/name":
                return [sys(self._name(chat_id, player, arg))]
        return self.chat(text, chat_id, emit, self.player_name(chat_id, player))

    def new_story(self, chat_id: str, idea: str) -> list[Beat]:
        if not idea:
            return [sys("請在 /new 後面描述想要的故事與角色，例如：\n/new 我是新來的騎士，傲嬌公主和她腹黑的宰相")]
        with self._locks[chat_id]:
            try:
                card = st.create_card(self.llm, idea)
            except Refused:
                return [sys("抱歉，這個設定我沒辦法寫")]
            except Exception:
                log.exception("create card failed")
                return [sys("建立故事失敗，請稍後再試")]
            s = self.stories.create_story(chat_id, card.get("title") or "未命名", card)
            self.stories.add_messages(s.id, Message("assistant", card["opening_scene"]))
        cast = "、".join(st.names(card))
        intro = f"《{s.title}》\n登場角色：{cast}\n你的身分：{card['user_role']}\n\n（/cast 查看角色陣容）"
        return [sys(intro), *st.parse_script(card["opening_scene"], st.names(card))]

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
            s = self.stories.create_story(chat_id, sc.title, card)
            if card["opening_scene"]:
                self.stories.add_messages(s.id, Message("assistant", card["opening_scene"]))
        intro = f"《{sc.title}》開始\n登場角色：{'、'.join(st.names(card))}"
        if sc.user_role:
            intro += f"\n你的身分：{sc.user_role}"
        return [sys(intro), *st.parse_script(card["opening_scene"], st.names(card))]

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
            with self._pending_lock:
                if timer := self._timers.pop((chat_id, old.id), None):
                    timer.cancel()
            # 用故事目前的設定（含 /addnpc 加入的角色）。先建新的再刪舊的，id 不會被重用
            card = old.card
            s = self.stories.create_story(chat_id, old.title, card)
            if card["opening_scene"]:
                self.stories.add_messages(s.id, Message("assistant", card["opening_scene"]))
            self.stories.delete_story(old.id)
        # 排在背景佇列裡：若舊故事還有記憶整理在跑，等它結束才清，不會清完又被寫回去
        self.background.submit(self._forget, chat_id, old.id)
        intro = f"《{s.title}》重新開始，先前的進度已刪除\n登場角色：{'、'.join(st.names(card))}"
        if card.get("user_role"):
            intro += f"\n你的身分：{card['user_role']}"
        return [sys(intro), *st.parse_script(card["opening_scene"], st.names(card))]

    def _forget(self, chat_id: str, story_id: int) -> None:
        try:
            self.memory.forget(chat_id, story_id)
        except Exception:
            log.exception("memory forget failed")

    def icons(self, chat_id: str) -> dict[str, str]:
        """角色名 → 頭像網址；沒有頭像的角色（含旁白）用依名字產生的圖案頭像。"""
        s = self.stories.active(chat_id)
        if not s or not self.public_url.startswith("https://"):
            return {}
        files = {n["name"]: n.get("avatar", "") for n in s.card["cast"]}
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
            if name not in st.names(s.card):
                return f"這個故事沒有「{name}」，目前角色：{'、'.join(st.names(s.card))}"
            filename = f"story{s.id}-{hashlib.sha256(image).hexdigest()[:12]}.png"
            try:
                square_png(image, self.avatar_dir / filename)
            except ImageTooLarge:
                return f"圖片尺寸太大，請縮到 {MAX_PIXELS // 1_000_000} 百萬像素以內（例如 4000×4000）"
            except Exception:
                return "無法讀取這張圖片，請改用 PNG、JPG 或 WebP"
            cast = [{**n, "avatar": filename} if n["name"] == name else n for n in s.card["cast"]]
            self.stories.update_card(s.id, {**s.card, "cast": cast})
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
            except Refused:
                return "抱歉，這個角色我沒辦法寫"
            except Exception:
                log.exception("create npc failed")
                return "建立角色失敗，請稍後再試"
            if npc["name"] in st.names(s.card):
                return f"已經有叫「{npc['name']}」的角色了，換個構想試試"
            self.stories.update_card(s.id, {**s.card, "cast": [*s.card["cast"], npc]})
        return f"新角色加入：{npc['name']}\n{npc['appearance']}\n\n他會在合適的時機登場。"

    def _generate(self, system: str, history: list[Message], names: list[str], emit) -> tuple[str, list[Beat]]:
        """回傳（完整回覆、尚未送出的段落）。"""
        if emit is None or not hasattr(self.llm, "stream"):
            answer = self.llm.chat(system, history)
            return answer, st.parse_script(answer, names)
        for attempt in range(STREAM_ATTEMPTS):
            answer, sent = "", 0
            try:
                for piece in self.llm.stream(system, history):
                    answer += piece
                    # parse_script 會合併同角色的連續段落，所以除了最後一段，其餘都已定稿
                    done = st.parse_script(answer, names)[:-1]
                    if len(done) > sent:
                        emit(done[sent:])
                        sent = len(done)
            except Refused:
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

    def chat(
        self,
        text: str,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        speaker: str | None = None,
    ) -> list[Beat]:
        # 玩家訊息加上署名，NPC 才知道是誰在說話（多人同頻道也分得出來）；存檔也用署名版，歷史前綴保持穩定
        said = f"{speaker}：{text}" if speaker and text != CONTINUE else text
        with self._locks[chat_id]:
            s = self.stories.active(chat_id)
            if not s:
                return [sys(NO_STORY)]
            recent = [m for _, m in self.stories.unsummarized(s, limit=self.keep * 2 + 4)]
            answer, beats = self._produce(s, said, text, recent, emit)
            if answer is None:
                return beats
            user_msg, reply = Message("user", said), Message("assistant", answer)
            self.stories.add_messages(s.id, user_msg, reply)

        # 記憶抽取與摘要都要再呼叫 LLM，放背景執行不拖慢回覆
        self._schedule(chat_id, s.id)
        return beats

    def _produce(self, s, said: str, query: str, recent: list[Message], emit) -> tuple[str | None, list[Beat]]:
        """對玩家的 said 生成回覆。成功回傳（完整回覆、尚未送出的段落）；失敗回傳（None、要給玩家看的說明）。"""
        memories, chapters = self._recall(s, memory_query(query, recent))
        history = [*recent, Message("user", st.with_memories(said, memories, chapters))]
        if history[0].role == "assistant":
            history.insert(0, Message("user", STORY_START))
        system = st.system_prompt(s.card, s.summary)
        history = fit_history(system, history, self.budget)
        try:
            answer, beats = self._generate(system, history, st.names(s.card), emit)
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
        self,
        chat_id: str,
        emit: Callable[[list[Beat]], None] | None = None,
        on_replace: Callable[[], None] | None = None,
    ) -> list[Beat]:
        """重新生成最後一段回覆：玩家那句不變；新回覆成功才取代舊的，失敗時故事裡的舊回覆原樣保留。"""
        with self._locks[chat_id]:
            s = self.stories.active(chat_id)
            if not s:
                return [sys(NO_STORY)]
            rows = self.stories.unsummarized(s, limit=self.keep * 2 + 6)
            if len(rows) < 2 or rows[-1][1].role != "assistant" or rows[-2][1].role != "user":
                return [sys(NO_RETRY)]
            (user_id, user_msg), (reply_id, _) = rows[-2], rows[-1]
            replaced = False

            def replace() -> None:
                nonlocal replaced
                if not replaced:
                    replaced = True
                    if on_replace:
                        on_replace()

            def emit_new(beats: list[Beat]) -> None:
                # 第一段新內容送出前，先讓平台收回舊的那段
                replace()
                emit(beats)

            recent = [m for _, m in rows[:-2]]
            answer, beats = self._produce(s, user_msg.text, user_msg.text, recent, emit_new if emit else None)
            if answer is None:
                if replaced:
                    beats = [*beats, sys("（故事仍停在原本那段回覆，可以再 /retry 一次）")]
                return beats
            replace()
            self.stories.replace_message(reply_id, answer)
            # 舊回覆可能已經整理進長期記憶：這一輪用新內容再整理一次
            self.stories.rewind_memorized(s.id, user_id - 1)

        self._schedule(chat_id, s.id)
        return beats

    def _recall(self, s, query: str) -> tuple[list[str], list[str]]:
        """回傳（相關記憶、相關章節紀錄）；搜尋失敗就當作沒有，不擋對話。"""
        if not query:
            return [], []
        try:
            memories = self.memory.search(s.chat_id, s.id, query, limit=MEMORY_LIMIT)
            # 章節紀錄在舊對話併入前情提要時才產生，還沒摘要過就不用找
            chapters = self.memory.search_chapters(s.chat_id, s.id, query, limit=CHAPTER_LIMIT) if s.summary else []
        except Exception:
            log.exception("memory search failed")
            return [], []
        return memories, chapters

    def catch_up(self) -> None:
        """啟動時補做上次沒整理完的記憶（例如還在等閒置就被重啟、或抽取失敗）。"""
        for chat_id, story_id in self.stories.pending_memory():
            self.background.submit(self._after_turn, chat_id, story_id)

    def _schedule(self, chat_id: str, story_id: int) -> None:
        if self.memory_delay <= 0:
            self.background.submit(self._after_turn, chat_id, story_id)
            return
        key = (chat_id, story_id)
        with self._pending_lock:
            if timer := self._timers.get(key):
                timer.cancel()
            timer = threading.Timer(self.memory_delay, self._flush, args=(key,))
            timer.daemon = True
            self._timers[key] = timer
            timer.start()

    def _flush(self, key: tuple[str, int]) -> None:
        with self._pending_lock:
            self._timers.pop(key, None)
        self.background.submit(self._after_turn, *key)

    def _after_turn(self, chat_id: str, story_id: int) -> None:
        try:
            self._memorize(chat_id, story_id)
        except Exception:
            log.exception("memory add failed")
        try:
            self._maybe_summarize(story_id)
        except Exception:
            log.exception("summarize failed")

    def _memorize(self, chat_id: str, story_id: int) -> None:
        """把還沒進長期記憶的對話分批交給記憶層；成功才推進進度，失敗的留到下一輪或重啟後再補。"""
        while batch := self.stories.unmemorized(story_id, MEMORY_BATCH):
            self.memory.add(chat_id, story_id, [m for _, m in batch])
            self.stories.update_memorized(story_id, batch[-1][0])

    def _maybe_summarize(self, story_id: int) -> None:
        s = self.stories.get(story_id)
        if not s:
            # 排進佇列之後故事被刪了（/restart）
            return
        n = self.stories.count_unsummarized(s)
        msgs = self.stories.unsummarized(s, limit=n)
        retain = self.keep
        if self.budget is not None:
            # context 有限時依字數判斷：近期原文超過可用空間的 6 成就摘要，只留約 3 成
            room = self.budget - estimate_tokens(st.system_prompt(s.card, s.summary))
            total = sum(estimate_tokens(m.text) for _, m in msgs)
            if n <= self.keep * 2 and total <= room * 0.6:
                return
            retain, size = 0, 0
            for _, m in reversed(msgs):
                size += estimate_tokens(m.text)
                if retain >= self.keep or size > room * 0.3:
                    break
                retain += 1
        elif n <= self.keep * 2:
            return
        old = msgs[: n - retain]
        if not old:
            return
        summary = st.summarize(self.llm, s.summary, [m for _, m in old])
        if not summary:
            return
        self.stories.update_summary(story_id, summary, old[-1][0])
        # 提要會被反覆重壓；同一段原文另存一則章節紀錄，之後依相關度取回
        try:
            if chapter := st.chapter(self.llm, [m for _, m in old]).strip():
                self.memory.add_chapter(s.chat_id, story_id, chapter)
        except Exception:
            log.exception("chapter failed")

    def _list_stories(self, chat_id: str) -> str:
        stories = self.stories.list(chat_id)
        if not stories:
            return NO_STORY
        active = self.stories.active(chat_id)
        lines = [
            f"{'▶' if active and s.id == active.id else '　'}{i}. 《{s.title}》{'、'.join(st.names(s.card))}"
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
