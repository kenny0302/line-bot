"""同一個聊天的話依收到的順序一個一個做。"""

import asyncio
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

# 同時最多做幾件事：每個聊天一句話，加上製作中的圖片、語音與影片
WORKERS = 32

type Leave = Callable[[], None]


class TurnQueue:
    """排隊的話不佔執行緒：一個聊天排得再長，也不會卡住別的聊天或 /undo。正在做的（含讓出位置之後）才佔一條。

    只能在 event loop 裡使用。
    """

    def __init__(self):
        # 不用 asyncio 預設的執行緒：查 DNS 也靠它們，佔滿時連已經寫好的段落都送不出去
        self._threads = ThreadPoolExecutor(WORKERS, thread_name_prefix="bot")
        self._lines: defaultdict[str, deque[asyncio.Event]] = defaultdict(deque)

    @contextmanager
    def enter[T](self, chat_id: str, waits: bool = True) -> Iterator[Callable[[Callable[[Leave], T]], Awaitable[T]]]:
        """進來就排好位置，離開時讓下一個開始。waits 為 False 時不排隊。

        得到的 run(work) 等輪到之後在執行緒裡執行 work(leave)；work 可以先呼叫 leave 讓出位置，再做剩下的事。
        """
        line, reached = self._lines[chat_id], asyncio.Event()
        if waits:
            line.append(reached)
            line[0].set()
        else:
            reached.set()

        def leave() -> None:
            if reached in line:
                line.remove(reached)
                if line:
                    line[0].set()

        async def run(work: Callable[[Leave], T]) -> T:
            await reached.wait()
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(self._threads, work, lambda: loop.call_soon_threadsafe(leave))

        try:
            yield run
        finally:
            leave()
