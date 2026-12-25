import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support import ManualTimers, Streams
from support import make_bot as build_bot

from line_bot import story as st
from line_bot.app import create_app
from line_bot.bot import CONTINUE, HELP_TEXT, NO_STORY, Player
from line_bot.card import Card
from line_bot.config import Settings
from line_bot.llm import Refused
from line_bot.memory import NullMemory
from line_bot.store import StoryStore
from line_bot.story import Beat
from line_bot.window import STORY_START


def npc(name, secret="秘密"):
    return {k: f"{name}的{v}" for k, v in st.NPC_FIELDS.items()} | {"name": name, "secret": secret}


CARD = {
    "title": "王城陰謀",
    "world": "中世紀王國",
    "user_role": "新來的騎士",
    "cast": [npc("公主", "其實想逃婚"), npc("宰相", "暗中策劃政變")],
    "opening_scene": "[旁白] 王座廳一片寂靜。\n[公主] 「你就是新來的騎士？」\n[宰相] 「殿下，請注意儀態。」",
}
REPLY = "[旁白] 燭火搖曳。\n[公主] 「宰相，你太多話了。」\n[宰相] 「臣只是擔心殿下。」"


class FakeLLM(Streams):
    def __init__(self):
        self.resp, self.err = REPLY, None
        self.system, self.history = "", []
        self.summaries = 0
        self.chapter_prompts: list[str] = []
        self.npc_name = "吟遊詩人"

    def chat(self, system, history):
        if system == st.SUMMARY_SYSTEM:
            self.summaries += 1
            return f"摘要{self.summaries}"
        if system == st.CHAPTER_SYSTEM:
            self.chapter_prompts.append(history[0].text)
            return f"章節{len(self.chapter_prompts)}"
        self.system, self.history = system, list(history)
        if self.err:
            raise self.err
        return self.resp

    def structured(self, system, prompt, schema):
        if schema is st.NPC_SCHEMA:
            return npc(self.npc_name)
        assert schema is st.CARD_SCHEMA
        return json.loads(json.dumps(CARD))


class FakeMemory(NullMemory):
    def __init__(self):
        self.store: dict[tuple, list[str]] = {}
        self.queries: list[str] = []
        self.limits: list[int] = []
        self.chapters: dict[tuple, list[str]] = {}
        self.fail_adds = 0

    def search(self, chat_id, story_id, query, limit=8):
        self.queries.append(query)
        self.limits.append(limit)
        return self.store.get((chat_id, story_id), [])[:limit]

    def add(self, chat_id, story_id, facts, source):
        if self.fail_adds:
            self.fail_adds -= 1
            raise RuntimeError("llm busy")
        self.store.setdefault((chat_id, story_id), []).extend(
            f.removeprefix("[玩家] ") for f in facts if f.startswith("[玩家] ")
        )

    def add_chapter(self, chat_id, story_id, text):
        self.chapters.setdefault((chat_id, story_id), []).append(text)

    def search_chapters(self, chat_id, story_id, query, limit=2):
        return self.chapters.get((chat_id, story_id), [])[:limit]

    def list(self, chat_id, story_id):
        return self.store.get((chat_id, story_id), [])


@pytest.fixture
def llm():
    return FakeLLM()


@pytest.fixture
def mem():
    return FakeMemory()


@pytest.fixture
def db(tmp_path):
    return tmp_path / "story.db"


def make_bot(llm, mem, db, turns=10):
    return build_bot(llm, StoryStore(db), mem, history_turns=turns)


@pytest.fixture
def bot(llm, mem, db):
    return make_bot(llm, mem, db)


def texts(history):
    """剝掉最新訊息前的記憶區塊，只比對原文。"""
    return [m.text.rpartition("</相關記憶>\n\n")[2] for m in history]


def plain(beats):
    return [b.text for b in beats]


def test_basic_commands(bot):
    assert plain(bot.respond("/HELP", "c").beats) == [HELP_TEXT]


def test_no_story_yet(bot):
    assert plain(bot.respond("你好", "c").beats) == [NO_STORY]
    assert plain(bot.respond("/cast", "c").beats) == [NO_STORY]
    assert plain(bot.respond("/continue", "c").beats) == [NO_STORY]
    assert "請在 /new 後面" in bot.respond("/new", "c").beats[0].text


