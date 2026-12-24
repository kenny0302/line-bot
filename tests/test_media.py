"""/image、/sound 與 /video：把上一段回覆做成圖片、語音或影片。"""

import asyncio
import base64
import io
import json
import threading
from pathlib import Path

import httpx
import pytest
from PIL import Image
from support import fail_on, make_bot
from test_discord import FakeUser
from test_discord import make as make_discord
from test_session import CARD, Numbered, Screen
from test_telegram import KENNY as TELEGRAM_KENNY
from test_telegram import PRIVATE
from test_telegram import make as make_telegram

from line_bot import avatars
from line_bot.app import build_studio
from line_bot.bot import NO_REPLY, NO_STORY, Kind, Player
from line_bot.card import PLAYER, Card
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
from line_bot.turn import Cancelled, Turn
from line_bot.turn_queue import MAKERS, WORKERS

KENNY = Player("1", "kenny")
PNG, MP3 = b"\x89PNG...", b"ID3..."
RECENT = [
    Message("assistant", "[旁白] 開場。"),
    Message("user", "kenny：早安"),
    Message("assistant", "[旁白] 夜深了。\n[公主] （轉過身）「哼。」"),
]
LOOK = "a young woman with long silver hair and a white dress"
SLEEVES = "light-skinned hands, the cuffs of a gray hoodie"
# 玩家的樣子已經決定好的故事
DRESSED = CARD.to_dict() | {"user_look": SLEEVES}
PRINCESS = Card.from_dict({**DRESSED, "cast": [{"name": "公主", "description": "銀色長髮，傲嬌", "look": LOOK}]})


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


def person(character, position="in the center", state="turns away, both hands empty"):
    return {"character": character, "position": position, "state": state}


PLACE = {"place": "a castle hall at night", "camera": "medium shot"}
SCENE = PLACE | {"people": [person(1)]}


class Kept:
    """委託人的替身：把決定好的聲音、外觀、立繪補在設定上；claimed 是佔用了幾支影片。"""

    def __init__(self, card, *, cancel_at=None):
        self.card, self.claimed, self.cancel_at = card, 0, cancel_at
        self.last = None

    def keep(self, traits):
        self.card = self.card.with_traits(traits)
        return self.card

    def check(self):
        """第 cancel_at 次要花錢之前，玩家收回了指令。"""
        if self.cancel_at is not None:
            self.cancel_at -= 1
            if self.cancel_at <= 0:
                raise Cancelled()

    def stage(self):
        return self.last

    def keep_stage(self, stage):
        self.last = stage

    def claim(self):
        self.claimed += 1

    def release(self):
        self.claimed -= 1


NIGHT = ("夜が更けた。公主が振り向く。", "calm and slow", 0)
# RECENT 最後一則的配音稿：旁白一句，公主一句
HMPH = directed(NIGHT, ("ふん。", "haughty and clipped", 2))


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


@pytest.fixture(autouse=True)
def portraits(tmp_path, monkeypatch):
    """每個測試自己的立繪目錄；公主已經有立繪的檔案。"""
    folder = tmp_path / "portraits"
    folder.mkdir()
    monkeypatch.setattr("test_media.PORTRAITS", folder)
    return folder


PORTRAITS = None


def studio(service=None, writer=None, **kw):
    models = {"image_model": "draw", "sound_model": "speak", "portrait_dir": PORTRAITS, "stage_dir": PORTRAITS / "stages", "film_dir": PORTRAITS / "films"} | kw
    return Studio(
        "https://openrouter.ai/api/v1",
        "key",
        writer or Director(SCENE),
        transport=httpx.MockTransport(service or Service()),
        **models,
    )


def read(made, card, recent):
    """回傳（語音, 這次替角色決定的聲音）。"""
    kept = Kept(card)
    media = made.reading(card, recent, kept)
    return media, {name: voice for name, voice in kept.card.voices().items() if name not in card.voices()}


