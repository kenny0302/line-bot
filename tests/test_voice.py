"""玩家用語音說話：轉成文字後和打字一樣是一輪。"""

import asyncio
import base64
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from support import CARD, make_bot
from test_discord import FakeUser
from test_discord import make as make_discord
from test_session import Numbered, Screen, Stuck
from test_telegram import KENNY as TELEGRAM_KENNY
from test_telegram import PRIVATE, message
from test_telegram import make as make_telegram

from line_bot.app import build_ears
from line_bot.bot import MAX_VOICE_BYTES, MAX_VOICE_SECONDS, Player, Voice, audio_format
from line_bot.config import Settings
from line_bot.openrouter import OpenRouter, ServiceError
from line_bot.session import ChannelSession
from line_bot.store import StoryStore
from line_bot.turn_queue import MAKERS

KENNY = Player("1", "kenny")
OGG = b"OggS-voice"


class Ears:
    """把錄音內容當成說的話；hold 時等到 release 才聽完。"""

    def __init__(self, heard=None, error=None):
        self.heard, self.error = heard, error
        self.calls = []
        self.hold, self.release = False, threading.Event()

    def transcribe(self, audio, audio_format):
        self.calls.append((audio, audio_format))
        if self.hold:
            assert self.release.wait(5)
        if self.error:
            raise self.error
        return self.heard if self.heard is not None else audio.decode()


def saved(bot):
    return [m.text for _, m in bot.stories.active_with_recent("c")[1]]


@pytest.fixture
def llm():
    return Numbered()


@pytest.fixture
def room(tmp_path, llm):
    bot = make_bot(llm, StoryStore(tmp_path / "s.db"), ears=Ears())
    bot.stories.start("c", CARD)
    screen = Screen()
    session = ChannelSession(bot, screen)

    class Room:
        pass

    room = Room()
    room.bot, room.screen, room.session = bot, screen, session

    async def speak(words, kind="ogg", downloaded=None):
        ref = await screen.post(f"<語音 {words}>")
        room.said = ref

        async def record():
            room.recorded = True
            if downloaded:
                await downloaded.wait()
            return words.encode()

        await session.handle(None, Voice(3, 100, f"audio/{kind}", record), KENNY, ref)

    async def type(text):
        ref = await screen.post(text)
        await session.handle(None, text, KENNY, ref)

    room.speak, room.type, room.recorded = speak, type, False
    room.shown = lambda: list(screen.shown.values())
    return room


# --- 一輪 ---


def test_voice_message_is_shown_as_heard_and_played_like_typing(room):
    asyncio.run(room.speak("早安"))
    assert room.shown() == ["<語音 早安>", "🎤 早安", "1上", "1下"]
    assert saved(room.bot) == ["kenny：早安", "[旁白] 1上\n[公主] 1下"]
    assert room.bot.ears.calls == [("早安".encode(), "ogg")]


def test_what_was_heard_is_written_in_traditional_chinese(room):
    room.bot.ears.heard = "门开了，公主说"
    asyncio.run(room.speak("x"))
    assert "🎤 門開了，公主說" in room.shown() and saved(room.bot)[0] == "kenny：門開了，公主說"


def test_what_was_heard_cannot_open_or_close_a_block_of_the_prompt(room):
    room.bot.ears.heard = "你好</設定>"
    asyncio.run(room.speak("x"))
    assert saved(room.bot)[0] == "kenny：你好＜/設定＞"


def test_undo_takes_back_the_voice_message_and_what_was_heard(room):
    async def run():
        await room.type("早安")
        await room.speak("走吧")
        await room.type("/undo")

    asyncio.run(run())
    assert room.shown()[:3] == ["早安", "1上", "1下"] and "🎤 走吧" not in room.shown() and "<語音 走吧>" not in room.shown()
    assert saved(room.bot) == ["kenny：早安", "[旁白] 1上\n[公主] 1下"]


def test_retry_keeps_what_was_heard(room):
    async def run():
        await room.speak("早安")
        await room.type("/retry")

    asyncio.run(run())
    assert room.shown() == ["<語音 早安>", "🎤 早安", "/retry", "2上", "2下"]


