"""/image 與 /sound：把上一段回覆做成圖片或語音。"""

import asyncio
import base64
import json
import threading

import httpx
import pytest
from support import fail_on, make_bot
from test_discord import FakeUser
from test_discord import make as make_discord
from test_session import CARD, Numbered, Screen
from test_telegram import KENNY as TELEGRAM_KENNY
from test_telegram import PRIVATE
from test_telegram import make as make_telegram

from line_bot.app import build_studio
from line_bot.bot import NO_REPLY, NO_STORY, Kind, Player
from line_bot.card import Card
from line_bot.config import Settings
from line_bot.llm import Message, Refused
from line_bot.media import (
    NARRATOR_VOICE,
    VOICES,
    Line,
    Media,
    MediaError,
    MediaKind,
    Studio,
    reading_lines,
)
from line_bot.session import ChannelSession
from line_bot.store import StoryStore
from line_bot.telegram_channel import Target, TelegramAPI

KENNY = Player("1", "kenny")
PNG, MP3 = b"\x89PNG...", b"ID3..."
RECENT = [
    Message("assistant", "[旁白] 開場。"),
    Message("user", "kenny：早安"),
    Message("assistant", "[旁白] 夜深了。\n[公主] （轉過身）「哼。」"),
]
PRINCESS = Card.from_dict({**CARD.to_dict(), "cast": [{"name": "公主", "description": "銀色長髮，傲嬌"}]})


class Writer:
    def __init__(self, reply="A silver-haired princess turns away at night."):
        self.reply, self.prompts = reply, []

    def chat(self, system, history):
        self.prompts.append(history[-1].text)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class Director:
    """配音導演的替身：記下提示詞，依序回傳寫好的配音稿；用完後重複最後一份。"""

    def __init__(self, *scripts):
        self.scripts, self.prompts = list(scripts), []

    def structured(self, system, prompt, schema):
        self.prompts.append(prompt)
        script = self.scripts.pop(0) if len(self.scripts) > 1 else self.scripts[0]
        if isinstance(script, Exception):
            raise script
        return script


def directed(*lines):
    """lines 是每句的（日文、語氣、聲音編號）。"""
    return {"lines": [{"number": i, "text": t, "tone": tone, "voice": v} for i, (t, tone, v) in enumerate(lines, 1)]}


HMPH = directed(("ふん。", "haughty and clipped", 2))


class Service:
    """OpenRouter 的替身：記下請求，回傳指定的回應。"""

    def __init__(self, *, status=200, error=None, image=None):
        self.status, self.error, self.image, self.requests = status, error, image, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.path, json.loads(request.content), request.headers["authorization"]))
        if self.error:
            raise self.error
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": self.status, "message": "no"}})
        if request.url.path.endswith("/images"):
            image = self.image or {"b64_json": base64.b64encode(PNG).decode(), "media_type": "image/png"}
            return httpx.Response(200, json={"data": [image]})
        return httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"})


def studio(service=None, writer=None, **kw):
    models = {"image_model": "draw", "sound_model": "speak"} | kw
    return Studio(
        "https://openrouter.ai/api/v1", "key", writer or Writer(), transport=httpx.MockTransport(service or Service()), **models
    )


def test_picture_is_drawn_from_a_written_description():
    service, writer = Service(), Writer()
    media = studio(service, writer).picture(PRINCESS, RECENT)
    assert media == Media(MediaKind.IMAGE, PNG, "scene.png")
    assert service.requests == [("/api/v1/images", {"model": "draw", "prompt": writer.reply}, "Bearer key")]
    before, passage = writer.prompts[0].split("<這一段>")
    # 要畫的只有最後一段，前面的對話是前文；外貌來自設定
    assert "夜深了" in passage and "夜深了" not in before
    assert "早安" in before and "銀色長髮" in before


