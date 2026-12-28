import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from support import Streams
from support import make_bot as build_bot

from line_bot.app import create_app
from line_bot.config import Settings
from line_bot.content import Library
from line_bot.memory import NullMemory
from line_bot.script import Beat
from line_bot.store import StoryStore

DESC = "[Character Description]\n名字：測試獅\n- 口頭禪：「呵呵呵」\n稱呼玩家為「弟弟」"


class FakeLLM(Streams):
    def __init__(self):
        self.system = ""

    def chat(self, system, history):
        self.system = system
        return "[測試獅] （打呵欠）「弟弟回來啦，呵呵呵。」"


def write(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")  # JSON 是合法 YAML


@pytest.fixture
def content(tmp_path):
    root = tmp_path / "content"
    (root / "characters").mkdir(parents=True)
    Image.new("RGB", (300, 500), "red").save(root / "characters" / "lion.jpg")
    write(root / "characters" / "lion.yaml", {
        "name": "測試獅", "intro": "大獅", "gender": "女", "avatar": "lion.jpg",
        "description": DESC, "examples": ["（範例動作）「範例台詞」"],
        "opening": "（她從沙發上抬頭）「你終於回來啦～」",
    })
    write(root / "characters" / "cat.yaml", {"name": "黑貓", "description": "會說話的貓"})
    write(root / "scenarios" / "duo.yaml", {
        "title": "雙人劇本", "cast": ["lion", "cat"], "user_role": "同居人", "user_look": "gray hoodie sleeves",
        "opening": "[旁白] 夜晚。\n[黑貓] 「喵。」",
    })
    write(root / "scenarios" / "broken.yaml", {"title": "壞掉", "cast": ["nobody"]})
    return root


@pytest.fixture
def lib(content, tmp_path):
    return Library.load(content, tmp_path / "avatars", tmp_path / "portraits")


def test_library_loads_scenarios_and_avatars(lib, tmp_path):
    assert [s.id for s in lib.scenarios] == ["duo", "lion"]  # broken 被略過；cat 沒有開場白不自成劇本
    solo = lib.find("lion")
    assert solo.opening == "[測試獅] （她從沙發上抬頭）「你終於回來啦～」"
    assert lib.find("1").id == "duo" and lib.find("9") is None
    assert (lib.find("duo").to_card().user_look, solo.to_card().user_look) == ("gray hoodie sleeves", "")
    with Image.open(tmp_path / "avatars" / solo.cast[0].avatar) as im:
        assert im.format == "PNG" and im.size == (256, 256)


def test_scenario_file_starts_as_adult_only_when_it_says_true(content, tmp_path):
    for name, adult in (("grown", True), ("quoted", "true")):
        write(content / "scenarios" / f"{name}.yaml", {"title": name, "cast": ["cat"], "adult": adult, "opening": "[黑貓] 「喵。」"})
    lib = Library.load(content, tmp_path / "avatars", tmp_path / "portraits")
    assert [lib.find(key).to_card().adult for key in ("grown", "quoted", "duo")] == [True, False, False]


@pytest.fixture
def bot(lib, tmp_path):
    return build_bot(FakeLLM(), StoryStore(tmp_path / "s.db"), NullMemory(),
               library=lib, public_url="https://bot.example.com/")


def test_list_and_play(bot):
    listing = bot.respond("/play", "c").beats[0].text
    assert bot.stories.active("c") is None
    assert "1. 《雙人劇本》測試獅、黑貓" in listing and "2. 《測試獅》測試獅\n　 大獅" in listing
    intro, *opening = bot.respond("/play 2", "c").beats
    assert "《測試獅》開始" in intro.text
    assert opening == [Beat("測試獅", "（她從沙發上抬頭）「你終於回來啦～」")]
    assert "找不到" in bot.respond("/play 99", "c").beats[0].text


def test_authored_card_goes_into_prompt_verbatim(bot):
    bot.respond("/play lion", "c")
    beats = bot.respond("我回來了", "c").beats
    assert beats == [Beat("測試獅", "（打呵欠）「弟弟回來啦，呵呵呵。」")]
    system = bot.llm.system
    assert f"<角色設定>\n{DESC}\n</角色設定>" in system
    assert "<範例對話>\n（範例動作）「範例台詞」\n</範例對話>" in system
    assert "角色設定是最高準則" in system


def test_cast_shows_intro_only_for_authored(bot):
    bot.respond("/play duo", "c")
    cast = bot.respond("/cast", "c").beats[0].text
    assert "簡介：大獅" in cast and "你的身分" not in cast
    assert "口頭禪" not in cast and "範例台詞" not in cast


def test_icons(bot):
    bot.respond("/play duo", "c")
    avatar = bot.stories.active("c").card.avatars()["測試獅"]
    assert avatar.endswith(".png")
    assert bot.icons("c") == {"測試獅": f"https://bot.example.com/avatars/{avatar}"}
    bot.public_url = "http://insecure"
    assert bot.icons("c") == {}


def test_character_file_fixes_voice_look_and_portrait(tmp_path):
    folder = tmp_path / "content" / "characters"
    folder.mkdir(parents=True)
    Image.new("RGB", (600, 900), "red").save(folder / "full.png")
    write(folder / "a.yaml", {
        "name": "甲", "description": "x", "opening": "嗨", "voice": "v1", "look": "a tall man", "portrait": "full.png",
    })
    write(folder / "b.yaml", {"name": "乙", "description": "x", "opening": "嗨"})
    lib = Library.load(tmp_path / "content", tmp_path / "avatars", tmp_path / "portraits")
    card = lib.find("a").to_card()
    assert (card.voices(), card.looks(), card.portraits()) == ({"甲": "v1"}, {"甲": "a tall man"}, {"甲": lib.characters["a"].portrait})
    with Image.open(tmp_path / "portraits" / card.portraits()["甲"]) as im:
        assert im.size == (600, 900)
    # 沒寫的之後才決定，決定後補得上
    blank = lib.find("b").to_card()
    assert (blank.voices(), blank.looks(), blank.portraits()) == ({}, {"乙": ""}, {})
    assert blank.with_traits({"乙": {"voice": "v2", "look": "short"}}).looks() == {"乙": "short"}


def test_new_pictures_do_not_change_the_stories_already_started(tmp_path):
    folder, kept = tmp_path / "content" / "characters", tmp_path / "kept"
    write(folder / "a.yaml", {"name": "甲", "description": "x", "opening": "嗨", "avatar": "p.png", "portrait": "p.png"})

    def load(color):
        Image.new("RGB", (600, 900), color).save(folder / "p.png")
        card = Library.load(tmp_path / "content", kept, kept).find("a").to_card()
        return [kept / card.avatars()["甲"], kept / card.portraits()["甲"]]

    old = load("red")
    before = [path.read_bytes() for path in old]
    new = load("blue")
    # 影片是否過期、頭像的快取都只看檔名：不同的圖要有不同的檔名
    assert not set(old) & set(new) and all(path.is_file() for path in new)
    assert [path.read_bytes() for path in old] == before
    assert load("red") == old and len(list(kept.iterdir())) == 4


def test_avatar_endpoint(content, tmp_path):
    settings = Settings(
        llm_provider="claude",
        llm_model=None, llm_api_key=None, llm_effort=None, history_turns=10, memory_enabled=False,
        memory_llm_model=None, data_dir=tmp_path, content_dir=content,
    )
    lib = Library.load(content, tmp_path / "avatars", tmp_path / "portraits")

    class Dummy:
        def handle(self, ev):
            pass

    client = TestClient(create_app(settings, bot=Dummy()))
    r = client.get(f"/avatars/{lib.characters['lion'].avatar}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client.get("/avatars/missing.png").status_code == 404
    assert client.get("/avatars/..%2Fs.db").status_code == 404