def test_new_story_splits_opening_by_speaker(bot):
    intro, *opening = bot.respond("/new 王城", "c").beats
    assert intro.speaker is None and "登場角色：公主、宰相" in intro.text
    assert opening == [
        Beat("旁白", "王座廳一片寂靜。"),
        Beat("公主", "「你就是新來的騎士？」"),
        Beat("宰相", "「殿下，請注意儀態。」"),
    ]


def test_chat_returns_beats_and_prompt_has_whole_cast(bot, llm):
    bot.respond("/new 王城", "c")
    beats = bot.respond("@公主 我是來保護您的", "c").beats
    assert [b.speaker for b in beats] == ["旁白", "公主", "宰相"]
    assert "【公主】" in llm.system and "【宰相】" in llm.system
    assert "暗中策劃政變" in llm.system  # 導演需要知道每個人的秘密
    assert texts(llm.history) == [STORY_START, CARD["opening_scene"], "@公主 我是來保護您的"]


def test_prompt_keeps_the_model_from_making_up_names(bot, llm):
    bot.respond("/new 王城", "c")
    bot.respond("@公主 你好", "c")
    for rule in (
        "玩家自己在劇情裡說出的名字",
        "已經記在前情提要或相關記憶裡的也算",
        "設定寫明的名字",
        "不要替玩家取名或猜姓氏",
        "來稱呼",
        "照設定逐字寫",
        "不換譯名",
        "也不要替他加上",
        "被問到全名時照樣只說設定裡的名字",
        "都照常",
        "之後都用同一個名字",
    ):
        assert rule in llm.system, rule


@pytest.mark.parametrize("broken", [{"appearance": "金髮"}, {"name": " "}, {"name": None}, "公主"])
def test_generated_characters_without_a_name_never_become_a_story(bot, llm, monkeypatch, broken):
    bot.respond("/new 王城", "c")
    before = bot.stories.active("c")
    monkeypatch.setattr(llm, "structured", lambda system, prompt, schema: {**CARD, "cast": [broken]})
    assert "建立故事失敗" in plain(bot.respond("/new 壞掉的", "c").beats)[0]
    monkeypatch.setattr(llm, "structured", lambda system, prompt, schema: broken)
    assert "建立角色失敗" in plain(bot.respond("/addnpc 壞掉的", "c").beats)[0]
    assert bot.stories.list("c") == [before]


def test_new_character_may_lack_other_fields(bot, llm, monkeypatch):
    bot.respond("/new 王城", "c")
    monkeypatch.setattr(llm, "structured", lambda system, prompt, schema: {"name": "詩人"})
    assert "新角色加入：詩人" in plain(bot.respond("/addnpc 詩人", "c").beats)[0]
    assert bot.stories.active("c").card.names() == ["公主", "宰相", "詩人"]


def test_cast_hides_secrets_for_generated_npcs(bot):
    bot.respond("/new 王城", "c")
    cast = bot.respond("/cast", "c").beats[0].text
    assert "【公主】" in cast and "【宰相】" in cast
    assert "政變" not in cast and "逃婚" not in cast


def test_continue_lets_npcs_act(bot, llm, mem):
    bot.respond("/new 王城", "c")
    beats = bot.respond("/continue", "c").beats
    assert [b.speaker for b in beats] == ["旁白", "公主", "宰相"]
    assert texts(llm.history)[-1] == CONTINUE
    # 沒有玩家輸入時，用上一段劇情的結尾去找相關記憶
    assert mem.queries[:1] == [CARD["opening_scene"][-200:]]


def test_player_line_is_searched_without_the_players_name(bot, llm, mem):
    bot.respond("/new 王城", "c")
    bot.respond("好", "c", player=Player("1", "Kenny"))
    assert mem.queries[:2] == ["好", CARD["opening_scene"][-200:]]
    assert mem.limits[:2] == [12, 12]


def test_failed_memory_add_is_retried_on_the_next_turn(bot, mem):
    bot.respond("/new 王城", "c")
    mem.fail_adds = 1
    bot.respond("一", "c")
    assert mem.store == {}
    bot.respond("二", "c")
    assert list(mem.store.values()) == [["一", "二"]]


