"""測試共用的替身：依序執行的佇列、手動觸發的計時器、組好 Chronicler 的 Bot。"""

from concurrent.futures import Future

from line_bot.bot import Bot
from line_bot.chronicle import Chronicler
from line_bot.memory import NullMemory


class SerialExecutor:
    """在呼叫端的執行緒上依序執行，和正式環境的單一 worker 一樣：
    工作執行中又送進來的工作會排在後面，等目前的做完才跑。"""

    def __init__(self):
        self.pending = []
        self.running = False

    def submit(self, fn, *args):
        self.pending.append((fn, args))
        if not self.running:
            self.running = True
            try:
                while self.pending:
                    fn, args = self.pending.pop(0)
                    fn(*args)
            finally:
                self.running = False
        return Future()


class DeferredExecutor:
    """先排著，run() 時才依序執行，用來模擬背景佇列還沒輪到。"""

    def __init__(self):
        self.pending = []

    def submit(self, fn, *args):
        self.pending.append((fn, args))
        return Future()

    def run(self):
        while self.pending:
            fn, args = self.pending.pop(0)
            fn(*args)


class ManualTimers:
    """取代 threading.Timer：不會自己觸發，fire() 時才執行還沒取消的。"""

    def __init__(self):
        self.started: list["ManualTimers.Timer"] = []

    class Timer:
        def __init__(self, interval, fn, args=()):
            self.fn, self.args = fn, args
            self.cancelled = False
            self.daemon = False

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    def __call__(self, interval, fn, args=()):
        timer = self.Timer(interval, fn, args)
        self.started.append(timer)
        return timer

    @property
    def live(self):
        return [t for t in self.started if not t.cancelled]

    def fire(self):
        for timer in self.live:
            timer.cancel()
            timer.fn(*timer.args)


def make_bot(llm, stories, memory=None, *, history_turns=10, delay=0, executor=None, timer=None, **kw) -> Bot:
    memory = memory or NullMemory()
    chronicler = Chronicler(
        llm,
        stories,
        memory,
        history_turns=history_turns,
        delay=delay,
        executor=executor or SerialExecutor(),
        **({"timer": timer} if timer else {}),
    )
    return Bot(llm, stories, memory, chronicler, **kw)