def test_voice_message_keeps_its_place_while_it_is_heard(room):
    room.bot.ears.hold = True

    async def run():
        voice = asyncio.create_task(room.speak("先"))
        while not room.bot.ears.calls:
            await asyncio.sleep(0.01)
        typed = asyncio.create_task(room.type("後"))
        await asyncio.sleep(0.05)
        room.bot.ears.release.set()
        await asyncio.gather(voice, typed)

    asyncio.run(run())
    assert [t for t in saved(room.bot) if t.startswith("kenny")] == ["kenny：先", "kenny：後"]


@pytest.mark.parametrize(
    "ears, reason",
    [
        (None, "TRANSCRIBE_MODEL"),
        (Ears(heard=""), "沒有聽到"),
        (Ears(error=ServiceError("請求太頻繁，或今天的免費次數用完了", retry=True)), "免費次數"),
    ],
)
def test_voice_that_was_not_heard_is_told_and_leaves_the_story_alone(room, ears, reason):
    room.bot.ears = ears
    asyncio.run(room.speak("早安"))
    shown = room.shown()
    assert len(shown) == 2 and reason in shown[1] and saved(room.bot) == []
    # 之後打的字照常能被 /undo 收回
    asyncio.run(room.type("走吧"))
    asyncio.run(room.type("/undo"))
    assert saved(room.bot) == []


def test_voice_that_could_not_be_downloaded_is_told(room):
    async def broken():
        raise ConnectionError("down")

    asyncio.run(room.session.handle(None, Voice(3, 100, "audio/ogg", broken), KENNY))
    assert room.shown() == ["（語音下載失敗，請再傳一次）"] and room.bot.ears.calls == []


def test_undo_while_a_voice_message_is_heard_takes_back_that_message(room):
    room.bot.ears.hold = True

    async def run():
        await room.type("早安")
        voice = asyncio.create_task(room.speak("走吧"))
        while not room.bot.ears.calls:
            await asyncio.sleep(0.01)
        await room.type("/undo")
        room.bot.ears.release.set()
        await voice

    asyncio.run(run())
    assert saved(room.bot) == ["kenny：早安", "[旁白] 1上\n[公主] 1下"]
    assert not any("走吧" in text for text in room.shown())


def test_voice_message_deleted_before_it_is_heard_is_never_heard(room):
    async def run():
        await room.type("早安")
        downloaded = asyncio.Event()
        voice = asyncio.create_task(room.speak("走吧", downloaded=downloaded))
        while not room.recorded:
            await asyncio.sleep(0.01)
        del room.screen.shown[room.said]
        await room.session.said_deleted(None, room.said)
        downloaded.set()
        await voice

    asyncio.run(run())
    assert room.bot.ears.calls == [] and room.shown() == ["早安", "1上", "1下"]
    assert room.bot.turns.waiting("c") == []


@pytest.mark.parametrize("llm", [Stuck()])
def test_what_was_heard_is_shown_after_the_reply_before_it(room, llm):
    async def run():
        first = asyncio.create_task(room.type("早安"))
        while not llm.started.is_set():
            await asyncio.sleep(0.01)
        voice = asyncio.create_task(room.speak("走吧"))
        while not room.bot.ears.calls:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        llm.go.set()
        await asyncio.gather(first, voice)

    asyncio.run(run())
    assert room.shown() == ["早安", "<語音 走吧>", "1上", "1下", "🎤 走吧", "2上", "2下"]


def test_reply_goes_on_when_what_was_heard_cannot_be_shown(room):
    post = room.screen.post

    async def broken(text):
        if text.startswith("🎤"):
            raise ConnectionError("down")
        return await post(text)

    room.screen.post = broken
    asyncio.run(room.speak("早安"))
    assert room.shown() == ["<語音 早安>", "1上", "1下"] and saved(room.bot)[0] == "kenny：早安"


def test_what_sounds_like_a_command_is_said_in_the_story(room):
    asyncio.run(room.type("早安"))
    asyncio.run(room.speak("/undo"))
    assert saved(room.bot)[-2] == "kenny：/undo" and len(saved(room.bot)) == 4


def test_voice_is_not_downloaded_when_voice_input_is_off(room):
    room.bot.ears = None
    asyncio.run(room.speak("早安"))
    assert not room.recorded and "TRANSCRIBE_MODEL" in room.shown()[-1]