def test_reading_mixes_a_chinese_narrator_with_a_japanese_character():
    service, director = Service(), Director(HMPH)
    media, casting = studio(service, director).reading(PRINCESS, RECENT)
    assert media == Media(MediaKind.SOUND, MP3, "scene.mp3")
    assert casting == {"公主": VOICES[1].id}
    body = {
        "model": "speak",
        "input": [
            {"text": "夜深了。\n公主轉過身。", "voice": NARRATOR_VOICE},
            {"text": "ふん。", "voice": VOICES[1].id, "instructions": "haughty and clipped"},
        ],
        "response_format": "mp3",
    }
    assert service.requests == [("/api/v1/audio/speech", body, "Bearer key")]
    # 翻譯時看得到角色設定、前文，以及要翻的那幾句
    assert "銀色長髮，傲嬌" in director.prompts[0] and "早安" in director.prompts[0]
    assert "<對白>\n1. 公主：哼。\n</對白>" in director.prompts[0]


def test_narrator_uses_the_configured_voice():
    service = Service()
    studio(service, Director(HMPH), narrator_voice="teller").reading(PRINCESS, RECENT)
    assert [turn["voice"] for turn in service.requests[0][1]["input"]] == ["teller", VOICES[1].id]


def test_narration_alone_needs_no_translation():
    director = Director(HMPH)
    _, casting = studio(writer=director).reading(PRINCESS, RECENT[:1])
    assert casting == {} and director.prompts == []


@pytest.mark.parametrize(
    ("reply", "lines"),
    [
        # 動作與引號外的敘述由旁白唸，角色只唸對白
        ("[公主] （轉過身。）「哼。」她笑了「早」", [(None, "公主轉過身。"), ("公主", "哼。"), (None, "她笑了。"), ("公主", "早")]),
        # 已經有主詞就不再加名字；對白裡的動作也拿出來
        ("[公主] （她臉紅）「我（小聲）才沒有」", [(None, "她臉紅。"), ("公主", "我"), (None, "公主小聲。"), ("公主", "才沒有")]),
        # 沒有引號時整段是對白
        ("[公主] (點頭) 好啊！", [(None, "公主點頭。"), ("公主", "好啊！")]),
        # 語音模型會當成指示的符號、以及沒有字可唸的段落都拿掉
        ("[旁白] *風聲* 有人[小聲]說（遠處）話\n[公主] 「……」", [(None, "風聲 有人小聲說遠處話")]),
    ],
)
def test_who_reads_what(reply, lines):
    assert reading_lines(PRINCESS, reply) == [Line(*line) for line in lines]


SISTERS = Card.from_dict({**CARD.to_dict(), "cast": [{"name": n, "description": "x"} for n in ("久遠", "凜", "管家")]})
BOTH = [Message("assistant", "[久遠] 「早。」\n[凜] 「哼。」\n[久遠] 「走吧。」")]


def voices_used(card, script):
    service = Service()
    _, casting = studio(service, Director(script)).reading(card, BOTH)
    return [turn["voice"] for turn in service.requests[0][1]["input"]], casting


def three(久遠, 凜, 久遠again=None):
    return directed(("おはよう。", "gentle", 久遠), ("ふん。", "sharp", 凜), ("いこう。", "gentle", 久遠again or 久遠))


def test_each_character_keeps_one_voice_of_their_own():
    first, second = VOICES[0].id, VOICES[1].id
    # 模型替兩個人選了同一個聲音：後面的換成同性別還沒用過的；同一個人選了兩個：以第一句為準
    used, casting = voices_used(SISTERS, three(久遠=1, 凜=1, 久遠again=3))
    assert used == [first, second, first]
    # 存進故事之後，模型再選別的也不會變
    again, changed = voices_used(SISTERS.with_voices(casting), three(久遠=3, 凜=3))
    assert again == used and changed == {}


def test_saved_voice_wins_when_two_readings_chose_at_the_same_time():
    card = SISTERS.with_voices({"久遠": "first"}).with_voices({"久遠": "second", "凜": "v"})
    assert card.voices() == {"久遠": "first", "凜": "v"}


