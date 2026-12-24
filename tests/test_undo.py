"""/undo 與刪除訊息：收回最近的一輪，或中斷還在生成的那一輪。"""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from support import CARD, DeferredExecutor, make_bot
from test_session import Numbered, Screen

from line_bot.bot import NO_UNDO, Kind, Player
from line_bot.memory import NullMemory
from line_bot.session import ChannelSession
from line_bot.store import StoryStore

KENNY = Player("1", "kenny")


class Hanging(Numbered):
    """第 hang 次生成送出第一段後就卡住，直到 release。"""

    def __init__(self, hang=1, first=True):
        self.hang, self.first, self.ticks = hang, first, 0
        self.stuck, self.release, self.closed = threading.Event(), threading.Event(), threading.Event()

    def stream(self, system, history):
        self.n += 1
        if self.n != self.hang:
            yield f"[旁白] {self.n}上\n[公主] {self.n}下"
            return
        try:
            if self.first:
                yield "[旁白] 半截\n[公主] 「還，"
            self.stuck.set()
            self.release.wait(5)
            for _ in range(1000):
                self.ticks += 1
                yield ""
        finally:
            self.closed.set()


class SourcedMemory(NullMemory):
    def __init__(self):
        self.facts: list[tuple[str, tuple[int, int]]] = []

    def add(self, chat_id, story_id, facts, source):
        self.facts += [(f, source) for f in facts]

    def retract(self, chat_id, story_id, from_message_id):
        gone = [s for _, s in self.facts if s[1] >= from_message_id]
        self.facts = [f for f in self.facts if f[1][1] < from_message_id]
        return min((s[0] for s in gone), default=None)


def make(tmp_path, llm=None, **kw):
    bot = make_bot(llm or Numbered(), StoryStore(tmp_path / "s.db"), **kw)
    bot.stories.start("c", CARD)
    return bot


def saved(bot):
    return [m.text for _, m in bot.stories.active_with_recent("c")[1]]


def in_thread(fn):
    """在另一個執行緒跑 fn，回傳等待結果的函式。"""
    out = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()

    def result():
        t.join(5)
        assert out, "還沒有結束"
        return out[0]

    return result


# --- 故事 ---


def test_undo_goes_back_one_turn_at_a_time(tmp_path):
    bot = make(tmp_path)
    bot.respond("早安", "c")
    bot.respond("走吧", "c")
    assert bot.respond("/undo", "c").kind is Kind.UNDONE
    assert saved(bot) == ["早安", "[旁白] 1上\n[公主] 1下"]
    assert bot.respond("/undo", "c").kind is Kind.UNDONE
    assert saved(bot) == []
    assert bot.respond("/undo", "c").beats[0].text == NO_UNDO


def test_the_model_no_longer_sees_an_undone_turn(tmp_path):
    seen = []

    class Recording(Numbered):
        def stream(self, system, history):
            seen.append([m.text for m in history])
            yield "[公主] 好"

    llm = Recording()
    bot = make(tmp_path, llm)
    bot.respond("說錯話", "c")
    bot.respond("/undo", "c")
    bot.respond("早安", "c")
    assert not any("說錯話" in text for text in seen[-1])


def test_undo_stops_a_reply_the_model_has_not_started(tmp_path):
    llm = Hanging(first=False)
    bot = make(tmp_path, llm)
    turn = in_thread(lambda: bot.respond("早安", "c", emit=lambda beats: None))
    assert llm.stuck.wait(5)
    assert "已中斷" in bot.respond("/undo", "c").beats[0].text
    # 模型還卡著，這一輪就已經結束
    assert turn().kind is Kind.CANCELLED and not llm.closed.is_set()
    assert saved(bot) == []
    # 下一段到了就關掉串流，釋放連線與並行名額
    llm.release.set()
    assert llm.closed.wait(5) and llm.ticks == 1
    assert bot.respond("再來", "c", emit=lambda beats: None).kind is Kind.STORY


def test_undo_takes_back_the_message_that_is_still_queued_first(tmp_path):
    llm = Hanging()
    bot = make(tmp_path, llm)
    first = in_thread(lambda: bot.respond("第一句", "c", emit=lambda beats: None))
    assert llm.stuck.wait(5)
    second = in_thread(lambda: bot.respond("第二句", "c", emit=lambda beats: None))
    while len(bot.turns.waiting("c")) < 2:
        time.sleep(0.01)
    bot.respond("/undo", "c")
    assert len(bot.turns.waiting("c")) == 1
    bot.respond("/undo", "c")
    assert first().kind is second().kind is Kind.CANCELLED and llm.n == 1
    assert saved(bot) == []


def test_undo_during_retry_keeps_the_old_reply(tmp_path):
    llm = Hanging(hang=2)
    bot = make(tmp_path, llm)
    bot.respond("早安", "c", emit=lambda beats: None)
    before = saved(bot)
    retry = in_thread(lambda: bot.respond("/retry", "c", emit=lambda beats: None))
    assert llm.stuck.wait(5)
    bot.respond("/undo", "c")
    assert retry().kind is Kind.CANCELLED and saved(bot) == before