def test_unprocessed_turns_are_memorized_after_restart(llm, mem, db):
    # 計時器不觸發：模擬還在等閒置時就被重啟
    b = build_bot(llm, StoryStore(db), mem, delay=60, timer=ManualTimers())
    b.respond("/new 王城", "c")
    b.respond("一", "c")
    assert mem.store == {}
    restarted = make_bot(llm, mem, db)
    restarted.chronicler.catch_up()
    assert list(mem.store.values()) == [["一"]]
    restarted.chronicler.catch_up()
    assert list(mem.store.values()) == [["一"]]  # 已整理過的不會重做


def test_existing_database_is_upgraded_without_reprocessing(db):
    import sqlite3

    old = sqlite3.connect(db)
    old.executescript(
        """
        CREATE TABLE stories (id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, title TEXT NOT NULL, card TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '', summarized_upto INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
        CREATE TABLE messages (id INTEGER PRIMARY KEY, story_id INTEGER NOT NULL, role TEXT NOT NULL,
            text TEXT NOT NULL, created_at REAL NOT NULL);
        INSERT INTO stories (id, chat_id, title, card, created_at) VALUES (1, 'c', 't', '{"cast": []}', 0);
        INSERT INTO messages (story_id, role, text, created_at) VALUES (1, 'user', 'a', 0), (1, 'assistant', 'b', 0);
        """
    )
    old.commit()
    old.close()
    store = StoryStore(db)
    assert store.get(1).memorized_upto == 2 and store.pending_memory() == []
    StoryStore(db)  # 再開一次不會出錯
    store.record_turn(1, "c", "d")
    assert store.pending_memory() == [("c", 1)]
    assert [m.text for _, m in store.unmemorized(1, 10)] == ["c", "d"]


def test_summarizing_also_files_a_chapter_that_later_turns_recall(llm, mem, db):
    b = make_bot(llm, mem, db, turns=1)
    b.respond("/new 王城", "c")
    for s in ["一", "二"]:
        b.respond(s, "c")
    sid = b.stories.active("c").id
    assert mem.chapters == {("c", sid): ["章節1"]}
    # 章節紀錄寫的是被併入提要的那段原文
    assert "[玩家] 一" in llm.chapter_prompts[0] and "二" not in llm.chapter_prompts[0]
    b.respond("三", "c")
    latest = llm.history[-1].text
    assert "<相關章節" in latest and "- 章節1" in latest and latest.endswith("三")
    assert latest.index("<相關章節") < latest.index("<相關記憶")
    assert "相關章節" not in llm.system


def test_no_chapter_lookup_before_the_first_summary(bot, llm, mem):
    mem.search_chapters = lambda *a, **k: pytest.fail("還沒摘要過，不該找章節")
    bot.respond("/new 王城", "c")
    bot.respond("一", "c")


def test_with_memories_blocks():
    assert st.with_memories("嗨", [], []) == "嗨"
    assert st.with_memories("嗨", ["甲"]).endswith("</相關記憶>\n\n嗨")
    only_chapters = st.with_memories("嗨", [], ["乙"])
    assert "- 乙" in only_chapters and "相關記憶" not in only_chapters and only_chapters.endswith("嗨")


def test_add_npc(bot, llm):
    bot.respond("/new 王城", "c")
    assert "新角色加入：吟遊詩人" in bot.respond("/addnpc 神秘詩人", "c").beats[0].text
    bot.respond("你好", "c")
    assert "【吟遊詩人】" in llm.system
    llm.resp = "[吟遊詩人] 「♪」"
    assert bot.respond("唱首歌", "c").beats == [Beat("吟遊詩人", "「♪」")]
    llm.npc_name = "公主"
    assert "已經有叫「公主」" in bot.respond("/addnpc 另一個公主", "c").beats[0].text


def test_story_survives_restart(llm, mem, db):
    b = make_bot(llm, mem, db)
    b.respond("/new 王城", "c")
    b.respond("第一句", "c")
    b.respond("/addnpc 詩人", "c")

    b2 = make_bot(llm, mem, db)
    b2.respond("第二句", "c")
    assert texts(llm.history) == [STORY_START, CARD["opening_scene"], "第一句", REPLY, "第二句"]
    assert "【吟遊詩人】" in llm.system