def test_new_speaker_avoids_the_voices_already_taken():
    used, casting = voices_used(SISTERS.with_voices({"久遠": VOICES[2].id}), three(久遠=1, 凜=3))
    assert used == [VOICES[2].id, VOICES[0].id, VOICES[2].id] and casting == {"凜": VOICES[0].id}


@pytest.mark.parametrize("cast", [{"久遠": 0, "凜": 99}, {"久遠": "1", "凜": None}])
def test_unusable_choice_of_voice_still_gives_everyone_their_own(cast):
    used, _ = voices_used(SISTERS, three(**cast))
    assert used[0] == used[2] != used[1]


def test_voice_is_shared_with_the_same_gender_when_all_are_taken():
    women = {f"女{i}": v.id for i, v in enumerate(VOICES) if v.gender == "女"}
    cast = [{"name": n, "description": "x"} for n in [*women, "久遠", "凜"]]
    card = Card.from_dict({**CARD.to_dict(), "cast": cast}).with_voices(women)
    _, casting = voices_used(card, three(久遠=2, 凜=7))
    assert casting == {"久遠": VOICES[1].id, "凜": VOICES[6].id}


@pytest.mark.parametrize(
    "bad",
    [
        ConnectionError("overloaded"),
        {"lines": []},
        {"lines": [{"number": 1, "text": "ふん。"}]},
        directed(("……", "sharp", 1)),
        directed(("別以為我會因此感謝你", "sharp", 1)),
        directed((None, "sharp", 1)),
    ],
)
def test_bad_translation_is_tried_again_and_never_spoken(bad):
    service = Service()
    studio(service, Director(bad, HMPH)).reading(PRINCESS, RECENT)
    assert service.requests[0][1]["input"][1]["text"] == "ふん。"

    service = Service()
    with pytest.raises(MediaError, match="翻譯成功"):
        studio(service, Director(bad)).reading(PRINCESS, RECENT)
    assert service.requests == []


@pytest.mark.parametrize("numbers", [(2, 3, 4), (2, 2, 1), (None, None, None)])
def test_lines_are_matched_by_order_when_the_model_misnumbers_them(numbers):
    script = three(久遠=1, 凜=2)
    for line, number in zip(script["lines"], numbers, strict=True):
        line["number"] = number
    service = Service()
    studio(service, Director(script)).reading(SISTERS, BOTH)
    assert [turn["text"] for turn in service.requests[0][1]["input"]] == ["おはよう。", "ふん。", "いこう。"]


@pytest.mark.parametrize("count", [2, 4])
def test_script_with_missing_or_extra_lines_is_not_spoken(count, caplog):
    with pytest.raises(MediaError, match="翻譯成功"):
        studio(writer=Director(directed(*[("はい。", "", 1)] * count))).reading(SISTERS, BOTH)
    assert f"要 3 句，拿到 {count} 句" in caplog.text


def test_short_line_without_kana_is_accepted():
    service = Service()
    studio(service, Director(directed(("大丈夫。", "calm", 1)))).reading(PRINCESS, RECENT)
    assert service.requests[0][1]["input"][1]["text"] == "大丈夫。"


def test_refused_translation_is_not_tried_again():
    director = Director(Refused("no"))
    with pytest.raises(MediaError, match="沒辦法唸"):
        studio(writer=director).reading(PRINCESS, RECENT)
    assert len(director.prompts) == 1


def test_reply_with_nothing_to_read():
    with pytest.raises(MediaError, match="沒有可以唸"):
        studio().reading(PRINCESS, [Message("assistant", "[旁白] ……")])


@pytest.mark.parametrize(
    ("status", "reason"), [(402, "餘額不足"), (429, "免費次數"), (400, "內容被擋下"), (403, "內容被擋下"), (502, "稍後再試")]
)
def test_service_errors_are_explained_and_not_retried(status, reason):
    for make, writer in ((Studio.picture, Writer()), (Studio.reading, Director(HMPH))):
        service = Service(status=status)
        with pytest.raises(MediaError, match=reason):
            make(studio(service, writer), PRINCESS, RECENT)
        assert len(service.requests) == 1