def jpg(size=(300, 400), color="red", kind="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, kind)
    return buf.getvalue()


def url(data, kind="jpeg"):
    return {"type": "image_url", "image_url": {"url": f"data:image/{kind};base64,{base64.b64encode(data).decode()}"}}


def test_picture_is_drawn_from_the_portrait_and_a_written_scene():
    service, director = Service(), Director(SCENE)
    (PORTRAITS / "p.jpg").write_bytes(jpg())
    card = PRINCESS.with_fields("公主", portrait="p.jpg")
    media = studio(service, director).picture(card, RECENT, Kept(card))
    assert media == Media(MediaKind.IMAGE, PNG, "scene.png")
    [(path, body, key)] = service.requests
    assert (path, body["model"], key) == ("/api/v1/images", "draw", "Bearer key")
    assert body["input_references"] == [url(jpg())]
    assert f"In the center: the person in reference image 1, {LOOK}." in body["prompt"]
    assert "turns away" in body["prompt"] and "a castle hall at night" in body["prompt"]
    before, passage = director.prompts[0].split("<這一段>")
    # 要畫的只有最後一段，前面的對話是前文；外觀來自角色卡
    assert "夜深了" in passage and "夜深了" not in before
    assert "早安" in before and f"1. 公主：{LOOK}" in passage


def test_narrator_and_character_both_speak_japanese_in_their_own_voices():
    service, director = Service(), Director(HMPH)
    media, casting = read(studio(service, director), PRINCESS, RECENT)
    assert media == Media(MediaKind.SOUND, MP3, "scene.mp3")
    assert casting == {"公主": VOICES[1].id}
    body = {
        "model": "speak",
        "input": [
            {"text": NIGHT[0], "voice": NARRATOR_VOICE, "instructions": "calm and slow"},
            {"text": "ふん。", "voice": VOICES[1].id, "instructions": "haughty and clipped"},
        ],
        "response_format": "mp3",
    }
    assert service.requests == [("/api/v1/audio/speech", body, "Bearer key")]
    # 翻譯時看得到角色設定、前文，以及要翻的那幾句
    assert "銀色長髮，傲嬌" in director.prompts[0] and "早安" in director.prompts[0]
    assert "<對白>\n1. 旁白：夜深了。 公主轉過身。\n2. 公主：哼。\n</對白>" in director.prompts[0]


def test_narrator_uses_the_configured_voice():
    service = Service()
    read(studio(service, Director(HMPH), narrator_voice="teller"), PRINCESS, RECENT)
    assert [turn["voice"] for turn in service.requests[0][1]["input"]] == ["teller", VOICES[1].id]


def test_narration_alone_is_read_in_japanese_by_the_narrator():
    service = Service()
    # 模型替旁白填了角色的聲音編號也不採用
    read(studio(service, Director(directed(("幕が上がる。", "calm", 1)))), PRINCESS, RECENT[:1])
    assert service.requests[0][1]["input"] == [{"text": "幕が上がる。", "voice": NARRATOR_VOICE, "instructions": "calm"}]


def test_voice_the_model_gives_the_narrator_is_still_free_for_a_character():
    _, casting = read(studio(writer=Director(directed(("夜が更けた。", "calm", 2), ("ふん。", "sharp", 2)))), PRINCESS, RECENT)
    assert casting == {"公主": VOICES[1].id}


def test_narrator_shares_no_voice_with_the_characters():
    assert NARRATOR_VOICE not in {v.id for v in VOICES}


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


SISTERS = Card.from_dict({**DRESSED, "cast": [{"name": n, "description": "x"} for n in ("久遠", "凜", "管家")]})
BOTH = [Message("assistant", "[久遠] 「早。」\n[凜] 「哼。」\n[久遠] 「走吧。」")]


def spoken(casting):
    return {name: {"voice": voice} for name, voice in casting.items()}


def voices_used(card, script):
    service = Service()
    _, casting = read(studio(service, Director(script)), card, BOTH)
    return [turn["voice"] for turn in service.requests[0][1]["input"]], casting


def three(久遠, 凜, 久遠again=None):
    return directed(("おはよう。", "gentle", 久遠), ("ふん。", "sharp", 凜), ("いこう。", "gentle", 久遠again or 久遠))


def test_each_character_keeps_one_voice_of_their_own():
    first, second = VOICES[0].id, VOICES[1].id
    # 模型替兩個人選了同一個聲音：後面的換成同性別還沒用過的；同一個人選了兩個：以第一句為準
    used, casting = voices_used(SISTERS, three(久遠=1, 凜=1, 久遠again=3))
    assert used == [first, second, first]
    # 存進故事之後，模型再選別的也不會變
    again, changed = voices_used(SISTERS.with_traits(spoken(casting)), three(久遠=3, 凜=3))
    assert again == used and changed == {}


def test_saved_voice_wins_when_two_readings_chose_at_the_same_time():
    card = SISTERS.with_traits(spoken({"久遠": "first"})).with_traits(spoken({"久遠": "second", "凜": "v"}))
    assert card.voices() == {"久遠": "first", "凜": "v"}


def test_new_speaker_avoids_the_voices_already_taken():
    used, casting = voices_used(SISTERS.with_traits(spoken({"久遠": VOICES[2].id})), three(久遠=1, 凜=3))
    assert used == [VOICES[2].id, VOICES[0].id, VOICES[2].id] and casting == {"凜": VOICES[0].id}


@pytest.mark.parametrize("cast", [{"久遠": 0, "凜": 99}, {"久遠": "1", "凜": None}])
def test_unusable_choice_of_voice_still_gives_everyone_their_own(cast):
    used, _ = voices_used(SISTERS, three(**cast))
    assert used[0] == used[2] != used[1]


def test_voice_is_shared_with_the_same_gender_when_all_are_taken():
    women = {f"女{i}": v.id for i, v in enumerate(VOICES) if v.gender == "女"}
    cast = [{"name": n, "description": "x"} for n in [*women, "久遠", "凜"]]
    card = Card.from_dict({**DRESSED, "cast": cast}).with_traits(spoken(women))
    _, casting = voices_used(card, three(久遠=2, 凜=7))
    assert casting == {"久遠": VOICES[1].id, "凜": VOICES[6].id}


@pytest.mark.parametrize(
    "bad",
    [
        ConnectionError("overloaded"),
        {"lines": []},
        {"lines": [{"number": 1, "text": "ふん。"}]},
        directed(NIGHT, ("……", "sharp", 1)),
        # 只有一句沒有翻：其他句的假名蓋不過去
        directed(NIGHT, ("別以為我會因此感謝你", "sharp", 1)),
        directed(("夜深了，公主慢慢地轉過身。", "calm", 0), ("ふん。", "sharp", 1)),
        # 人名的「・」「ー」不算假名
        directed(("艾莉絲・布萊克慢慢地走過來。", "calm", 0), ("ふん。", "sharp", 1)),
        # 每句都短，合起來才看得出沒有翻
        directed(("夜深了。", "calm", 0), ("別感謝我。", "sharp", 1)),
        directed(NIGHT, (None, "sharp", 1)),
    ],
)
def test_bad_translation_is_tried_again_and_never_spoken(bad):
    service = Service()
    read(studio(service, Director(bad, HMPH)), PRINCESS, RECENT)
    assert service.requests[0][1]["input"][1]["text"] == "ふん。"

    service = Service()
    with pytest.raises(MediaError, match="翻譯成功"):
        read(studio(service, Director(bad)), PRINCESS, RECENT)
    assert service.requests == []


@pytest.mark.parametrize("numbers", [(2, 3, 4), (2, 2, 1), (None, None, None)])
def test_lines_are_matched_by_order_when_the_model_misnumbers_them(numbers):
    script = three(久遠=1, 凜=2)
    for line, number in zip(script["lines"], numbers, strict=True):
        line["number"] = number
    service = Service()
    read(studio(service, Director(script)), SISTERS, BOTH)
    assert [turn["text"] for turn in service.requests[0][1]["input"]] == ["おはよう。", "ふん。", "いこう。"]


@pytest.mark.parametrize("count", [2, 4])
def test_script_with_missing_or_extra_lines_is_not_spoken(count, caplog):
    with pytest.raises(MediaError, match="翻譯成功"):
        read(studio(writer=Director(directed(*[("はい。", "", 1)] * count))), SISTERS, BOTH)
    assert f"要 3 句，拿到 {count} 句" in caplog.text


@pytest.mark.parametrize("line", ["大丈夫。", "前進！前進！前進！", "……大丈夫……、大丈夫。", "I love you, baby."])
def test_japanese_line_without_kana_is_accepted(line):
    service = Service()
    read(studio(service, Director(directed(NIGHT, (line, "calm", 1)))), PRINCESS, RECENT)
    assert service.requests[0][1]["input"][1]["text"] == line


def test_refused_translation_is_not_tried_again():
    director = Director(Refused("no"))
    with pytest.raises(MediaError, match="沒辦法唸"):
        read(studio(writer=director), PRINCESS, RECENT)
    assert len(director.prompts) == 1


def test_reply_with_nothing_to_read():
    with pytest.raises(MediaError, match="沒有可以唸"):
        read(studio(), PRINCESS, [Message("assistant", "[旁白] ……")])


@pytest.mark.parametrize(
    ("status", "reason"), [(402, "餘額不足"), (429, "免費次數"), (400, "內容被擋下"), (403, "內容被擋下"), (502, "稍後再試")]
)
def test_service_errors_are_explained_and_not_retried(status, reason):
    (PORTRAITS / "p.jpg").write_bytes(jpg())
    card = PRINCESS.with_fields("公主", portrait="p.jpg")
    for make, writer in ((Studio.picture, Director(SCENE)), (Studio.reading, Director(HMPH))):
        service = Service(status=status)
        with pytest.raises(MediaError, match=reason):
            make(studio(service, writer), card, RECENT, Kept(card))
        assert len(service.requests) == 1


def test_timeout_is_not_retried():
    service = Service(error=httpx.ReadTimeout("slow"))
    with pytest.raises(MediaError, match="稍後再試"):
        studio(service).picture(PRINCESS, RECENT, Kept(PRINCESS))
    assert len(service.requests) == 1


@pytest.mark.parametrize("image", [{"b64_json": None}, {"url": "x"}, {"b64_json": "QQ==", "media_type": "image/svg+xml"}])
def test_unusable_image_response_is_an_error(image):
    with pytest.raises(MediaError):
        studio(Service(image=image)).picture(PRINCESS, RECENT, Kept(PRINCESS))


def test_speech_response_that_is_not_audio_is_an_error():
    def service(request):
        return httpx.Response(200, json={"error": "no"})

    with pytest.raises(MediaError):
        read(studio(service, Director(HMPH)), PRINCESS, RECENT)


BAD_SCENES = [
    ConnectionError("overloaded"),
    {},
    SCENE | {"place": ""},
    SCENE | {"people": [person(2)]},
    SCENE | {"people": [person("1")]},
    SCENE | {"people": [person(1), person(1, "on the left")]},
    SCENE | {"people": [person(1, state="公主 turns away")]},
    SCENE | {"people": [person(1, position="")]},
]


@pytest.mark.parametrize("bad", BAD_SCENES)
def test_bad_scene_is_written_again_and_never_paid_for(bad):
    service = Service()
    studio(service, Director(bad, SCENE), portrait_dir=ready()).picture(OWNED, RECENT, Kept(OWNED))
    assert len(service.requests) == 1
    service = Service()
    with pytest.raises(MediaError, match="描述"):
        studio(service, Director(bad), portrait_dir=ready()).picture(OWNED, RECENT, Kept(OWNED))
    assert service.requests == []


def test_refused_scene_is_not_written_again():
    director = Director(Refused("no"))
    with pytest.raises(MediaError, match="沒辦法畫"):
        studio(writer=director).picture(PRINCESS, RECENT, Kept(PRINCESS))
    assert len(director.prompts) == 1


# --- 固定的外觀與立繪 ---

OWNED = PRINCESS.with_fields("公主", portrait="p.jpg")


def ready():
    (PORTRAITS / "p.jpg").write_bytes(jpg())
    return PORTRAITS


def looks(*texts):
    return {"looks": [{"number": 9, "look": text} for text in texts]}


NEW_CAST = Card.from_dict({**DRESSED, "cast": [{"name": n, "description": "x"} for n in ("久遠", "凜")]})
BOTH_SCENE = PLACE | {"people": [person(2, "on the left."), person(1, "on the right"), person(0, "behind", "An old man")]}


class Painter(Service):
    """每張圖的顏色都不同，看得出哪張是哪張；第 fail_at 張畫不出來。"""

    def __init__(self, fail_at=None):
        super().__init__()
        self.fail_at = fail_at

    def __call__(self, request):
        self.status = 402 if len(self.requests) + 1 == self.fail_at else 200
        color = (len(self.requests) * 40, 0, 0)
        self.image = {"b64_json": base64.b64encode(jpg(color=color, kind="PNG")).decode(), "media_type": "image/png"}
        return super().__call__(request)


def test_picture_leaves_the_players_look_undecided():
    ready()
    card = OWNED.with_fields(PLAYER, look="")
    kept, director = Kept(card), Director(SCENE)
    studio(writer=director).picture(card, RECENT, kept)
    assert kept.card.user_look == "" and len(director.prompts) == 1


def test_looks_and_portraits_are_decided_once_and_reused():
    service, director = Painter(), Director(looks("a tall woman", "a short girl."), BOTH_SCENE)
    kept = Kept(NEW_CAST)
    studio(service, director).picture(NEW_CAST, RECENT, kept)
    assert kept.card.looks() == {"久遠": "a tall woman", "凜": "a short girl"}
    assert "<要寫的角色>\n1. 久遠\n2. 凜\n</要寫的角色>" in director.prompts[0]
    first, second, scene = (body for _, body, _ in service.requests)
    # 先照出場順序各畫一張立繪，再把立繪當成參考圖；不在名單上的人沒有立繪
    assert "a short girl" in first["prompt"] and "a tall woman" in second["prompt"]
    files = [(PORTRAITS / kept.card.portraits()[name]).read_bytes() for name in ("凜", "久遠")]
    assert files[0] != files[1] and scene["input_references"] == [url(f) for f in files]
    assert "On the left: the person in reference image 1, a short girl." in scene["prompt"]
    assert "On the right: the person in reference image 2, a tall woman." in scene["prompt"]
    assert "Behind: An old man" in scene["prompt"]

    service = Painter()
    studio(service, Director(BOTH_SCENE)).picture(kept.card, RECENT, kept)
    assert [body["input_references"] for _, body, _ in service.requests] == [scene["input_references"]]


def test_portrait_already_paid_for_is_kept_when_a_later_step_fails():
    kept = Kept(NEW_CAST)
    with pytest.raises(MediaError, match="餘額"):
        studio(Painter(fail_at=2), Director(looks("a", "b"), BOTH_SCENE)).picture(NEW_CAST, RECENT, kept)
    assert list(kept.card.portraits()) == ["凜"]
    service = Painter()
    studio(service, Director(BOTH_SCENE)).picture(kept.card, RECENT, kept)
    assert len(service.requests) == 2


def test_portrait_saved_by_another_command_meanwhile_wins():
    (PORTRAITS / "other.jpg").write_bytes(jpg(color="blue"))

    class Race(Kept):
        def keep(self, traits):
            self.card = self.card.with_fields("公主", portrait="other.jpg")
            return super().keep(traits)

    service = Painter()
    studio(service).picture(PRINCESS, RECENT, Race(PRINCESS))
    assert service.requests[-1][1]["input_references"] == [url(jpg(color="blue"))]


def test_lost_portrait_is_drawn_again_under_the_same_name():
    service, kept = Painter(), Kept(OWNED)
    studio(service).picture(OWNED, RECENT, kept)
    assert len(service.requests) == 2 and (PORTRAITS / "p.jpg").exists() and kept.card.portraits() == {"公主": "p.jpg"}


def test_uploaded_portrait_needs_no_written_look():
    card = OWNED.with_fields("公主", look="")
    service, director = Service(), Director(SCENE)
    studio(service, director, portrait_dir=ready()).picture(card, RECENT, Kept(card))
    assert len(director.prompts) == 1 and "1. 公主：（外觀以立繪為準）" in director.prompts[0]
    assert "the person in reference image 1. Keep the face" in service.requests[0][1]["prompt"]


@pytest.mark.parametrize("bad", [ConnectionError("x"), {}, looks("a"), looks("a", ""), looks("a", "高個子"), looks("a", None)])
def test_bad_looks_are_written_again_and_never_kept(bad):
    kept = Kept(NEW_CAST)
    studio(Painter(), Director(bad, looks("a", "b"), BOTH_SCENE)).picture(NEW_CAST, RECENT, kept)
    assert kept.card.looks() == {"久遠": "a", "凜": "b"}
    service, kept = Service(), Kept(NEW_CAST)
    with pytest.raises(MediaError, match="外觀"):
        studio(service, Director(bad)).picture(NEW_CAST, RECENT, kept)
    assert service.requests == [] and kept.card == NEW_CAST


def test_portrait_that_is_not_an_image_is_not_kept():
    kept = Kept(PRINCESS)
    with pytest.raises(MediaError):
        studio(Service()).picture(PRINCESS, RECENT, kept)
    assert kept.card == PRINCESS and list(PORTRAITS.iterdir()) == []


def test_each_model_is_enabled_separately():
    service = Service()
    with pytest.raises(MediaError, match="IMAGE_MODEL"):
        studio(service, image_model=None).picture(PRINCESS, RECENT, Kept(PRINCESS))
    with pytest.raises(MediaError, match="SOUND_MODEL"):
        read(studio(service, sound_model=None), PRINCESS, RECENT)
    assert service.requests == []


def test_unexpected_trouble_is_still_told_to_the_player(monkeypatch):
    def broken(lines):
        raise KeyError("bug")

    made = studio(writer=Director(HMPH))
    monkeypatch.setattr(made._service, "speak", broken)
    with pytest.raises(MediaError, match="語音沒有做出來"):
        read(made, PRINCESS, RECENT)


@pytest.mark.parametrize(("make", "writer"), [(Studio.picture, SCENE), (Studio.reading, HMPH)])
def test_command_taken_back_before_paying_costs_nothing(make, writer):
    (PORTRAITS / "p.jpg").write_bytes(jpg())
    card, service = PRINCESS.with_fields("公主", portrait="p.jpg"), Service()
    with pytest.raises(Cancelled):
        make(studio(service, Director(writer)), card, RECENT, Kept(card, cancel_at=1))
    assert service.requests == []


# --- 指令 ---


class FakeStudio:
    """做出來的檔案內容就是那段回覆；hold 時等到 release 才做好。kept 是存下聲音之後拿回來的設定。"""

    def __init__(self):
        self.hold, self.error, self.casting, self.count, self.kept = False, None, {}, 0, None
        self.started, self.release = threading.Event(), threading.Event()

    def make(self, kind, recent, keep):
        self.count += 1
        self.started.set()
        if self.hold:
            assert self.release.wait(5)
        if self.casting:
            self.kept = keep(spoken(self.casting))
        if self.error:
            raise self.error
        return Media(kind, recent[-1].text.encode(), "scene")


@pytest.fixture
def fake(monkeypatch):
    made = FakeStudio()
    monkeypatch.setattr(Studio, "picture", lambda self, card, recent, commission: made.make(MediaKind.IMAGE, recent, commission.keep))
    monkeypatch.setattr(Studio, "reading", lambda self, card, recent, commission: made.make(MediaKind.SOUND, recent, commission.keep))
    monkeypatch.setattr(Studio, "film", lambda self, card, recent, commission: made.make(MediaKind.VIDEO, recent, commission.keep))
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


def test_picture_is_of_the_reply_before_it_even_when_that_one_is_still_waiting(room):
    async def run():
        await asyncio.gather(*(room.type(text) for text in ("早安", "走吧", "/image")))

    asyncio.run(run())
    assert "圖片<2上>" in room.screen.shown.values()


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


@pytest.mark.parametrize("command, made", [("/image", "圖片"), ("/sound", "語音"), ("/video", "影片")])
def test_story_goes_on_while_it_is_made(room, command, made):
    room.say("早安")

    async def go_on():
        await asyncio.wait_for(room.type("走吧"), 2)

    assert while_making(room, go_on, command) == ["早安", "1上", "1下", command, "走吧", "2上", "2下", f"{made}<1上>"]


def test_picture_still_being_sent_when_its_reply_is_replaced_is_taken_back(room):
    room.say("早安")
    post = room.screen.post

    async def run():
        sending, go = asyncio.Event(), asyncio.Event()

        async def slow(text):
            if "圖片" in text:
                sending.set()
                await go.wait()
            return await post(text)

        room.screen.post = slow
        picture = asyncio.create_task(room.type("/image"))
        await sending.wait()
        await room.type("/retry")
        go.set()
        await picture

    asyncio.run(run())
    assert list(room.screen.shown.values()) == ["早安", "/image", "/retry", "2上", "2下"]
    room.screen.post = post
    assert room.say("/undo")[:2] == ["/image", "/retry"]


def test_asking_again_for_the_same_film_leaves_room_for_others(room):
    """重複的 /video 會等第一支拍完。"""
    room.say("早安")
    room.studio.hold = True

    async def run():
        films = [asyncio.create_task(room.type("/video")) for _ in range(10)]
        while room.studio.count < 10:
            await asyncio.sleep(0.01)
        room.studio.release.set()
        await asyncio.gather(*films)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_many_pictures_at_once_hold_up_no_conversation(room):
    room.say("早安")
    room.studio.hold = True

    async def run():
        making = [asyncio.create_task(room.type("/image")) for _ in range(MAKERS + WORKERS)]
        while not room.studio.started.is_set():
            await asyncio.sleep(0.01)
        try:
            await asyncio.wait_for(room.session.handle("別的聊天", "/help", KENNY), 2)
            await asyncio.wait_for(room.type("走吧"), 2)
        finally:
            room.studio.release.set()
        await asyncio.gather(*making)

    asyncio.run(run())
    assert list(room.screen.shown.values()).count("圖片<1上>") == MAKERS + WORKERS


def test_picture_taken_back_before_its_turn_is_never_started(room):
    room.say("早安")
    room.studio.hold = True

    async def run():
        making = [asyncio.create_task(room.type("/image")) for _ in range(MAKERS + 1)]
        while room.studio.count < MAKERS:
            await asyncio.sleep(0.01)
        await room.type("/undo")
        room.studio.release.set()
        await asyncio.gather(*making)

    asyncio.run(run())
    assert room.studio.count == MAKERS and not any("圖片" in text for text in room.screen.shown.values())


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
    # 製作接下來用的也是最新的設定
    assert room.studio.kept.names() == ["公主", "宰相"]
    # 重新開始時沿用
    room.say("/restart 確定")
    assert room.bot.stories.active("c").card.voices() == {"公主": "v1"}


def test_voice_waits_while_someone_else_is_changing_the_story(room):
    room.say("早安")
    room.studio.casting = {"公主": "v1"}

    async def change_the_story():
        with room.bot._locks["c"]:
            room.studio.release.set()
            await asyncio.sleep(0.2)
            assert room.studio.kept is None

    while_making(room, change_the_story, "/sound")
    assert room.bot.stories.active("c").card.voices() == {"公主": "v1"}


def test_voice_goes_to_the_story_it_was_decided_for(room):
    """製作期間玩家開了另一個故事。"""
    room.say("早安")
    room.studio.casting = {"公主": "v1"}
    first = room.bot.stories.active("c").id

    async def open_another():
        room.bot.stories.start("c", CARD)

    while_making(room, open_another, "/sound")
    assert room.bot.stories.get(first).card.voices() == {"公主": "v1"}
    assert room.bot.stories.active("c").id != first and room.bot.stories.active("c").card.voices() == {}


def test_voice_decided_after_the_story_is_gone_is_used_this_once(room):
    room.say("早安")
    room.studio.casting = {"公主": "v1"}

    async def restart():
        room.bot.stories.restart(room.bot.stories.active("c"))

    while_making(room, restart, "/sound")
    assert room.studio.kept.voices() == {"公主": "v1"} and room.bot.stories.active("c").card.voices() == {}


def test_failure_is_told_to_the_player(room):
    room.say("早安")
    room.studio.error = MediaError("圖片沒有做出來：OpenRouter 的餘額不足")
    assert room.say("/image")[-1] == "（圖片沒有做出來：OpenRouter 的餘額不足）"


def test_player_is_told_when_the_file_cannot_be_sent(room):
    room.say("早安")
    room.screen.send_media = fail_on(room.screen.send_media, 1)
    assert "傳不出去" in room.say("/image")[-1]


@pytest.mark.parametrize("command", ["/image", "/video"])
def test_command_taken_back_while_waiting_for_the_reply_is_never_made(room, command):
    room.say("早安")
    turn = Turn()
    turn.cancel()
    assert room.bot.respond(command, "c", turn=turn).kind is Kind.CANCELLED
    assert not room.studio.started.is_set()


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
        for field in ("photo", "voice", "video"):
            file = ("scene.x", b"DATA")
            await api.call("send", files={field: file}, **Target(42, 9, False).params())

    asyncio.run(run())
    for (_, content_type, body), field in zip(seen, ("photo", "voice", "video"), strict=True):
        assert content_type.startswith("multipart/form-data")
        assert f'name="{field}"; filename="scene.x"'.encode() in body and b"DATA" in body
        assert b'name="chat_id"\r\n\r\n42\r\n' in body and b'name="message_thread_id"\r\n\r\n9\r\n' in body


def test_telegram_sends_media_and_undo_deletes_it(tmp_path, fake):
    ch, api = make_telegram(tmp_path)
    ch.bot.studio = studio()
    call = api.call

    async def with_ids(method, **params):
        result = await call(method, **params)
        ids = {"sendPhoto": 901, "sendVoice": 902, "sendVideo": 903}
        return {"message_id": ids[method]} if method in ids else result

    api.call = with_ids

    async def run():
        for text in ("/play s", "早安", "/image", "/sound", "/video", "/undo"):
            await ch.handle(PRIVATE, text, TELEGRAM_KENNY)

    asyncio.run(run())
    uploads = [(m, list(p["files"])) for m, p in api.calls if "files" in p]
    assert uploads == [("sendPhoto", ["photo"]), ("sendVoice", ["voice"]), ("sendVideo", ["video"])]
    assert {901, 902, 903} <= {i for p in api.deleted for i in p["message_ids"]}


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


def test_voice_command_lists_and_changes_voices(room):
    bot = room.bot
    listed = bot.respond("/voice", "c").beats[0].text
    assert "公主：還沒選" in listed and f"1. {VOICES[0].gender}，{VOICES[0].description}" in listed
    assert "已更新" in bot.respond("/voice 公主 3", "c").beats[0].text
    assert bot.stories.active("c").card.voices() == {"公主": VOICES[2].id}
    assert "公主：3" in bot.respond("/voice", "c").beats[0].text
    custom = "0123456789abcdef" * 2
    bot.respond(f"/voice 公主 {custom}", "c")
    assert f"公主：{custom}" in bot.respond("/voice", "c").beats[0].text
    for wrong, why in (("公主 8", "沒有「8」"), ("公主 0", "沒有「0」"), ("路人 1", "沒有「路人」")):
        assert why in bot.respond(f"/voice {wrong}", "c").beats[0].text
    assert bot.stories.active("c").card.voices() == {"公主": custom}
    assert bot.respond("/voice", "nowhere").beats[0].text == NO_STORY


def test_uploaded_portrait_replaces_the_written_look(room):
    bot = room.bot
    bot.portrait_dir = PORTRAITS
    story = bot.stories.active("c")
    bot.stories.update_card(story.id, story.card.with_traits({"公主": {"look": "old", "portrait": "old.jpg"}}))
    assert bot.set_portrait("c", "公主", jpg((3000, 1500), kind="PNG")) == "已更新「公主」的立繪"
    card = bot.stories.active("c").card
    assert card.looks() == {"公主": ""} and card.portraits()["公主"] != "old.jpg"
    with Image.open(PORTRAITS / card.portraits()["公主"]) as im:
        assert (im.format, im.size) == ("JPEG", (1024, 512))
    assert "短邊" in bot.set_portrait("c", "公主", jpg((2000, 300)))
    assert "無法讀取" in bot.set_portrait("c", "公主", b"x")
    assert "沒有「路人」" in bot.set_portrait("c", "路人", jpg())
    assert bot.stories.active("c").card == card


def test_uploading_again_repairs_a_picture_that_was_redrawn(tmp_path):
    name = avatars.keep_portrait(jpg(color="red"), tmp_path)
    original = (tmp_path / name).read_bytes()
    # 檔案遺失後，Studio 用同一個檔名補畫了一張
    avatars.portrait_jpg(jpg(color="blue"), tmp_path / name)
    assert avatars.keep_portrait(jpg(color="red"), tmp_path) == name
    assert (tmp_path / name).read_bytes() == original


@pytest.mark.parametrize("keep", [avatars.keep_avatar, avatars.keep_portrait])
def test_picture_that_fails_half_way_leaves_nothing_behind(tmp_path, monkeypatch, keep):
    def full_disk(im, path, *args, **kw):
        Path(path).write_bytes(b"half")
        raise OSError("No space left on device")

    image = jpg()
    monkeypatch.setattr(Image.Image, "save", full_disk)
    with pytest.raises(OSError):
        keep(image, tmp_path / "kept")
    assert list((tmp_path / "kept").iterdir()) == []


def test_discord_portrait_command_takes_an_attached_image(tmp_path):
    dc, ch = make_discord(tmp_path)
    dc.bot.portrait_dir = PORTRAITS
    dc.bot.stories.start("discord:42", CARD)

    class Upload:
        content_type, size = "image/jpeg", 10

        async def read(self):
            return jpg()

    asyncio.run(dc.picture("portrait", ch, "公主", [Upload()], FakeUser()))
    assert list(dc.bot.stories.active("discord:42").card.portraits()) == ["公主"]
    assert {o.name for o in dc.tree.get_command("portrait").parameters} == {"name", "image"}


@pytest.mark.parametrize(
    "content_type, size, reason", [("image/png", 9 * 1024 * 1024, "太大"), ("text/plain", 10, "用法")], ids=["too-big", "not-an-image"]
)
def test_discord_picture_that_cannot_be_used_is_not_downloaded(tmp_path, content_type, size, reason):
    dc, ch = make_discord(tmp_path)
    dc.bot.portrait_dir = PORTRAITS
    dc.bot.stories.start("discord:42", CARD)

    class Upload:
        async def read(self):
            raise AssertionError("不該下載")

    upload = Upload()
    upload.content_type, upload.size = content_type, size
    asyncio.run(dc.picture("portrait", ch, "公主", [upload], FakeUser()))
    assert len(ch.log) == 1 and reason in ch.log[0][3]
    assert dc.bot.stories.active("discord:42").card.portraits() == {}


def test_picture_goes_to_the_story_that_was_open_when_it_was_sent(tmp_path):
    dc, ch = make_discord(tmp_path)
    dc.bot.portrait_dir = tmp_path / "kept"
    before = dc.bot.stories.start("discord:42", CARD)

    class Upload:
        content_type, size = "image/jpeg", 10

        async def read(self):
            await asyncio.sleep(0.05)
            return jpg()

    async def run():
        upload = asyncio.create_task(dc.picture("portrait", ch, "公主", [Upload()], FakeUser()))
        await asyncio.sleep(0.01)
        # 圖還在下載時就換了故事
        await dc.handle(ch, "/play s", FakeUser())
        await upload

    asyncio.run(run())
    assert list(dc.bot.stories.get(before.id).card.portraits()) == ["公主"]
    assert dc.bot.stories.active("discord:42").id != before.id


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
            return Director(SCENE)

    made = build_studio(Settings.from_env(), Provider())
    with pytest.raises(MediaError, match="IMAGE_MODEL"):
        made.picture(PRINCESS, RECENT, Kept(PRINCESS))
