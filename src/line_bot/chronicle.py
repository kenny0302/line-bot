import logging
import threading
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor

from . import story as st
from .llm import Provider
from .memory import LongTermMemory
from .store import StoryStore

log = logging.getLogger(__name__)

# 一次交給記憶抽取的訊息數（三輪左右），補做積壓時不會超出模型的 context
MEMORY_BATCH = 6
# 前情提要至少留下最後一輪（玩家一句、回覆一段）的原文，/retry 改寫它時不會碰到提要與章節紀錄
LAST_TURN = 2


def estimate_tokens(text: str) -> int:
    """保守估計：中文約 1 字 1 token，英文會高估，寧可少送也不要超出 context。"""
    return len(text)


def context_budget(llm: Provider) -> int | None:
    """system + 歷史可用的 token 數；有 context 上限的模型（例如 12K）要預留輸出空間。"""
    max_context = getattr(llm, "max_context", None)
    return max_context - getattr(llm, "max_tokens", 2048) - 512 if max_context else None


class Chronicler:
    """一輪對話結束後，在背景把它整理進長期記憶、前情提要與章節紀錄。

    所有整理工作與兩個進度（memorized_upto、summarized_upto）的改寫都在同一條佇列上依序執行，
    所以倒回進度、刪除故事不會和進行中的整理互相覆蓋。
    """

    def __init__(
        self,
        llm: Provider,
        stories: StoryStore,
        memory: LongTermMemory,
        history_turns: int = 10,
        delay: float = 0,
        executor: Executor | None = None,
        timer: Callable[..., threading.Timer] = threading.Timer,
    ):
        self.llm = llm
        self.stories = stories
        self.memory = memory
        # 近期原文保留則數；超過兩倍時把較舊的部分併入前情提要
        self.keep = history_turns * 2
        self.budget = context_budget(llm)
        # >0 時等聊天室閒置這麼多秒才整理，避免與下一輪對話搶並行額度
        self.delay = delay
        # 單一 worker：佇列順序就是執行順序
        self._queue = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="chronicler")
        self._timer = timer
        self._timers: dict[tuple[str, int], threading.Timer] = {}
        self._lock = threading.Lock()

    def turn_finished(self, chat_id: str, story_id: int) -> None:
        """這個故事剛多了一輪對話；閒置 delay 秒後整理。"""
        key = (chat_id, story_id)
        if self.delay <= 0:
            self._queue.submit(self._after_turn, *key)
            return
        with self._lock:
            if timer := self._timers.get(key):
                timer.cancel()
            timer = self._timer(self.delay, self._flush, args=(key,))
            timer.daemon = True
            self._timers[key] = timer
            timer.start()

    def reply_replaced(self, chat_id: str, story_id: int, from_message_id: int) -> None:
        """from_message_id 起的對話被改寫了（/retry）：這段重新整理進長期記憶。"""
        self._queue.submit(self._rewind, story_id, from_message_id - 1)
        self.turn_finished(chat_id, story_id)

    def forget(self, chat_id: str, story_id: int) -> None:
        """故事被刪除：取消等待中的整理，並清掉它的長期記憶。"""
        with self._lock:
            if timer := self._timers.pop((chat_id, story_id), None):
                timer.cancel()
        # 排在佇列裡：已經排進去的整理先跑完才清，不會清完又被寫回去
        self._queue.submit(self._forget, chat_id, story_id)

    def catch_up(self) -> None:
        """啟動時補做上次沒整理完的記憶（例如還在等閒置就被重啟、或抽取失敗）。"""
        for chat_id, story_id in self.stories.pending_memory():
            self._queue.submit(self._after_turn, chat_id, story_id)

    def _flush(self, key: tuple[str, int]) -> None:
        with self._lock:
            self._timers.pop(key, None)
        self._queue.submit(self._after_turn, *key)

    def _rewind(self, story_id: int, upto: int) -> None:
        try:
            self.stories.rewind_memorized(story_id, upto)
        except Exception:
            log.exception("memory rewind failed")

    def _forget(self, chat_id: str, story_id: int) -> None:
        try:
            self.memory.forget(chat_id, story_id)
        except Exception:
            log.exception("memory forget failed")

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
        # 一次讀完：先數再讀的話，中間多一輪會讓 limit 切掉最舊的訊息，它們就永遠不會被摘要
        msgs = self.stories.unsummarized(story_id)
        n = len(msgs)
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
        old = msgs[: n - max(retain, LAST_TURN)]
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