def test_timeout_is_not_retried():
    service = Service(error=httpx.ReadTimeout("slow"))
    with pytest.raises(MediaError, match="稍後再試"):
        studio(service).picture(PRINCESS, RECENT)
    assert len(service.requests) == 1


@pytest.mark.parametrize("image", [{"b64_json": None}, {"url": "x"}, {"b64_json": "QQ==", "media_type": "image/svg+xml"}])
def test_unusable_image_response_is_an_error(image):
    with pytest.raises(MediaError):
        studio(Service(image=image)).picture(PRINCESS, RECENT)


def test_speech_response_that_is_not_audio_is_an_error():
    def service(request):
        return httpx.Response(200, json={"error": "no"})

    with pytest.raises(MediaError):
        studio(service, Director(HMPH)).reading(PRINCESS, RECENT)


@pytest.mark.parametrize("reply", [Refused("no"), ConnectionError("down"), ""])
def test_nothing_is_drawn_or_paid_for_without_a_description(reply):
    service = Service()
    with pytest.raises(MediaError):
        studio(service, Writer(reply)).picture(PRINCESS, RECENT)
    assert service.requests == []


@pytest.mark.parametrize("first", [ConnectionError("overloaded"), ""])
def test_description_is_tried_again_before_giving_up(first):
    class Flaky(Writer):
        def chat(self, system, history):
            self.reply = "A lighthouse." if self.prompts else first
            return super().chat(system, history)

    service = Service()
    studio(service, Flaky()).picture(PRINCESS, RECENT)
    assert [body["prompt"] for _, body, _ in service.requests] == ["A lighthouse."]


def test_each_model_is_enabled_separately():
    service = Service()
    with pytest.raises(MediaError, match="IMAGE_MODEL"):
        studio(service, image_model=None).picture(PRINCESS, RECENT)
    with pytest.raises(MediaError, match="SOUND_MODEL"):
        studio(service, sound_model=None).reading(PRINCESS, RECENT)
    assert service.requests == []


# --- 指令 ---


class FakeStudio:
    """做出來的檔案內容就是那段回覆；hold 時等到 release 才做好。"""

    def __init__(self):
        self.hold, self.error, self.casting = False, None, {}
        self.started, self.release = threading.Event(), threading.Event()

    def make(self, kind, recent):
        self.started.set()
        if self.hold:
            assert self.release.wait(5)
        if self.error:
            raise self.error
        return Media(kind, recent[-1].text.encode(), "scene")


@pytest.fixture
def fake(monkeypatch):
    made = FakeStudio()
    monkeypatch.setattr(Studio, "picture", lambda self, card, recent: made.make(MediaKind.IMAGE, recent))
    monkeypatch.setattr(Studio, "reading", lambda self, card, recent: (made.make(MediaKind.SOUND, recent), made.casting))
    return made


class Gallery(Screen):
    async def send_media(self, place, media, sent):
        sent.append(await self.post(f"{media.kind.value}<{media.data.decode()[5:7]}>"))


@pytest.fixture
def room(tmp_path, fake):
    """一個開著《王城》的聊天室；say 送出一句話並回傳畫面。"""
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"), studio=studio())
    bot.stories.start("c", CARD)
    screen = Gallery()
    session = ChannelSession(bot, screen)

    class Room:
        async def type(self, text):
            """玩家自己打的訊息也在畫面上。"""
            ref = await screen.post(text)
            await session.handle(None, text, KENNY, ref)

        def say(self, *texts):
            async def run():
                for text in texts:
                    await self.type(text)

            asyncio.run(run())
            return list(screen.shown.values())

    r = Room()
    r.bot, r.screen, r.session, r.studio = bot, screen, session, fake
    return r


