"""一輪對話的取消：玩家收回訊息時，等待中或生成中的那一輪要能立刻停下來。"""

import threading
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
