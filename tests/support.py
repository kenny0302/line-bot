"""測試共用的替身：依序執行的佇列、手動觸發的計時器、會在第 N 次失敗的平台呼叫、組好 Chronicler 的 Bot。"""

from concurrent.futures import Future

from line_bot import records
from line_bot.bot import Bot, Player
from line_bot.card import Card
from line_bot.chronicle import Chronicler
from line_bot.memory import NullMemory
from line_bot.window import ContextWindow

KENNY = Player("1", "kenny")
CARD = Card.from_dict({
    "title": "王城", "world": "", "user_role": "", "cast": [{"name": "公主", "description": "傲嬌"}], "opening_scene": "",
})


class Streams:
    """只寫了 chat 的模型替身用：stream 把整段一次給完。"""

    def stream(self, system, history):
        yield self.chat(system, history)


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
        self.started: list[ManualTimers.Timer] = []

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


def fail_on(call, n, error=None, when=None):
    """包住平台的非同步呼叫（送出、API），讓符合 when 的第 n 次呼叫丟出 error，其他照常。
    用來測「送到一半失敗」：已送出的要能收回，這輪不能重跑。"""
    count = 0

    async def wrapped(*args, **kwargs):
        nonlocal count
        if when is None or when(*args, **kwargs):
            count += 1
            if count == n:
                raise error or ConnectionError("send failed")
        return await call(*args, **kwargs)

    return wrapped


class EchoFacts:
    """抽取事實的模型替身：把「新劇情」裡的每一則原樣當成一條事實。"""

    def __init__(self):
        self.prompts: list[str] = []

    def structured(self, system, prompt, schema):
        assert schema is records.FACTS_SCHEMA
        self.prompts.append(prompt)
        return {"facts": prompt.split("<新劇情>\n")[1].split("\n</新劇情>")[0].split("\n\n")}


def make_bot(
    llm, stories, memory=None, *, history_turns=10, delay=0, executor=None, timer=None, extractor=None, **kw
) -> Bot:
    """給了 memory 就會抽取事實，預設用 EchoFacts。"""
    extractor = extractor or (EchoFacts() if memory else None)
    memory = memory or NullMemory()
    # 測試用的模型多半不限 context，沒寫就當作不限
    window = ContextWindow(history_turns, getattr(llm, "input_budget", None))
    chronicler = Chronicler(
        llm,
        stories,
        memory,
        window,
        extractor,
        delay=delay,
        executor=executor or SerialExecutor(),
        **({"timer": timer} if timer else {}),
    )
    return Bot(llm, stories, memory, chronicler, window, **kw)