def story(bot):
    return [m.text for _, m in bot.stories.active_with_recent("c")[1]]


def test_commands_depict_the_last_reply_without_changing_the_story(room):
    room.say("早安", "走吧")
    before = story(room.bot)
    assert room.say("/image", "/sound")[-4:] == ["/image", "圖片<2上>", "/sound", "語音<2上>"]
    assert story(room.bot) == before


def test_opening_can_be_depicted(room):
    room.bot.stories.start("c", Card.from_dict({**CARD.to_dict(), "opening_scene": "[旁白] 開場"}))
    assert room.say("/image") == ["/image", "圖片<開場>"]


def test_undo_takes_the_picture_back_with_the_turn(room):
    room.say("早安", "走吧", "/image")
    assert room.say("/undo") == ["早安", "1上", "1下", "/image", "/undo", "（已收回上一輪，故事回到那句話之前）"]


def test_retry_takes_back_the_picture_of_the_replaced_reply(room):
    room.say("早安", "/image")
    assert room.say("/retry") == ["早安", "/image", "/retry", "2上", "2下"]


def test_deleting_the_command_afterwards_leaves_the_story_alone(room):
    room.say("早安", "/image")
    before = story(room.bot)
    command = next(ref for ref, text in room.screen.shown.items() if text == "/image")
    asyncio.run(room.session.said_deleted(None, command))
    assert story(room.bot) == before


def while_making(room, then, command="/image"):
    """送出 command，做到一半時執行 then，再讓它做完。"""
    room.studio.hold = True

    async def run():
        task = asyncio.create_task(room.type(command))
        await asyncio.to_thread(room.studio.started.wait, 5)
        await then()
        room.studio.release.set()
        await task

    asyncio.run(run())
    return list(room.screen.shown.values())


def test_story_goes_on_while_the_picture_is_made(room):
    room.say("早安")
    assert while_making(room, lambda: room.type("走吧")) == ["早安", "1上", "1下", "/image", "走吧", "2上", "2下", "圖片<1上>"]


@pytest.mark.parametrize("command", ["/undo", "/retry"])
def test_picture_of_a_reply_that_is_gone_is_not_sent(room, command):
    room.say("早安")
    shown = while_making(room, lambda: room.type(command))
    assert not any("圖片" in text for text in shown)


def test_deleting_the_command_while_it_is_made_cancels_only_the_picture(room):
    room.say("早安")
    before = story(room.bot)

    async def delete():
        ref = next(ref for ref, text in room.screen.shown.items() if text == "/image")
        del room.screen.shown[ref]
        await room.session.said_deleted(None, ref)

    assert while_making(room, delete) == ["早安", "1上", "1下"]
    assert story(room.bot) == before


def test_voices_are_saved_without_undoing_changes_made_meanwhile(room):
    room.say("早安")
    room.studio.casting = {"公主": "v1"}
    card = room.bot.stories.active("c").card

    async def add_npc():
        room.bot.stories.update_card(room.bot.stories.active("c").id, card.with_npc({"name": "宰相", "description": "腹黑"}))

    while_making(room, add_npc, "/sound")
    card = room.bot.stories.active("c").card
    assert card.names() == ["公主", "宰相"] and card.voices() == {"公主": "v1"}
    # 重新開始時沿用
    room.say("/restart 確定")
    assert room.bot.stories.active("c").card.voices() == {"公主": "v1"}


def test_failure_is_told_to_the_player(room):
    room.say("早安")
    room.studio.error = MediaError("圖片沒有做出來：OpenRouter 的餘額不足")
    assert room.say("/image")[-1] == "（圖片沒有做出來：OpenRouter 的餘額不足）"


def test_player_is_told_when_the_file_cannot_be_sent(room):
    room.say("早安")
    room.screen.send_media = fail_on(room.screen.send_media, 1)
    assert "傳不出去" in room.say("/image")[-1]