def test_memories_injected_only_into_latest_message(bot, llm):
    bot.respond("/new 王城", "c")
    bot.respond("我叫阿明", "c")
    bot.respond("還記得我嗎", "c")
    assert "- 我叫阿明" in llm.history[-1].text
    assert llm.history[-3].text == "我叫阿明"
    assert "<相關記憶" not in llm.system


def test_summarize_compresses_old_turns(llm, mem, db):
    b = make_bot(llm, mem, db, turns=1)  # 保留 2 則原文，超過 4 則就摘要
    b.respond("/new 王城", "c")
    for s in ["一", "二"]:
        b.respond(s, "c")
    assert llm.summaries == 1
    assert b.stories.active("c").summary == "摘要1"
    assert "前情提要：\n摘要1\n\n" in b.respond("/recap", "c").beats[0].text
    b.respond("三", "c")
    assert "<前情提要>\n摘要1" in llm.system
    assert texts(llm.history) == ["二", REPLY, "三"]


def test_stories_and_switch_are_isolated(bot, llm, mem):
    bot.respond("/new 第一個", "c")
    bot.respond("故事一的事", "c")
    bot.respond("/new 第二個", "c")
    assert bot.respond("/recap", "c").beats[0].text.endswith("》劇情還不長，還沒有前情提要\n\n還沒有記住的事")
    listing = bot.respond("/switch", "c").beats[0].text
    assert "　1." in listing and "▶2." in listing and "公主、宰相" in listing
    assert "已切換" in bot.respond("/switch 1", "c").beats[0].text
    assert bot.respond("/recap", "c").beats[0].text.endswith("\n\n故事記得：\n- 故事一的事")
    assert "正確的編號" in bot.respond("/switch 9", "c").beats[0].text
    assert plain(bot.respond("/switch", "other").beats) == [NO_STORY]


def test_recap_is_shown_when_the_memories_cannot_be_read(bot, mem, monkeypatch):
    bot.respond("/new 王城", "c")

    def broken(chat_id, story_id):
        raise RuntimeError("qdrant down")

    monkeypatch.setattr(mem, "list", broken)
    text = bot.respond("/recap", "c").beats[0].text
    assert "還沒有前情提要" in text and "讀不到" in text and "還沒有記住的事" not in text


@pytest.mark.parametrize("old, new", [("/list", "/play"), ("/stories", "/switch"), ("/memory", "/recap")])
def test_merged_commands_still_work_under_their_old_names(bot, old, new):
    bot.respond("/new 王城", "c")
    assert bot.respond(old, "c") == bot.respond(new, "c")
    assert f"{old} " not in HELP_TEXT


def test_failed_turns_are_not_saved(bot, llm, mem):
    bot.respond("/new 王城", "c")
    llm.err = RuntimeError("boom")
    assert "暫時無法回應" in bot.respond("a", "c").beats[0].text
    llm.err = Refused()
    assert "沒辦法寫" in bot.respond("b", "c").beats[0].text
    assert mem.store == {}
    llm.err = None
    bot.respond("c", "c")
    assert texts(llm.history) == [STORY_START, CARD["opening_scene"], "c"]


def test_legacy_single_character_card(db):
    import sqlite3

    StoryStore(db)
    legacy = json.dumps({"title": "舊", "name": "莉莉絲", "relationship": "朋友", "world": "森林"}, ensure_ascii=False)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO stories (id, chat_id, title, card, created_at) VALUES (1, 'c', '舊', ?, 0)", (legacy,))
    s = StoryStore(db).get(1)
    assert s.card.names() == ["莉莉絲"] and s.card.world == "森林"
    assert s.card.cast[0]["relationship_to_user"] == "朋友"


