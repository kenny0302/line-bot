"""簡繁轉換：結果不受串流切法影響，而且不改動故事裡的名字（「岳」「余」「范」本來就是繁體）。"""

import pytest
from support import make_bot

from line_bot import story as st
from line_bot.bot import Player
from line_bot.card import Card, create_card, create_npc
from line_bot.llm import Message
from line_bot.memory import NullMemory
from line_bot.script import Beat
from line_bot.store import StoryStore
from line_bot.zh import to_traditional, traditional_stream


def test_to_traditional():
    assert to_traditional("推開橡木门") == "推開橡木門"
    assert to_traditional("「誰、誰討厭你了！」呼呼呼") == "「誰、誰討厭你了！」呼呼呼"


@pytest.mark.parametrize(
    "name, text, want",
    [
        ("阿岳", "阿岳推开门，阿岳走了", "阿岳推開門，阿岳走了"),
        # 模型用簡體寫名字，或照著舊對話寫成轉錯的字
        ("葉岳", "叶岳的头发", "葉岳的頭髮"),
        ("阿岳", "阿嶽推开门", "阿岳推開門"),
        # 只有一個字的名字，不能擋掉一般用詞
        ("里", "[里] 「在房间里面」", "[里] 「在房間裡面」"),
        # 名字裡有空白
        ("Boss 余安", "Boss 余安说，余安的头发", "Boss 余安說，余安的頭髮"),
        ("蘇棠", "苏棠点头", "蘇棠點頭"),
    ],
)
def test_names_are_kept(name, text, want):
    assert to_traditional(text, [name]) == want


@pytest.mark.parametrize("size", [1, 2, 3, 7, 1000])
def test_stream_gives_the_same_text_however_it_is_split(size):
    script = "[公主] （拨开头发）「阿岳，Boss 余安的房间很干净，但事情复杂。」\n[旁白] 皇后走了后面的门"
    want = "[公主] （撥開頭髮）「阿岳，Boss 余安的房間很乾淨，但事情複雜。」\n[旁白] 皇后走了後面的門"
    names = ["公主", "阿岳", "Boss 余安"]
    pieces = [script[i : i + size] for i in range(0, len(script), size)]
    assert "".join(traditional_stream(pieces, names)) == to_traditional(script, names) == want


def card(*names):
    return {"title": "王城", "world": "", "user_role": "", "cast": [{"name": n} for n in names], "opening_scene": ""}


class LLM:
    """對話一律回同一段文字；structured 依序回傳 results。"""

    def __init__(self, text="", *results):
        self.text, self.results = text, list(results)

    def chat(self, system, history):
        return self.text

    def stream(self, system, history):
        yield from self.text

    def structured(self, system, prompt, schema):
        return self.results.pop(0)


@pytest.mark.parametrize("emit", [None, lambda beats: None])
def test_replies_keep_the_names_of_the_cast_and_the_player(tmp_path, emit):
    b = make_bot(LLM("[阿岳] 「余安，开门。」"), StoryStore(tmp_path / "s.db"))
    b.stories.start("c", Card.from_dict(card("阿岳")))
    assert b.respond("早安", "c", emit=emit, player=Player("1", "余安")).beats == [Beat("阿岳", "「余安，開門。」")]


def test_background_work_keeps_names(tmp_path):
    class Memory(NullMemory):
        def __init__(self):
            self.facts, self.chapters = [], []

        def add(self, chat_id, story_id, facts, source):
            self.facts.extend(facts)

        def add_chapter(self, chat_id, story_id, text):
            self.chapters.append(text)

    memory, text, want = Memory(), "阿岳和余安的约定", "阿岳和余安的約定"
    extractor = LLM("", *({"facts": [text]} for _ in range(5)))
    b = make_bot(LLM(text), StoryStore(tmp_path / "s.db"), memory, history_turns=1, extractor=extractor)
    b.stories.start("c", Card.from_dict(card("阿岳")))
    for _ in range(3):
        b.respond("好", "c", player=Player("1", "余安"))
    assert b.stories.active("c").summary == want
    assert set(memory.facts) == {want} and set(memory.chapters) == {want}


def test_new_cards_keep_names_written_in_traditional():
    raw = {**card("阿岳", "余安"), "world": "王城裡的人都知道這個秘密" * 5, "opening_scene": "[阿岳] 「余安，開门。」"}
    made = create_card(LLM("", raw), "x")
    assert [n["name"] for n in made["cast"]] == ["阿岳", "余安"]
    assert made["opening_scene"] == "[阿岳] 「余安，開門。」"


def test_new_cards_written_in_simplified_are_converted():
    raw = {**card("叶秋"), "opening_scene": "[叶秋] 「开门，这里没有别人。」"}
    made = create_card(LLM("", raw), "x")
    assert made["cast"][0]["name"] == "葉秋"
    assert made["opening_scene"] == "[葉秋] 「開門，這裡沒有別人。」"


def test_new_characters_keep_their_own_and_the_casts_names():
    raw = {"name": "范閒", "background": "在王城長大，熟悉每一條巷子與每一個守衛的習慣" * 3, "relationships": "阿岳的师父"}
    made = create_npc(LLM("", raw), Card.from_dict(card("阿岳")), "", "x")
    assert made["name"] == "范閒" and made["relationships"] == "阿岳的師父"


def test_player_names_come_from_signed_lines():
    msgs = [Message("user", "余安：早安"), Message("assistant", "他說：好"), Message("user", "（繼續）")]
    assert st.proper_names(Card.from_dict(card("阿岳")), msgs) == ["阿岳", "余安"]