def test_without_a_story_a_reply_or_a_studio(tmp_path, fake):
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"), studio=studio())
    assert bot.respond("/image", "c").beats[0].text == NO_STORY
    bot.stories.start("c", CARD)
    assert bot.respond("/image", "c").beats[0].text == NO_REPLY
    bot.studio = None
    reply = bot.respond("/sound", "c")
    assert reply.kind is Kind.NOTICE and "沒有開啟" in reply.beats[0].text


# --- 平台 ---


def test_telegram_uploads_photo_and_voice_to_the_topic():
    seen = []

    def server(request):
        seen.append((request.url.path.rsplit("/", 1)[-1], request.headers["content-type"], request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(seen)}})

    api = TelegramAPI("token", transport=httpx.MockTransport(server))

    async def run():
        for field in ("photo", "voice"):
            file = ("scene.x", b"DATA")
            await api.call("send", files={field: file}, **Target(42, 9, False).params())

    asyncio.run(run())
    for (_, content_type, body), field in zip(seen, ("photo", "voice"), strict=True):
        assert content_type.startswith("multipart/form-data")
        assert f'name="{field}"; filename="scene.x"'.encode() in body and b"DATA" in body
        assert b'name="chat_id"\r\n\r\n42\r\n' in body and b'name="message_thread_id"\r\n\r\n9\r\n' in body


def test_telegram_sends_media_and_undo_deletes_it(tmp_path, fake):
    ch, api = make_telegram(tmp_path)
    ch.bot.studio = studio()
    call = api.call

    async def with_ids(method, **params):
        result = await call(method, **params)
        return {"message_id": {"sendPhoto": 901, "sendVoice": 902}[method]} if method in ("sendPhoto", "sendVoice") else result

    api.call = with_ids

    async def run():
        for text in ("/play s", "早安", "/image", "/sound", "/undo"):
            await ch.handle(PRIVATE, text, TELEGRAM_KENNY)

    asyncio.run(run())
    uploads = [(m, list(p["files"])) for m, p in api.calls if "files" in p]
    assert uploads == [("sendPhoto", ["photo"]), ("sendVoice", ["voice"])]
    assert {901, 902} <= {i for p in api.deleted for i in p["message_ids"]}


def test_discord_sends_media_as_a_file(tmp_path, fake):
    dc, ch = make_discord(tmp_path)
    dc.bot.studio = studio()
    files = []
    send = ch.send

    async def with_file(text=None, file=None):
        if file:
            files.append((file.filename, file.fp.read()))
        return await send(text)

    ch.send = with_file

    async def run():
        for text in ("/play s", "/image"):
            await dc.handle(ch, text, FakeUser())

    asyncio.run(run())
    assert files == [("scene", "[久遠] 開場".encode())]


# --- 設定 ---


@pytest.fixture
def env(monkeypatch):
    for name in ("IMAGE_MODEL", "SOUND_MODEL", "SOUND_VOICE", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    return monkeypatch


def test_media_is_off_by_default(env):
    assert build_studio(Settings.from_env(), None) is None


def test_media_needs_openrouter(env):
    env.setenv("SOUND_MODEL", "fish-audio/s3-pro:free")
    with pytest.raises(RuntimeError, match="OpenRouter"):
        Settings.from_env()


def test_sound_needs_fish_audio(env):
    env.setenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
    env.setenv("SOUND_MODEL", "heygen/heygen-voice-1-turbo:free")
    with pytest.raises(RuntimeError, match="Fish Audio"):
        Settings.from_env()


def test_media_settings_reach_the_studio(env):
    env.setenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
    env.setenv("LLM_API_KEY", "key")
    env.setenv("SOUND_MODEL", "fish-audio/s3-pro:free")

    class Provider:
        def for_background(self, model):
            return Writer()

    made = build_studio(Settings.from_env(), Provider())
    with pytest.raises(MediaError, match="IMAGE_MODEL"):
        made.picture(PRINCESS, RECENT)