def test_undo_after_a_failed_message_does_not_touch_the_turn_before_it(tmp_path):
    bot = make(tmp_path)
    bot.respond("早安", "c", emit=lambda beats: None)
    before, works = saved(bot), bot.replies.llm

    def broken(system, history):
        raise RuntimeError("upstream down")

    bot.replies.llm = SimpleNamespace(stream=broken)
    assert bot.respond("走吧", "c", emit=lambda beats: None).kind is Kind.FAILED
    assert bot.respond("/undo", "c").kind is Kind.UNDONE and saved(bot) == before
    # 失敗的那句收回後，下一次才輪到上一輪
    assert bot.respond("/undo", "c").kind is Kind.UNDONE and saved(bot) == []

    # 失敗之後又成功了，就不再記得失敗的那句
    bot.respond("走吧", "c", emit=lambda beats: None)
    bot.replies.llm = works
    bot.respond("早安", "c", emit=lambda beats: None)
    bot.respond("/undo", "c")
    assert saved(bot) == []


# --- 背景整理 ---


def test_facts_from_an_undone_turn_are_forgotten_and_the_rest_relearned(tmp_path):
    memory, queue = SourcedMemory(), DeferredExecutor()
    bot = make(tmp_path, memory=memory, executor=queue)
    bot.respond("早安", "c")
    bot.respond("說錯話", "c")
    queue.run()  # 兩輪在同一批抽取
    assert any("說錯話" in f for f, _ in memory.facts)

    bot.respond("/undo", "c")
    queue.run()
    assert memory.facts == []
    bot.respond("走吧", "c")
    queue.run()
    learned = " ".join(f for f, _ in memory.facts)
    assert "早安" in learned and "走吧" in learned and "說錯話" not in learned


def test_undo_while_its_facts_are_being_extracted(tmp_path):
    class Slow(SourcedMemory):
        def add(self, chat_id, story_id, facts, source):
            super().add(chat_id, story_id, facts, source)
            if len(self.facts) <= 2:
                bot.respond("/undo", "c")

    memory = Slow()
    bot = make(tmp_path, memory=memory)
    bot.respond("說錯話", "c")
    assert memory.facts == [] and saved(bot) == []


def test_message_ids_are_never_reused(tmp_path):
    """沿用舊 id 的話，進度已經越過它，新的那輪永遠不會整理。"""
    store = StoryStore(tmp_path / "s.db")
    s = store.start("c", CARD)
    first = store.record_turn(s.id, "a", "b")
    store.update_memorized(s.id, first + 1)
    store.delete_from(s.id, first)
    second = store.record_turn(s.id, "c", "d")
    assert second > first + 1
    store.delete_from(s.id, second)
    # 重新啟動後也一樣
    again = StoryStore(tmp_path / "s.db")
    again.record_turn(s.id, "e", "f")
    assert [m.text for _, m in again.unmemorized(s.id, 10)] == ["e", "f"]


def test_summary_is_redone_when_its_turns_were_undone_meanwhile(tmp_path):
    prompts = []

    class Summarizer(Numbered):
        def chat(self, system, history):
            prompts.append(history[-1].text)
            if len(prompts) == 1:
                for _ in range(4):
                    bot.undo("c")
            return "提要"

    bot = make(tmp_path, Summarizer(), history_turns=1, executor=DeferredExecutor())
    for i in range(5):
        bot.respond(f"第{i}句", "c", emit=lambda beats: None)
    bot.chronicler._fold(bot.stories.active("c").id)
    assert "第3句" in prompts[0]
    assert bot.stories.active("c").summary == "" and saved(bot)[0] == "第0句"


# --- 畫面 ---


class Table:
    """一個畫面加上它的 session；玩家的話也顯示在畫面上。"""

    def __init__(self, bot):
        self.bot, self.screen = bot, Screen()
        self.session = ChannelSession(bot, self.screen)

    async def say(self, text):
        ref = await self.screen.post(text)
        await self.session.handle(None, text, KENNY, ref)
        return ref

    async def delete(self, ref):
        del self.screen.shown[ref]
        await self.session.said_deleted(None, ref)

    @property
    def shown(self):
        return list(self.screen.shown.values())


@pytest.fixture
def table(tmp_path):
    return Table(make(tmp_path))


def test_undo_takes_back_both_sides(table):
    async def run():
        await table.say("早安")
        await table.say("走吧")
        await table.say("/undo")

    asyncio.run(run())
    assert table.shown == ["早安", "1上", "1下", "/undo", "（已收回上一輪，故事回到那句話之前）"]


def test_undo_after_retry_takes_back_the_original_message_too(table):
    async def run():
        await table.say("早安")
        await table.say("/retry")
        await table.say("/undo")

    asyncio.run(run())
    assert table.shown[:2] == ["/retry", "/undo"] and len(table.shown) == 3


def test_deleting_the_last_message_takes_back_its_reply_silently(table):
    async def run():
        await table.say("早安")
        last = await table.say("走吧")
        await table.delete(last)

    asyncio.run(run())
    assert table.shown == ["早安", "1上", "1下"] and len(saved(table.bot)) == 2


