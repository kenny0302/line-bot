"""把對話抽成長期記憶的事實：送給模型的內容，以及各種失敗時對話會不會漏掉或卡住。"""

import pytest
from support import EchoFacts, Streams, make_bot

from line_bot.card import Card
from line_bot.llm import Refused
from line_bot.llm.openai_compat import extract_json
from line_bot.memory import NullMemory
from line_bot.store import StoryStore

CARD = Card.from_dict({
    "title": "王城", "world": "", "user_role": "", "cast": [{"name": "公主"}], "opening_scene": "[公主] 開場",
})


class LLM(Streams):
    def chat(self, system, history):
        return f"[公主] 回{history[-1].text[-1]}"


class Facts(NullMemory):
    def __init__(self):
        self.stored: list[str] = []

    def add(self, chat_id, story_id, facts, source):
        self.stored.extend(facts)

    def search(self, chat_id, story_id, query, limit=8):
        return self.stored[:limit]


class Scripted:
    """依序回傳事實，或丟出錯誤；用完之後都回空的。"""

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    def structured(self, system, prompt, schema):
        self.calls += 1
        result = self.results.pop(0) if self.results else {"facts": []}
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def start(tmp_path):
    def start(extractor, memory=None):
        b = make_bot(LLM(), StoryStore(tmp_path / "s.db"), memory or Facts(), extractor=extractor)
        b.stories.start("c", CARD)
        return b

    return start


def pending(b):
    return [m.text for _, m in b.stories.unmemorized(b.stories.active("c").id, 100)]


def test_prompt_separates_new_turns_from_what_came_before(start):
    echo = EchoFacts()
    b = start(echo)
    b.respond("一", "c")
    b.respond("二", "c")
    first, second = echo.prompts
    assert "<已經記住的事實>\n（尚無）" in first and "<前文>\n（無）" in first
    assert "<新劇情>\n[公主] 開場\n\n[玩家] 一\n\n[公主] 回一\n</新劇情>" in first
    assert "<已經記住的事實>\n- [公主] 開場\n- [玩家] 一\n- [公主] 回一\n" in second
    assert "<前文>\n[玩家] 一\n\n[公主] 回一\n</前文>" in second
    assert "<新劇情>\n[玩家] 二\n\n[公主] 回二\n</新劇情>" in second


def test_refused_turns_are_skipped(start, caplog):
    extractor = Scripted(Refused("x"), {"facts": ["公主認識玩家", " "]})
    b = start(extractor)
    b.respond("一", "c")
    assert pending(b) == [] and "拒絕抽取" in caplog.text
    b.respond("二", "c")
    assert b.memory.stored == ["公主認識玩家"]


def unparsable(text):
    with pytest.raises(ValueError) as e:
        extract_json(text)
    return e.value


@pytest.mark.parametrize("bad", [unparsable(""), unparsable('{"facts": ["公主'), {}, {"facts": "無"}, {"facts": [1]}])
def test_unusable_output_is_not_mistaken_for_nothing_to_remember(start, bad):
    b = start(Scripted(bad, {"facts": ["公主認識玩家"]}))
    b.respond("一", "c")
    assert pending(b) == ["[公主] 開場", "一", "[公主] 回一"]
    b.respond("二", "c")
    assert b.memory.stored == ["公主認識玩家"] and pending(b) == []


def test_turns_that_never_extract_do_not_block_later_ones(start, caplog):
    b = start(Scripted({}, {}, {}, {"facts": ["後來的事"]}))
    for text in "一二":
        b.respond(text, "c")
        assert b.memory.stored == [] and len(pending(b)) > 0
    b.respond("三", "c")
    # 前 6 則放棄，排在後面的照常整理
    assert b.memory.stored == ["後來的事"] and pending(b) == []
    assert "跳過" in caplog.text


def test_service_errors_are_retried_for_as_long_as_it_takes(start):
    b = start(Scripted(*[ConnectionError("busy")] * 8))
    for n in range(8):
        b.respond(str(n), "c")
    assert len(pending(b)) == 17
    b.respond("八", "c")
    assert pending(b) == []


def test_facts_are_not_lost_when_storing_them_fails(start):
    class Full(Facts):
        fail = True

        def add(self, chat_id, story_id, facts, source):
            if self.fail:
                raise OSError("disk full")
            super().add(chat_id, story_id, facts, source)

    memory = Full()
    b = start(EchoFacts(), memory)
    b.respond("一", "c")
    assert len(pending(b)) == 3
    memory.fail = False
    b.respond("二", "c")
    assert "[玩家] 一" in memory.stored and pending(b) == []


def test_nothing_is_extracted_when_memory_is_off(tmp_path):
    b = make_bot(LLM(), StoryStore(tmp_path / "s.db"))
    b.stories.start("c", CARD)
    b.respond("一", "c")
    # 之後才開啟長期記憶時，不會把關著時的對話整批重抽
    assert pending(b) == []