@pytest.mark.parametrize(
    "text,want",
    [
        ("[旁白] a\n[公主] 「b」\nc", [Beat("旁白", "a"), Beat("公主", "「b」\nc")]),
        ("沒有標籤", [Beat("旁白", "沒有標籤")]),
        ("[玩家] 我說話\n[路人] 嗨", [Beat("旁白", "我說話\n嗨")]),
        ("【公主】「全形標籤」\n[公主] 「合併」", [Beat("公主", "「全形標籤」\n「合併」")]),
    ],
)
def test_parse_script(text, want):
    assert st.parse_script(text, ["公主", "宰相"]) == want




def test_http_endpoints(tmp_path):
    settings = Settings(
        llm_provider="claude", llm_model=None, llm_api_key=None, llm_effort=None, history_turns=10,
        memory_enabled=False, memory_llm_model=None, data_dir=Path(tmp_path),
        discord_token=None,
    )

    class Dummy:
        pass

    client = TestClient(create_app(settings, bot=Dummy()))
    assert client.get("/healthz").status_code == 200
    assert client.post("/callback", content="{}").status_code in (404, 405)  # LINE webhook 已移除


def test_memory_waits_until_chat_is_idle(llm, mem, db):
    timers = ManualTimers()
    b = build_bot(llm, StoryStore(db), mem, delay=60, timer=timers)
    b.respond("/new 王城", "c")
    b.respond("一", "c")
    b.respond("二", "c")
    assert mem.store == {} and len(timers.live) == 1  # 還在聊，先不整理；後一輪重新計時
    timers.fire()
    assert list(mem.store.values()) == [["一", "二"]]  # 閒置後一次整理兩輪


def test_player_name_is_signed_into_messages(llm, mem, db):
    from line_bot.bot import Player

    b = make_bot(llm, mem, db)
    me, friend = Player("1", "Kenny"), Player("2", "小美")
    b.respond("/new 王城", "c")
    b.respond("我拔出劍", "c", player=me)
    b.respond("我躲到柱子後面", "c", player=friend)
    said = texts(llm.history)
    assert said[-3] == "Kenny：我拔出劍" and said[-1] == "小美：我躲到柱子後面"
    assert "名字：」是該玩家角色的名字" in llm.system
    # /continue 沒有玩家發言，不加署名
    b.respond("/continue", "c", player=me)
    assert texts(llm.history)[-1] == CONTINUE


def test_name_command_overrides_per_channel(llm, mem, db):
    from line_bot.bot import Player

    b = make_bot(llm, mem, db)
    me = Player("1", "Kenny")
    b.respond("/new 王城", "c")
    assert "叫「Kenny」" in b.respond("/name", "c", player=me).beats[0].text
    assert "叫你「阿明」" in b.respond("/name 阿明", "c", player=me).beats[0].text
    b.respond("早安", "c", player=me)
    assert texts(llm.history)[-1] == "阿明：早安"
    # 別的頻道不受影響
    assert "叫「Kenny」" in b.respond("/name", "other", player=me).beats[0].text
    # 重啟後仍記得
    b2 = make_bot(llm, mem, db)
    assert "叫「阿明」" in b2.respond("/name", "c", player=me).beats[0].text
    assert "改回" in b2.respond("/name 重設", "c", player=me).beats[0].text
    assert "叫「Kenny」" in b2.respond("/name", "c", player=me).beats[0].text


def test_commands_come_from_one_table(bot):
    from line_bot.bot import COMMANDS, Player, menu

    assert plain(bot.respond("/start", "telegram:1").beats) == [HELP_TEXT]
    me = Player("7", "kenny")
    assert plain(bot.respond("/whoami", "c", player=me).beats) == ["名稱：kenny\nID：7"]
    assert plain(bot.respond("/avatar 公主", "telegram:1").beats) == ["這個指令只在 Discord 有效"]
    assert "用法" in plain(bot.respond("/portrait 公主", "telegram:1").beats)[0]
    # 選單只放有說明、這個平台可用的指令
    assert "avatar" in {c.name for c in menu("discord")} and "avatar" not in {c.name for c in menu("telegram")}
    assert "whoami" not in {c.name for c in menu("telegram")}
    for c in COMMANDS.values():
        if c.help:
            assert f"/{c.name}" in HELP_TEXT


