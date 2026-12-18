"""一輪對話的取消：玩家收回訊息時，等待中或生成中的那一輪要能立刻停下來。"""

import threading
from collections import defaultdict
from collections.abc import Iterable, Iterator
from queue import SimpleQueue


class Cancelled(Exception):
    """這一輪被玩家收回了。"""


class Turn:
    """玩家的一句話，從送出到有結果為止。結果確定（settle）之前都可以取消，兩者只會有一個成功。"""

    def __init__(self, id: int | None = None):
        # 存檔後是玩家那句話的訊息 id；沒有存檔（失敗、取消）就是 None
        self.id = id
        self.cancelled = False
        self._settled = False
        self._lock = threading.Lock()
        self._inbox: SimpleQueue | None = None

    def cancel(self) -> bool:
        """取消這一輪；已經有結果時回傳 False。"""
        with self._lock:
            if self._settled:
                return False
            self.cancelled = True
            if self._inbox:
                self._inbox.put(Cancelled())
            return True

    def settle(self) -> bool:
        """結果確定，之後不能再取消；已經被取消時回傳 False。"""
        with self._lock:
            self._settled = not self.cancelled
            return self._settled

    def read(self, pieces: Iterable[str]) -> Iterator[str]:
        """逐段讀出 pieces；取消時立刻丟出 Cancelled，不等下一段。

        模型思考或排隊時可能幾十秒沒有任何輸出，所以在另一個執行緒讀；
        不再需要時，那個執行緒讀到下一段就關閉串流，釋放連線與並行名額。
        """
        inbox: SimpleQueue = SimpleQueue()
        abandoned = threading.Event()
        end = object()

        def pump() -> None:
            try:
                for piece in pieces:
                    if abandoned.is_set():
                        break
                    inbox.put(piece)
                inbox.put(end)
            except Exception as e:
                inbox.put(e)
            finally:
                if close := getattr(pieces, "close", None):
                    close()

        with self._lock:
            if self.cancelled:
                raise Cancelled()
            self._inbox = inbox
        threading.Thread(target=pump, name="llm-stream", daemon=True).start()
        try:
            while (item := inbox.get()) is not end:
                if isinstance(item, Exception):
                    raise item
                # 取消前已經排進來的段落不再送出
                if self.cancelled:
                    raise Cancelled()
                yield item
        finally:
            abandoned.set()


class Turns:
    """每個聊天空間還沒有結果的各輪（舊到新），以及最近一句沒有得到回覆的話。

    登記、中斷、放棄都在這裡：/undo 據此決定中斷哪一句。由 Bot 擁有；Bot 以外只透過 Job 關閉。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._open: defaultdict[str, list[Turn]] = defaultdict(list)
        self._failed: dict[str, Turn] = {}

    def open(self, chat_id: str, turn: Turn) -> None:
        """登記一句等待中的話；已經登記過就不動。"""
        with self._lock:
            if turn not in self._open[chat_id]:
                self._open[chat_id].append(turn)

    def close(self, chat_id: str, turn: Turn) -> None:
        """這句話做完了，或沒有輪到就放棄了；沒有登記過也可以呼叫。"""
        with self._lock:
            if turn in self._open[chat_id]:
                self._open[chat_id].remove(turn)

    def waiting(self, chat_id: str) -> list[Turn]:
        """還能中斷的各輪，舊到新。"""
        with self._lock:
            return [t for t in self._open[chat_id] if not t.cancelled]

    def interrupt(self, chat_id: str, turn: Turn | None = None) -> bool:
        """中斷 turn，沒有指定就中斷最近的一句；有中斷到時回傳 True。

        turn 已經有結果但正在重新生成（/retry）時，中斷重新生成的那一輪，但回傳 False：還要從故事刪除。
        """
        waiting = self.waiting(chat_id)
        if turn is None:
            return bool(waiting) and waiting[-1].cancel()
        if turn.cancel():
            return True
        if turn.id is not None:
            for t in waiting:
                if t.id == turn.id:
                    t.cancel()
        return False

    def failed(self, chat_id: str, turn: Turn) -> None:
        """turn 沒有得到回覆，故事裡沒有它：下一次 /undo 收回的是它。"""
        with self._lock:
            self._failed[chat_id] = turn

    def answered(self, chat_id: str) -> None:
        with self._lock:
            self._failed.pop(chat_id, None)

    def take_failed(self, chat_id: str, turn: Turn | None = None) -> Turn | None:
        """要收回的是那句沒有得到回覆的話（沒有指定 turn 就是最近的）時，取出它。"""
        with self._lock:
            failed = self._failed.get(chat_id)
            if failed and turn in (None, failed):
                return self._failed.pop(chat_id)
            return None
