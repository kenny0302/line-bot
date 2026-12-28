"""一輪結束後的背景整理：長期記憶、前情提要、章節紀錄。"""

import logging
import threading
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor

from . import records
from .llm import Message, Provider, Refused
from .memory import LongTermMemory
from .store import Story, StoryStore
from .window import ContextWindow

log = logging.getLogger(__name__)

# 一次交給記憶抽取的訊息數（三輪左右），補做積壓時不會超出模型的 context
MEMORY_BATCH = 6
# 抽取時一併附上的前文（一輪），用來看懂代名詞；以及附上的相關舊記憶數，用來避免重複
MEMORY_LEAD_IN = 2
MEMORY_KNOWN = 10
# 同一段對話的抽取結果連續這麼多次不合格就跳過，不讓它擋住後面的對話
MEMORY_ATTEMPTS = 3
# 章節紀錄寫失敗時的總嘗試次數；前情提要存檔後就不會再回頭補這一段
CHAPTER_ATTEMPTS = 2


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
        window: ContextWindow,
        extractor: Provider | None = None,
        delay: float = 0,
        executor: Executor | None = None,
        timer: Callable[..., threading.Timer] = threading.Timer,
    ):
        self.llm = llm
        self.stories = stories
        self.memory = memory
        self.window = window
        # 抽取長期記憶用的模型；None 表示沒有開長期記憶
        self.extractor = extractor
        # 抽取不合格的次數：（故事、這批第一則訊息的 id）→ 次數
        self._invalid: dict[tuple[int, int], int] = {}
        # >0 時等聊天室閒置這麼多秒才整理，避免與下一輪對話搶並行額度
        self.delay = delay
        # 單一 worker：佇列順序就是執行順序
        self._queue = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="chronicler")
        self._timer = timer
        self._timers: dict[tuple[str, int], threading.Timer] = {}
        self._lock = threading.Lock()

    def turn_finished(self, chat_id: str, story_id: int) -> None:
        """這個故事剛多了一輪對話；閒置 delay 秒後整理。對話快放不下時，前情提要不等閒置。"""
        key = (chat_id, story_id)
        if self.delay <= 0:
            self._queue.submit(self._after_turn, *key)
            return
        # 連續聊天會一直重設計時器；等到閒置才做，舊對話會先被擠出 context
        s = self.stories.get(story_id)
        if s and self.window.to_fold(s, self.stories.unsummarized(story_id)):
            self._queue.submit(self._summarize, story_id)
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

    def turn_undone(self, chat_id: str, story_id: int, from_message_id: int) -> None:
        """from_message_id 起的對話被收回了（/undo）：從它們抽出的長期記憶也刪除。"""
        # 排在佇列裡：正在抽取這一輪的話，先等它存完才刪得到
        self._queue.submit(self._retract, chat_id, story_id, from_message_id)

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

    def _retract(self, chat_id: str, story_id: int, from_message_id: int) -> None:
        try:
            first = self.memory.retract(chat_id, story_id, from_message_id)
            if first is not None:
                # 同一批裡還有沒被收回的對話，下次整理時重新抽取
                self.stories.rewind_memorized(story_id, first - 1)
        except Exception:
            log.exception("memory retract failed")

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
        self._summarize(story_id)

    def _summarize(self, story_id: int) -> None:
        try:
            self._fold(story_id)
        except Exception:
            log.exception("summarize failed")

    def _memorize(self, chat_id: str, story_id: int) -> None:
        """把還沒進長期記憶的對話分批抽成事實存起來；成功才推進進度，失敗的留到下一輪或重啟後再補。"""
        while (s := self.stories.get(story_id)) and (batch := self.stories.unmemorized(story_id, MEMORY_BATCH)):
            if self.extractor and (facts := self._extract(s, batch)):
                self.memory.add(chat_id, story_id, facts, (batch[0][0], batch[-1][0]))
            self.stories.update_memorized(story_id, batch[-1][0])

    def _extract(self, s: Story, batch: list[tuple[int, Message]]) -> list[str]:
        first, msgs = batch[0][0], [m for _, m in batch]
        known = self.memory.search(s.chat_id, s.id, records.transcript(msgs), limit=MEMORY_KNOWN)
        before = self.stories.before(s.id, first, MEMORY_LEAD_IN)
        key = (s.id, first)
        try:
            facts = records.extract_facts(self.extractor, s.card, known, before, msgs)
        except Refused:
            # 同一段再送也是拒答
            log.warning("story %s：模型拒絕抽取第 %d 則起的對話，這段不進長期記憶", s.id, first)
            facts = []
        except ValueError:
            self._invalid[key] = self._invalid.get(key, 0) + 1
            if self._invalid[key] < MEMORY_ATTEMPTS:
                raise
            log.exception("story %s：第 %d 則起的對話抽取 %d 次都不合格，跳過", s.id, first, MEMORY_ATTEMPTS)
            facts = []
        self._invalid.pop(key, None)
        return facts

    def _fold(self, story_id: int) -> None:
        """把放不下的舊對話併入前情提要，直到 ContextWindow 說不必再併。"""
        # 故事可能在排進佇列之後被刪了（/restart）
        while s := self.stories.get(story_id):
            old = self.window.to_fold(s, self.stories.unsummarized(story_id))
            if not old:
                return
            msgs = [m for _, m in old]
            summary = records.summarize(self.llm, s.card, s.summary, msgs)
            if not summary:
                return
            if self.stories.unsummarized(story_id)[: len(old)] != old:
                # 摘要期間這段對話被收回了，用剩下的重做
                continue
            self.stories.update_summary(story_id, summary, old[-1][0])
            # 提要會被反覆重壓；同一段原文另存一則章節紀錄，之後依相關度取回
            self._file_chapter(s, msgs)

    def _file_chapter(self, s: Story, msgs: list[Message]) -> None:
        for _ in range(CHAPTER_ATTEMPTS):
            try:
                if chapter := records.chapter(self.llm, s.card, msgs).strip():
                    self.memory.add_chapter(s.chat_id, s.id, chapter)
                    return
            except Exception:
                log.exception("chapter failed")
