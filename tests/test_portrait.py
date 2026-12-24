"""/portrait 換上玩家的圖之後，故事裡的外貌也照圖改寫。"""

import base64
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from media_support import FILES, RECENT, SCENE, Director, Kept, Service, jpg, studio
from support import Streams, make_bot

from line_bot import app, llm
from line_bot.app import build_eyes
from line_bot.card import Card
from line_bot.config import Settings
from line_bot.llm import Refused
from line_bot.screenplay import LONGEST_APPEARANCE, Screenwriter
from line_bot.store import StoryStore

KEPT = {"kept": ["70 歲", "身高 185 公分"]}
SEEN = {"found": True, "look": "a woman with a short black bob, wearing a red coat.", "appearance": "黑色短髮，\n穿著紅色大衣，戴著眼鏡。"}
CARD = Card.from_dict({
    "title": "王城", "world": "", "user_role": "", "opening_scene": "",
    "cast": [
        {"name": "公主", "intro": "傲嬌", "description": "銀色長髮，身高 160 公分", "examples": ["（撥開銀髮）哼。"], "look": "old"},
        {"name": "宰相", "appearance": "70 歲的白髮老人，身高 185 公分，穿白袍", "personality": "腹黑", "secret": "其實是刺客", "portrait": "old.jpg", "look": "old"},
    ],
})


class Eyes(Director):
    """看圖的模型：另外記下附上的圖。"""

    def __init__(self, *scripts):
        super().__init__(*scripts)
        self.pictures = []

    def structured(self, system, prompt, schema, picture=None):
        self.pictures.append(picture)
        return super().structured(system, prompt, schema)


class Teller(Streams):
    def __init__(self):
        self.systems = []

    def chat(self, system, history):
        self.systems.append(system)
        return "[公主] 「哼。」"


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(FILES, "root", tmp_path / "portraits", raising=False)

    def open_with(*scripts):
        eyes = Eyes(*scripts) if scripts else None
        bot = make_bot(
            Teller(), StoryStore(tmp_path / "s.db"), portrait_dir=tmp_path / "portraits", eyes=eyes and Screenwriter(eyes)
        )
        bot.stories.start("c", CARD)
        return bot, eyes

    return open_with


def npc(bot, name):
    return next(n for n in bot.stories.active("c").card.cast if n["name"] == name)


def test_story_follows_the_uploaded_portrait(room):
    bot, eyes = room(SEEN)
    told = bot.set_portrait("c", "公主", jpg())
    assert told.startswith("已更新「公主」的立繪，故事裡的外貌也改成：\n黑色短髮，穿著紅色大衣，戴著眼鏡。\n") and "真人照片" in told
    bot.respond("早安", "c")
    system = bot.llm.systems[-1]
    # 作者寫的全文不動，但寫明長相以新的為準，而且放在它後面。衣著不能蓋過劇情裡換的
    assert "上面或之前的劇情寫的不同就是舊的" in system and "劇情裡換了衣服就照劇情" in system
    new = system.index("這裡沒提到的照上面）：黑色短髮，穿著紅色大衣，戴著眼鏡。")
    assert system.index("銀色長髮，身高 160 公分") < system.index("（撥開銀髮）哼。") < new
    assert "外貌：黑色短髮，穿著紅色大衣，戴著眼鏡。" in bot.respond("/cast", "c").beats[0].text


def test_generated_character_keeps_what_the_picture_cannot_show(room):
    bot, eyes = room(SEEN, KEPT)
    bot.set_portrait("c", "宰相", jpg())
    # 秘密用不到就不給
    assert "70 歲的白髮老人" in eyes.prompts[1] and not any("刺客" in prompt for prompt in eyes.prompts)
    card = bot.stories.active("c").card
    told = card.render()
    # 年齡與身高只寫在原本的外貌裡，所以留著；實測兩份外貌並列時，故事會兩邊都寫
    for text in (told, card.render(full=False)):
        assert "外貌：70 歲，身高 185 公分。黑色短髮，穿著紅色大衣，戴著眼鏡。" in text and "白髮" not in text
    assert "其實是刺客" in told and npc(bot, "宰相")["appearance"] == "70 歲的白髮老人，身高 185 公分，穿白袍"
    assert npc(bot, "公主") == CARD.cast[0]


def test_an_animal_can_be_described_in_a_few_words(room):
    bot, eyes = room({"found": True, "look": "a black wolf", "appearance": "黑狼金眼"})
    assert "改成：\n黑狼金眼\n" in bot.set_portrait("c", "公主", jpg()) and len(eyes.prompts) == 1