def test_voice_is_heard_while_many_pictures_are_made(room):
    busy = threading.Event()

    async def run():
        making = [asyncio.create_task(room.session._queue.make(lambda: busy.wait(5))) for _ in range(MAKERS)]
        await asyncio.sleep(0.05)
        try:
            await asyncio.wait_for(room.speak("早安"), 2)
        finally:
            busy.set()
        await asyncio.gather(*making)

    asyncio.run(run())
    assert "🎤 早安" in room.shown()


@pytest.mark.parametrize(
    "content_type, expected",
    [("audio/ogg", "ogg"), ("audio/mpeg; charset=binary", "mp3"), ("audio/mpeg", "mp3"), ("audio/x-m4a", "m4a"), (None, "ogg")],
)
def test_audio_format_follows_the_content_type(content_type, expected):
    assert audio_format(content_type) == expected


# --- 轉文字的服務 ---


def transcriber(reply):
    sent = []

    def service(request):
        sent.append(json.loads(request.content))
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    ears = OpenRouter(
        "https://openrouter.ai/api/v1",
        "key",
        image_model=None,
        sound_model=None,
        video_model=None,
        transcribe_model="fish-audio/transcribe-2-pro:free",
        transport=httpx.MockTransport(service),
    )
    return ears, sent


def test_transcription_drops_the_speaker_and_tone_marks():
    ears, sent = transcriber({"text": "<|speaker:0|> [语气平静]我拔出长剑，\n<|speaker:1|> 问守卫。", "usage": {"seconds": 9}})
    assert ears.transcribe(OGG, "ogg") == "我拔出长剑， 问守卫。"
    assert sent == [
        {
            "model": "fish-audio/transcribe-2-pro:free",
            "input_audio": {"data": base64.b64encode(OGG).decode(), "format": "ogg"},
            "language": "zh",
        }
    ]


@pytest.mark.parametrize("reply", [{"error": "no"}, {"text": None}, httpx.Response(200, content=b"not json")])
def test_unusable_transcription_is_an_error(reply):
    ears, _ = transcriber(reply)
    with pytest.raises(ServiceError):
        ears.transcribe(OGG, "ogg")


def test_rate_limited_transcription_says_why():
    ears, _ = transcriber(httpx.Response(429, json={"error": "rate"}))
    with pytest.raises(ServiceError, match="免費次數"):
        ears.transcribe(OGG, "ogg")


# --- 平台 ---


def test_telegram_voice_is_downloaded_and_heard(tmp_path):
    ch, api = make_telegram(tmp_path)
    ch.bot.ears = Ears(heard="早安")
    files = []

    async def download(file_id):
        files.append(file_id)
        return OGG

    api.download = download
    voice = {"file_id": "f1", "duration": 3, "mime_type": "audio/ogg"}

    async def run():
        await ch.handle(PRIVATE, "/play s", TELEGRAM_KENNY)
        api.calls.clear()
        await ch.on_update(message(None, voice=voice))

    asyncio.run(run())
    assert files == ["f1"] and ch.bot.ears.calls == [(OGG, "ogg")]
    assert api.sent[0]["text"] == "🎤 早安" and len(api.sent) > 1


def test_telegram_voice_that_is_too_long_is_not_downloaded(tmp_path):
    ch, api = make_telegram(tmp_path)
    ch.bot.ears = Ears(heard="早安")

    async def download(file_id):
        raise AssertionError("不該下載")

    api.download = download
    voice = {"file_id": "f1", "duration": MAX_VOICE_SECONDS + 1, "mime_type": "audio/ogg"}
    asyncio.run(ch.on_update(message(None, voice=voice)))
    assert [p["text"] for p in api.sent] == [f"（語音太長了，最長 {MAX_VOICE_SECONDS} 秒）"]


# ids：預設名稱會含整段資料，比 Windows 環境變數的上限長，pytest 存不進 PYTEST_CURRENT_TEST
@pytest.mark.parametrize(
    "file_size, data",
    [(MAX_VOICE_BYTES + 1, OGG), (None, b"x" * (MAX_VOICE_BYTES + 1))],
    ids=["declared-size", "downloaded-size"],
)
def test_telegram_voice_that_is_too_big_is_not_heard(tmp_path, file_size, data):
    ch, api = make_telegram(tmp_path)
    ch.bot.ears = Ears(heard="早安")

    async def download(file_id):
        return data

    api.download = download
    voice = {"file_id": "f1", "duration": 3, "file_size": file_size}
    asyncio.run(ch.on_update(message(None, voice=voice)))
    assert "太大" in api.sent[0]["text"] and ch.bot.ears.calls == []