@pytest.mark.parametrize(
    "text, name, arg",
    [
        ("/new 我是騎士\n公主\n\n宰相  兩格", "new", "我是騎士\n公主\n\n宰相  兩格"),
        ("/new\n我是騎士", "new", "我是騎士"),
        ("/play\u30002", "play", "2"),
        ("help", "help", ""),
        ("說明", "help", ""),
        ("/help 我", "help", "我"),
        ("help me", None, ""),
        ("help\n我快淹死了", None, ""),
        ("說明\u3000一下", None, ""),
        ("早安", None, ""),
        ("", None, ""),
    ],
    ids=[
        "many-lines", "newline", "full-width-space", "bare-help", "bare-chinese", "slash-with-text",
        "bare-with-text", "bare-then-newline", "bare-then-full-width-space", "story", "empty",
    ],
)
def test_command_is_told_apart_from_the_story(text, name, arg):
    from line_bot.bot import command_in

    cmd, rest = command_in(text)
    assert (cmd and cmd.name, rest) == (name, arg)


def test_command_names_do_not_clash_with_discord():
    """Discord 內建的指令由它自己處理，同名的文字不會傳到 bot。"""
    from line_bot.bot import COMMANDS

    built_in = {
        "ban", "gif", "giphy", "kick", "leave", "me", "msg", "nick", "shrug", "spoiler",
        "tableflip", "tenor", "thread", "timeout", "tts", "unflip",
    }
    assert built_in.isdisjoint(COMMANDS)


def test_store_reads_the_current_recap_watermark(db):
    from line_bot.card import Card

    store = StoryStore(db)
    s = store.start("c", Card("t", "", "", ({"name": "久遠"},), "[久遠] 開場"))
    store.record_turn(s.id, "a", "b")
    (opening_id, _), *_ = store.unsummarized(s.id)
    store.update_summary(s.id, "摘要", opening_id)
    # s 是摘要前拿到的快照；讀取以資料庫裡的進度為準
    assert s.summarized_upto == 0
    assert [m.text for _, m in store.unsummarized(s.id)] == ["a", "b"]


def test_restart_replaces_the_story_in_one_step(db):
    from line_bot.card import Card

    store = StoryStore(db)
    old = store.start("c", Card("t", "", "", ({"name": "久遠"},), "[久遠] 開場"))
    store.record_turn(old.id, "a", "b")
    new = store.restart(old)
    assert store.get(old.id) is None and store.active("c") == new
    assert [s.id for s in store.list("c")] == [new.id]
    assert [m.text for _, m in store.unsummarized(new.id)] == ["[久遠] 開場"]


def test_recap_and_recent_messages_are_read_together(db):
    from line_bot.card import Card

    store = StoryStore(db)
    s = store.start("c", Card("t", "", "", ({"name": "久遠"},), "[久遠] 開場"))
    store.record_turn(s.id, "a", "b")
    (opening_id, _), *_ = store.unsummarized(s.id)
    store.update_summary(s.id, "摘要", opening_id)
    story, rows = store.active_with_recent("c")
    assert story.summary == "摘要" and [m.text for _, m in rows] == ["a", "b"]
    assert store.active_with_recent("other") == (None, [])


def test_restart_fills_in_a_missing_card_title(db):
    import sqlite3

    StoryStore(db)
    card = json.dumps({"title": "", "cast": [{"name": "久遠"}], "opening_scene": ""}, ensure_ascii=False)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO stories (id, chat_id, title, card, created_at) VALUES (1, 'c', '未命名', ?, 0)", (card,))
        conn.execute("INSERT INTO active_story (chat_id, story_id) VALUES ('c', 1)")
    store = StoryStore(db)
    new = store.restart(store.get(1))
    assert new.title == "未命名" and new.card.intro("重新開始").startswith("《未命名》")


def test_story_database_from_before_stages_is_upgraded(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    story = StoryStore(path).start("c", Card.from_dict(CARD))
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE messages DROP COLUMN stage")
    store = StoryStore(path)
    [(reply_id, reply)] = store.active_with_recent("c")[1]
    assert store.stage_before(story.id, reply_id + 1) is None and store.active("c").card == story.card
    store.set_stage(reply_id, reply.text, {"place": "a hall"})
    assert StoryStore(path).stage_before(story.id, reply_id + 1) == {"place": "a hall"}