@pytest.mark.parametrize(
    "written, shown",
    [
        ("黑色短髮，\n紅色大衣。", "黑色短髮，紅色大衣。"),
        ("髮型：黑色短髮 \n\n 衣著：紅色大衣", "髮型：黑色短髮，衣著：紅色大衣"),
    ],
    ids=["after-punctuation", "without-punctuation"],
)
def test_appearance_is_kept_on_one_line(room, written, shown):
    bot, _ = room(SEEN | {"appearance": written})
    assert f"改成：\n{shown}\n" in bot.set_portrait("c", "公主", jpg())


OLD = "外表十六歲，實際三百歲的銀髮少女，穿越前三十歲，身高 150 公分，綁著馬尾，背著 120 公分的大劍，\n身材嬌小"


def with_appearance(bot, written):
    story = bot.stories.active("c")
    bot.stories.update_card(story.id, story.card.with_fields("宰相", appearance=written))


@pytest.mark.parametrize(
    "copied, kept",
    [
        (["外表十六歲", "實際三百歲", "身高 150 公分"], "外表十六歲，實際三百歲，身高 150 公分。"),
        (["穿越前三十歲，", " 嬌小"], "穿越前三十歲，嬌小。"),
        ([], ""),
        # 沒有可以抄的時候，模型不一定給空清單
        (["無"], ""),
        (["", "沒有寫"], ""),
    ],
    ids=["age-and-height", "time-travel", "nothing", "nothing-in-words", "blank"],
)
def test_age_and_height_are_copied_from_the_old_appearance(room, copied, kept):
    bot, eyes = room(SEEN, {"kept": copied})
    with_appearance(bot, OLD)
    assert f"改成：\n{kept}黑色短髮，穿著紅色大衣，戴著眼鏡。\n" in bot.set_portrait("c", "宰相", jpg())
    assert len(eyes.prompts) == 2


@pytest.mark.parametrize(
    "bad",
    [["十五歲"], ["身高 185 公分"], ["銀髮少女"], ["綁著馬尾"], [OLD], "外表十六歲", [16], None],
    ids=["made-up-age", "made-up-height", "hair", "hair-style", "everything", "not-a-list", "not-text", "missing"],
)
def test_age_that_was_not_copied_faithfully_is_asked_again(room, bad):
    bot, eyes = room(SEEN, {"kept": bad}, {"kept": ["外表十六歲"]})
    with_appearance(bot, OLD)
    assert "改成：\n外表十六歲。黑色短髮" in bot.set_portrait("c", "宰相", jpg()) and len(eyes.prompts) == 3


@pytest.mark.parametrize("error", [ConnectionError("x"), Refused("x")])
def test_appearance_is_not_replaced_when_the_age_cannot_be_kept(room, error):
    bot, _ = room(SEEN, error)
    assert "年齡與身高沒有整理成功" in bot.set_portrait("c", "宰相", jpg())
    assert "外貌：70 歲的白髮老人" in bot.stories.active("c").card.render()


@pytest.mark.parametrize("odd", [None, ["白髮"], 3])
def test_appearance_that_is_not_text_does_not_break_the_story(room, odd):
    bot, eyes = room(SEEN)
    with_appearance(bot, odd)
    assert "黑色短髮" in bot.set_portrait("c", "宰相", jpg()) and len(eyes.prompts) == 1
    assert "外貌：黑色短髮" in bot.stories.active("c").card.render()


def test_story_is_told_nothing_extra_until_a_portrait_is_described():
    assert "現在的外貌" not in CARD.render() and "外貌：70 歲的白髮老人" in CARD.render(full=False)


def test_model_sees_only_the_stored_picture(room):
    bot, eyes = room(SEEN, SEEN, KEPT)
    for name in ("公主", "宰相"):
        bot.set_portrait("c", name, jpg((3000, 1500), kind="PNG"))
    assert eyes.pictures == [*((FILES / npc(bot, name)["portrait"]).read_bytes() for name in ("公主", "宰相")), None]
    # 實測附上設定時，舊的髮色和秘密會混進新的外貌
    assert not any(known in prompt for prompt in eyes.prompts[:2] for known in ("公主", "銀色", "160", "宰相", "白髮", "刺客"))


