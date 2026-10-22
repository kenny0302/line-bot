import json
from concurrent.futures import Future
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from line_bot import story as st
from line_bot.app import create_app
from line_bot.bot import Bot
from line_bot.config import Settings
from line_bot.content import Library
from line_bot.memory import NullMemory
from line_bot.store import StoryStore
from line_bot.story import Beat

DESC = "[Character Description]\n名字：測試獅\n- 口頭禪：「呵呵呵」\n稱呼玩家為「弟弟」"


class FakeLLM:
    def __init__(self):
        self.system = ""

    def chat(self, system, history):
        self.system = system
        return "[測試獅] （打呵欠）「弟弟回來啦，呵呵呵。」"


class SyncExecutor:
    def submit(self, fn, *args):
        fn(*args)
        f = Future()
        f.set_result(None)
        return f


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
        "title": "雙人劇本", "cast": ["lion", "cat"], "user_role": "同居人",
        "opening": "[旁白] 夜晚。\n[黑貓] 「喵。」",
    })
    write(root / "scenarios" / "broken.yaml", {"title": "壞掉", "cast": ["nobody"]})
    return root


@pytest.fixture
def lib(content, tmp_path):
    return Library.load(content, tmp_path / "avatars")


def test_library_loads_scenarios_and_avatars(lib, tmp_path):
    assert [s.id for s in lib.scenarios] == ["duo", "lion"]  # broken 被略過；cat 沒有開場白不自成劇本
    solo = lib.find("lion")
    assert solo.opening == "[測試獅] （她從沙發上抬頭）「你終於回來啦～」"
    assert lib.find("1").id == "duo" and lib.find("9") is None
    with Image.open(tmp_path / "avatars" / "lion.png") as im:
        assert im.format == "PNG" and im.size == (256, 256)


@pytest.fixture
def bot(lib, tmp_path):
    return Bot(FakeLLM(), StoryStore(tmp_path / "s.db"), NullMemory(), SyncExecutor(),
               library=lib, public_url="https://bot.example.com/")


def test_list_and_play(bot):
    listing = bot.respond("/list", "c")[0].text
    assert "1. 《雙人劇本》測試獅、黑貓" in listing and "2. 《測試獅》測試獅\n　 大獅" in listing
    intro, *opening = bot.respond("/play 2", "c")
    assert "《測試獅》開始" in intro.text
    assert opening == [Beat("測試獅", "（她從沙發上抬頭）「你終於回來啦～」")]
    assert "找不到" in bot.respond("/play 99", "c")[0].text


def test_authored_card_goes_into_prompt_verbatim(bot):
    bot.respond("/play lion", "c")
    beats = bot.respond("我回來了", "c")
    assert beats == [Beat("測試獅", "（打呵欠）「弟弟回來啦，呵呵呵。」")]
    system = bot.llm.system
    assert f"<角色設定>\n{DESC}\n</角色設定>" in system
    assert "<範例對話>\n（範例動作）「範例台詞」\n</範例對話>" in system
    assert "角色設定是最高準則" in system


def test_cast_shows_intro_only_for_authored(bot):
    bot.respond("/play duo", "c")
    cast = bot.respond("/cast", "c")[0].text
    assert "簡介：大獅" in cast and "你的身分" not in cast
    assert "口頭禪" not in cast and "範例台詞" not in cast


def test_icons(bot):
    bot.respond("/play duo", "c")
    icons = bot.icons("c")
    assert icons == {"測試獅": "https://bot.example.com/avatars/lion.png"}
    bot.public_url = "http://insecure"
    assert bot.icons("c") == {}


def test_avatar_endpoint(content, tmp_path):
    settings = Settings(
        llm_provider="claude",
        llm_model=None, llm_api_key=None, llm_effort=None, history_turns=10, memory_enabled=False,
        memory_llm_model=None, memory_embed_model="", data_dir=tmp_path, content_dir=content,
    )
    Library.load(content, tmp_path / "avatars")

    class Dummy:
        def handle(self, ev):
            pass

    client = TestClient(create_app(settings, bot=Dummy()))
    r = client.get("/avatars/lion.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client.get("/avatars/missing.png").status_code == 404
    assert client.get("/avatars/..%2Fs.db").status_code == 404