def test_deleting_an_older_message_or_a_command_changes_nothing(table):
    async def run():
        first = await table.say("早安")
        await table.say("走吧")
        retry = await table.say("/retry")
        before = len(table.shown)
        await table.delete(first)
        await table.delete(retry)
        assert len(table.shown) == before - 2

    asyncio.run(run())
    assert len(saved(table.bot)) == 4


class Casting(Numbered):
    """/addnpc 卡住，直到 release。"""

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()

    def structured(self, system, prompt, schema):
        self.started.set()
        self.release.wait(5)
        return {"name": "宰相"}


def after_casting(table, *then):
    """早安 → /addnpc 做到一半時依序執行 then → 全部做完。"""
    llm = table.bot.replies.llm

    async def run():
        said = await table.say("早安")
        tasks = [asyncio.create_task(table.say("/addnpc 宰相"))]
        while not llm.started.is_set():
            await asyncio.sleep(0.01)
        for step in then:
            tasks.append(asyncio.create_task(step(said)))
            await asyncio.sleep(0.03)
        llm.release.set()
        await asyncio.gather(*tasks)

    asyncio.run(run())
    return saved(table.bot)


def test_undo_that_has_to_wait_leaves_later_messages_alone(tmp_path):
    table = Table(make(tmp_path, Casting()))
    assert after_casting(table, lambda _: table.say("/undo"), lambda _: table.say("走吧")) == ["kenny：走吧", "[旁白] 2上\n[公主] 2下"]


def test_message_deleted_after_a_later_one_was_sent_is_no_longer_the_last(tmp_path):
    table = Table(make(tmp_path, Casting()))
    assert len(after_casting(table, lambda _: table.say("走吧"), table.delete)) == 4


@pytest.mark.parametrize("command", ["/retry", "/continue"])
def test_undo_takes_back_a_waiting_command_before_the_reply_being_written(tmp_path, command):
    llm = Hanging()
    table = Table(make(tmp_path, llm))

    async def run():
        first = asyncio.create_task(table.say("早安"))
        while not llm.stuck.is_set():
            await asyncio.sleep(0.01)
        waiting = asyncio.create_task(table.say(command))
        await asyncio.sleep(0.03)
        await table.say("/undo")
        llm.release.set()
        await asyncio.gather(first, waiting)

    asyncio.run(run())
    assert [text.split("：")[-1] for text in saved(table.bot)[::2]] == ["早安"] and command not in table.shown


@pytest.mark.parametrize("by_deleting", [False, True])
def test_interrupting_takes_back_the_half_written_reply(tmp_path, by_deleting):
    llm = Hanging(hang=2)
    table = Table(make(tmp_path, llm))

    async def run():
        await table.say("早安")
        turn = asyncio.create_task(table.say("走吧"))
        while "半截" not in table.shown:
            await asyncio.sleep(0.01)
        if by_deleting:
            await table.delete(table.shown.index("走吧") + 1)
        else:
            await table.say("/undo")
        await asyncio.wait_for(turn, 5)
        # 模型還沒寫完，不是等它寫完才收回
        assert not llm.closed.is_set()
        llm.release.set()

    asyncio.run(run())
    assert table.shown == ["早安", "1上", "1下", *([] if by_deleting else ["/undo", "（已中斷）"])]
    assert len(saved(table.bot)) == 2


def test_undo_while_the_rest_is_still_being_sent(tmp_path):
    """這一輪已經存檔，但平台還在一則一則送：收回後不能再冒出剩下的段落。"""

    class Long(Numbered):
        def stream(self, system, history):
            yield "[旁白] 一\n[公主] 二"

    table = Table(make(tmp_path, Long()))
    bot, post = table.bot, table.screen.post

    async def run():
        sending, go = asyncio.Event(), asyncio.Event()

        async def slow(text):
            if text == "二":
                sending.set()
                await go.wait()
            return await post(text)

        table.screen.post = slow
        turn = asyncio.create_task(table.say("早安"))
        await sending.wait()
        await table.say("/undo")
        go.set()
        await turn

    asyncio.run(run())
    assert table.shown == ["/undo", "（已收回上一輪，故事回到那句話之前）"] and saved(bot) == []


def test_undo_takes_back_the_error_notice_with_the_failed_message(table):
    async def run():
        await table.say("早安")

        def broken(system, history):
            raise RuntimeError("upstream down")

        table.bot.replies.llm = SimpleNamespace(stream=broken)
        await table.say("走吧")
        assert len(table.shown) == 5
        await table.say("/undo")

    asyncio.run(run())
    assert table.shown[:4] == ["早安", "1上", "1下", "/undo"] and len(table.shown) == 5


def test_deleting_the_message_while_its_reply_is_being_regenerated(tmp_path):
    llm = Hanging(hang=2)
    table = Table(make(tmp_path, llm))

    async def run():
        said = await table.say("早安")
        retry = asyncio.create_task(table.say("/retry"))
        while "半截" not in table.shown:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(table.delete(said), 2)
        await asyncio.wait_for(retry, 2)
        assert not llm.closed.is_set()
        llm.release.set()

    asyncio.run(run())
    assert table.shown == [] and saved(table.bot) == []