def test_pictures_follow_the_same_look(room):
    bot, _ = room(SEEN)
    bot.set_portrait("c", "公主", jpg())
    card = bot.stories.active("c").card
    service, director = Service(), Director(SCENE)
    studio(service, director).picture(card, RECENT, Kept(card))
    assert "1. 公主：a woman with a short black bob, wearing a red coat\n" in director.prompts[0]
    assert "the person in reference image 1, a woman with a short black bob" in service.requests[0][1]["prompt"]


@pytest.mark.parametrize(
    "bad",
    [
        ConnectionError("x"),
        {},
        SEEN | {"look": "黑色短髮"},
        SEEN | {"look": ""},
        SEEN | {"look": "found=true"},
        SEEN | {"look": "a wolf"},
        SEEN | {"look": "long " * 81},
        SEEN | {"appearance": " "},
        SEEN | {"appearance": "found=true"},
        SEEN | {"appearance": "黑色狼"},
        SEEN | {"appearance": "a woman with a short black bob and a red coat"},
        SEEN | {"appearance": "長" * (LONGEST_APPEARANCE + 1)},
    ],
    ids=["down", "empty", "chinese-look", "no-look", "wrong-field", "short-look", "long-look", "no-appearance", "wrong-field-in-chinese", "short-appearance", "english-appearance", "too-long"],
)
def test_bad_description_is_written_again_and_never_kept(room, bad):
    bot, eyes = room(bad, SEEN)
    assert "改成：\n黑色短髮，穿著紅色大衣，戴著眼鏡。\n" in bot.set_portrait("c", "公主", jpg()) and len(eyes.prompts) == 2


@pytest.mark.parametrize(
    "script, reason, asked",
    [
        (ConnectionError("x"), "沒有看懂這張圖", 2),
        (Refused("x"), "模型不願意描述這張圖", 1),
        # 不是寫壞了，重問也一樣
        ({"found": False, "look": "", "appearance": ""}, "圖裡看不出角色的樣子，可以換一張", 1),
        ({"found": False} | {k: v for k, v in SEEN.items() if k != "found"}, "圖裡看不出角色的樣子", 1),
    ],
    ids=["down", "refused", "nobody", "nobody-but-described"],
)
def test_portrait_is_kept_when_the_picture_cannot_be_described(room, script, reason, asked):
    bot, eyes = room(script)
    told = bot.set_portrait("c", "宰相", jpg())
    assert reason in told and "照角色原本的設定" in told and "真人照片" in told and len(eyes.prompts) == asked
    changed = npc(bot, "宰相")
    assert changed["portrait"] != "old.jpg" and (FILES / changed["portrait"]).is_file()
    assert changed["look"] == "" and "外貌：70 歲的白髮老人" in bot.stories.active("c").card.render()


def test_each_portrait_replaces_what_the_last_one_said(room):
    bot, _ = room(SEEN, SEEN | {"appearance": "金色長髮，穿著綠色洋裝，戴著帽子。"}, {"found": False})
    for _ in range(2):
        bot.set_portrait("c", "公主", jpg())
    told = bot.stories.active("c").card.render()
    assert "金色長髮" in told and "黑色短髮" not in told
    # 看不懂這一張時，不能留著上一張的樣子
    bot.set_portrait("c", "公主", jpg(color="blue"))
    assert "現在的外貌" not in bot.stories.active("c").card.render()


def test_without_a_vision_model_only_the_portrait_changes(room):
    bot, _ = room()
    assert "外貌" not in bot.set_portrait("c", "宰相", jpg())
    assert not npc(bot, "宰相")["new_appearance"] and npc(bot, "宰相")["portrait"] != "old.jpg"


def test_player_is_told_when_the_described_appearance_is_dropped(room):
    bot, _ = room(SEEN)
    bot.set_portrait("c", "公主", jpg())
    bot.eyes = None
    assert "外貌回到角色原本的設定" in bot.set_portrait("c", "公主", jpg())
    assert "回到" not in bot.set_portrait("c", "公主", jpg()) and "黑色短髮" not in bot.stories.active("c").card.render()


def test_unusable_picture_is_not_shown_to_the_model(room):
    bot, eyes = room(SEEN)
    assert "短邊" in bot.set_portrait("c", "公主", jpg((2000, 300)))
    assert "沒有「路人」" in bot.set_portrait("c", "路人", jpg())
    assert eyes.prompts == [] and bot.stories.active("c").card == CARD