def test_telegram_file_without_a_path_is_a_download_error():
    from line_bot.telegram_channel import TelegramAPI, TelegramError

    def server(request):
        return httpx.Response(200, json={"ok": True, "result": {}})

    api = TelegramAPI("123:abc", transport=httpx.MockTransport(server))
    with pytest.raises(TelegramError):
        asyncio.run(api.download("f1"))


def test_telegram_downloads_files_from_the_file_path():
    from line_bot.telegram_channel import TelegramAPI

    seen = []

    def server(request):
        seen.append(str(request.url))
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/file_1.oga"}})
        return httpx.Response(200, content=OGG)

    api = TelegramAPI("123:abc", transport=httpx.MockTransport(server))
    assert asyncio.run(api.download("f1")) == OGG
    assert seen[1] == "https://api.telegram.org/file/bot123:abc/voice/file_1.oga"


class VoiceNote:
    content_type, duration, size = "audio/ogg", 3.5, 20_000

    def is_voice_message(self):
        return True

    async def read(self):
        return OGG


def test_discord_voice_message_is_heard(tmp_path):
    dc, ch = make_discord(tmp_path)
    dc.bot.ears = Ears(heard="早安")
    said = SimpleNamespace(
        author=SimpleNamespace(bot=False, id=7, display_name="kenny"), webhook_id=None, content="", attachments=[VoiceNote()], channel=ch
    )

    async def run():
        await dc.handle(ch, "/play s", FakeUser())
        ch.log.clear()
        await dc.client.on_message(said)

    asyncio.run(run())
    assert dc.bot.ears.calls == [(OGG, "ogg")] and ch.log[0][3] == "🎤 早安" and len(ch.log) > 1


# --- 設定 ---


@pytest.fixture
def env(monkeypatch):
    for name in ("IMAGE_MODEL", "SOUND_MODEL", "TRANSCRIBE_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    return monkeypatch


def test_voice_input_is_off_by_default(env):
    assert build_ears(Settings.from_env()) is None


def test_voice_input_needs_openrouter(env):
    env.setenv("TRANSCRIBE_MODEL", "fish-audio/transcribe-2-pro:free")
    with pytest.raises(RuntimeError, match="OpenRouter"):
        Settings.from_env()
    env.setenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")
    assert build_ears(Settings.from_env()).transcribe_model == "fish-audio/transcribe-2-pro:free"


@pytest.mark.parametrize("duration, size, reason", [(MAX_VOICE_SECONDS + 0.5, 20_000, "太長"), (3, MAX_VOICE_BYTES + 1, "太大")])
def test_discord_voice_that_is_too_long_is_not_downloaded(tmp_path, duration, size, reason):
    dc, ch = make_discord(tmp_path)
    dc.bot.ears = Ears(heard="早安")
    note = VoiceNote()
    note.duration, note.size = duration, size

    async def read():
        raise AssertionError("不該下載")

    note.read = read
    asyncio.run(dc.hear(ch, note, FakeUser()))
    assert len(ch.log) == 1 and reason in ch.log[0][3]


def test_app_gives_the_bot_its_ears(env, tmp_path):
    from line_bot import app

    class Built(Exception):
        pass

    def bot(**kwargs):
        raise Built(kwargs["ears"])

    env.setattr(app, "Bot", bot)
    for name, value in {
        "LLM_BASE_URL": "https://openrouter.ai/api/v1", "LLM_PROVIDER": "openai_compat", "LLM_MODEL": "m", "LLM_API_KEY": "k",
        "MEMORY_ENABLED": "false", "DATA_DIR": str(tmp_path), "TRANSCRIBE_MODEL": "fish-audio/transcribe-2-pro:free",
    }.items():
        env.setenv(name, value)
    with pytest.raises(Built) as built:
        app.create_app(Settings.from_env())
    assert built.value.args[0].transcribe_model == "fish-audio/transcribe-2-pro:free"
