"""同一個聊天的話依收到的順序一個一個做。"""

import asyncio
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

# 同時最多做幾件事（每個聊天一次一句）
WORKERS = 32
# 同時最多製作幾件圖片、語音與影片。同一支影片重複下指令時，等它拍完的也各佔一個，所以不能太少
MAKERS = 32
# 同時轉幾段語音：一段約一秒，和製作分開，影片做得再多也不會讓玩家的語音等著
LISTENERS = 4


class TurnQueue:
    """排隊的話不佔執行緒：一個聊天排得再長，也不會卡住別的聊天或 /undo。只能在 event loop 裡使用。"""

    def __init__(self):
        # 不用 asyncio 預設的執行緒：查 DNS 也靠它們，佔滿時連已經寫好的段落都送不出去
        self._threads = ThreadPoolExecutor(WORKERS, thread_name_prefix="bot")
        # 一件要做幾十秒到幾分鐘：分開算，做得再多也不會佔掉對話的執行緒
        self._makers = ThreadPoolExecutor(MAKERS, thread_name_prefix="maker")
        self._listeners = ThreadPoolExecutor(LISTENERS, thread_name_prefix="listener")
        self._lines: defaultdict[str, deque[asyncio.Event]] = defaultdict(deque)

    @contextmanager
    def enter[T](self, chat_id: str, waits: bool = True) -> Iterator[Callable[[Callable[[], T]], Awaitable[T]]]:
        """進來就排好位置；得到的 run(work) 等輪到之後在執行緒裡執行 work，做完讓下一個開始。waits 為 False 時不排隊。"""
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

        async def run(work: Callable[[], T]) -> T:
            await reached.wait()
            try:
                return await asyncio.get_running_loop().run_in_executor(self._threads, work)
            finally:
                leave()

        try:
            yield run
        finally:
            leave()

    async def make[T](self, work: Callable[[], T]) -> T:
        """執行要做很久的 work，不佔任何聊天的順序；同時做的太多時等前面的做完。"""
        return await asyncio.get_running_loop().run_in_executor(self._makers, work)

    async def listen[T](self, work: Callable[[], T]) -> T:
        """執行語音轉文字，不佔任何聊天的順序。"""
        return await asyncio.get_running_loop().run_in_executor(self._listeners, work)