def test_simplified_description_is_shown_in_traditional(room):
    bot, _ = room(SEEN | {"appearance": "黑色短发，穿着红色大衣，戴着眼镜。"})
    assert "黑色短髮，穿著紅色大衣，戴著眼鏡。" in bot.set_portrait("c", "公主", jpg())


# --- 把圖交給模型 ---


@pytest.mark.parametrize("picky", [False, True], ids=["schema", "no-schema-support"])
def test_openai_compatible_request_carries_the_picture(picky):
    import openai

    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if picky and "response_format" in kwargs:
            response = httpx.Response(400, request=httpx.Request("POST", "https://x"))
            raise openai.BadRequestError("json_schema is not supported", response=response, body=None)
        return NS(choices=[NS(finish_reason="stop", message=NS(content=json.dumps({"a": 1})))])

    p = llm.create("openai_compat", "m", "k", base_url="https://openrouter.ai/api/v1").for_pictures("eyes")
    p._client = NS(chat=NS(completions=NS(create=create)))
    assert p.structured("sys", "看圖", {}, picture=b"jpeg") == {"a": 1}
    text, image = calls[-1]["messages"][-1]["content"]
    assert calls[-1]["model"] == "eyes" and text["type"] == "text" and text["text"].startswith("看圖")
    assert image == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b"jpeg").decode()}}
    p.structured("sys", "沒有圖", {})
    assert isinstance(calls[-1]["messages"][-1]["content"], str)


def test_picture_is_never_shown_to_the_fallback_model():
    """備用模型看不到圖時會照樣編一份。"""
    import openai

    calls = []

    def create(**kwargs):
        calls.append(kwargs["model"])
        response = httpx.Response(503, request=httpx.Request("POST", "https://x"))
        raise openai.InternalServerError("overloaded", response=response, body=None)

    main = llm.create("openai_compat", "m", "k", base_url="https://openrouter.ai/api/v1", fallback="blind")
    for helper in (main.for_pictures("eyes"), main.for_background("eyes")):
        helper._client = NS(chat=NS(completions=NS(create=create)))
        with pytest.raises(openai.InternalServerError):
            helper.structured("sys", "x", {})
    assert calls == ["eyes", "eyes", "blind"]


@pytest.mark.parametrize("main", [
    llm.create("openai_compat", "m", "k", base_url="https://openrouter.ai/api/v1"), llm.create("claude", api_key="k"),
], ids=["openai", "claude"])
def test_picture_work_gives_up_early(main):
    """整個聊天室都在等，不能等到預設的十分鐘。"""
    eyes = main.for_pictures("eyes")
    assert (eyes.model, eyes._client.timeout) == ("eyes", 60) and main._client.timeout != 60


def test_claude_request_carries_the_picture():
    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return NS(stop_reason="end_turn", content=[NS(type="text", text='{"a": 1}')])

    p = llm.create("claude", api_key="k")
    p._client = NS(beta=NS(messages=NS(create=create)))
    assert p.structured("sys", "看圖", {}, picture=b"jpeg") == {"a": 1}
    image, text = calls[0]["messages"][0]["content"]
    source = {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(b"jpeg").decode()}
    assert (image, text) == ({"type": "image", "source": source}, {"type": "text", "text": "看圖"})


def test_vision_model_is_off_until_it_is_set(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.delenv("VISION_MODEL", raising=False)
    provider = llm.create("openai_compat", "m", "k", base_url="https://openrouter.ai/api/v1")
    assert build_eyes(Settings.from_env(), provider) is None
    monkeypatch.setenv("VISION_MODEL", "eyes")
    assert build_eyes(Settings.from_env(), provider)._llm.model == "eyes"


def test_vision_model_reaches_the_bot(tmp_path, monkeypatch):
    built = {}
    monkeypatch.setattr(app, "Bot", lambda **kw: built.update(kw))
    for name, value in {
        "TELEGRAM_BOT_TOKEN": "t", "LLM_PROVIDER": "openai_compat", "LLM_BASE_URL": "https://openrouter.ai/api/v1",
        "LLM_API_KEY": "k", "LLM_MODEL": "m", "MEMORY_ENABLED": "false", "VISION_MODEL": "eyes",
        "DATA_DIR": str(tmp_path), "CONTENT_DIR": str(tmp_path / "content"),
    }.items():
        monkeypatch.setenv(name, value)
    app.create_app(Settings.from_env())
    assert built["eyes"]._llm.model == "eyes" and built["eyes"]._llm._client.timeout == 60
