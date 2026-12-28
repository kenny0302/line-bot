"""/video：把上一段回覆拍成短片。花錢的步驟只在免費的步驟都成功之後才做，而且不重做。"""

import asyncio
import base64
import contextlib
import itertools
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime

import httpx
import media_support
import pytest
from media_support import (
    BASE,
    DONE,
    FILES,
    JOB,
    LOOK,
    MP3,
    OWNED,
    PLACE,
    PNG,
    PRINCESS,
    RECENT,
    SCENE,
    SISTERS,
    SLEEVES,
    Director,
    Kept,
    Service,
    drawn,
    jpg,
    new_voices,
    person,
    spoken,
    url,
)
from support import KENNY, make_bot
from test_session import Numbered, Screen

from line_bot import avatars, dub, media, openrouter, screenplay
from line_bot import bot as bot_module
from line_bot.app import build_studio
from line_bot.bot import NO_STORY, TAIWAN, Kind
from line_bot.card import PLAYER
from line_bot.config import Settings
from line_bot.figures import Spot
from line_bot.llm import Message, Refused
from line_bot.media import Media, MediaError, MediaKind
from line_bot.screenplay import FILM_SCHEMA, Stage
from line_bot.session import ChannelSession
from line_bot.store import StoryStore
from line_bot.takes import Takes
from line_bot.turn import Cancelled
from line_bot.voices import VOICES

pytestmark = pytest.mark.usefixtures("media_files")


def spot(character, position="in the center", look=""):
    return {"character": character, "position": position, "look": look}


SHOT = {
    "player": "the player's two hands hold a bowl of soup",
    "wide": True,
    "action": "She turns around.",
    "reactions": "",
    "states": ["both hands empty"],
    "moves": [],
}
BOARD = {"plan": "想一想", "place": "a castle hall at night", "same_place": False, "people": [spot(1)], "shots": [SHOT]}


def script(*lines):
    """配音稿；每一句是（日文, 聲音編號）。"""
    return {"lines": [{"number": i, "text": text, "tone": "haughty", "voice": voice} for i, (text, voice) in enumerate(lines)]}


SCRIPT = script(("ふん。", 2))


PAIR = SISTERS
for _name in SISTERS.names():
    PAIR = PAIR.with_fields(_name, portrait="p.jpg", look=f"look {len(_name)}")


def film(made, card=OWNED, recent=RECENT):
    """回傳（影片, 這次替角色決定的聲音）。"""
    kept = Kept(card)
    media = made.film(card, recent, kept)
    return media, new_voices(card, kept.card)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """不等待；每句配音固定 3 秒，換聲音、接片都只是把內容接起來。"""
    monkeypatch.setattr(media, "_sleep", lambda seconds: None)
    monkeypatch.setattr(openrouter, "_sleep", lambda seconds: None)
    monkeypatch.setattr(media, "speech_seconds", lambda speech: 3.0)
    monkeypatch.setattr(media, "dub", lambda video, takes, texts: b"+".join([video, *takes, *(t.encode() for t in texts)]))
    monkeypatch.setattr(media, "last_frame", lambda clip: PNG)
    monkeypatch.setattr(media, "join", lambda clips: b"|".join(clips))
    return monkeypatch


def studio(service=None, writer=None, **kw):
    return media_support.studio(service, writer or Director(SCRIPT, BOARD), **kw)


def test_film_shows_the_character_saying_the_line_in_their_own_voice():
    service, director = Service(), Director(SCRIPT, BOARD)
    made, casting = film(studio(service, director))
    assert made == Media(MediaKind.VIDEO, b"FILM+" + MP3 + "+哼。".encode(), "scene.mp4")
    assert casting == {"公主": VOICES[1].id}
    assert service.steps() == ["audio/speech", "images", "images", "videos", "videos/j1", "videos/j1/content"]
    line = {"text": "ふん。", "voice": VOICES[1].id, "instructions": "haughty"}
    assert service.body("audio/speech")["input"] == [line]
    assert service.body("images")["aspect_ratio"] == "16:9"
    video = service.body("videos")
    assert (video["model"], video["duration"], video["resolution"]) == ("film", 5, "480p")
    frame = video["frame_images"][0]
    assert frame["frame_type"] == "first_frame"
    assert frame["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert f"The person in the center ({LOOK}) says in Japanese, haughty: 「ふん。」" in video["prompt"]
    assert service.body("images")["input_references"] == [url(jpg())]
    assert "She turns around." in video["prompt"]
    assert "<鏡頭>\n1. 公主：「哼。」\n</鏡頭>" in director.prompts[1] and "銀色長髮" in director.prompts[1]


def test_character_in_a_film_does_not_get_the_narrators_voice():
    # 模型替公主選了 2 號，但那是 /sound 旁白的聲音
    _, casting = film(studio(narrator_voice=VOICES[1].id))
    assert casting == {"公主": VOICES[0].id}


def test_frame_and_motion_agree_on_what_the_player_holds():
    service = Service()
    film(studio(service))
    assert SHOT["player"] in images(service)[-1][0] and SHOT["player"] in service.body("videos")["prompt"]


# 凜連著說兩句、久遠說一句；敘述不唸出來
TALK = [Message("assistant", "[旁白] 夜深了。\n[凜] 「哼。」\n[旁白] 她別過頭。\n[凜] 「隨便你。」\n[久遠] 「早。」")]
TALK_SCRIPT = script(("ふん。", 3), ("好きにして。", 3), ("おはよう。", 1))
PAIR_SHOT = SHOT | {"states": ["arms crossed", "hands on the table"]}
TALK_BOARD = BOARD | {
    "people": [spot(1, "on the left."), spot(2, "on the right")],
    "shots": [PAIR_SHOT, {**PAIR_SHOT, "action": "He smiles.", "states": ["arms crossed", "chin on one hand"]}],
}


def test_every_line_is_kept_and_each_speaker_gets_a_shot():
    service, director = Service(), Director(TALK_SCRIPT, TALK_BOARD)
    made, casting = film(studio(service, director), PAIR, TALK)
    assert casting == {"凜": VOICES[2].id, "久遠": VOICES[0].id}
    assert "1. 凜：「哼。 隨便你。」\n2. 久遠：「早。」\n</鏡頭>" in director.prompts[1]
    assert [b["input"][0]["text"] for s, b in service.requests if s == "audio/speech"] == ["ふん。", "好きにして。", "おはよう。"]
    films = {b["duration"]: b["prompt"] for s, b in service.requests if s == "videos"}
    # 兩句各 3 秒加上停頓與前後的空白；一句的用最短的 5 秒
    assert sorted(films) == [5, 8]
    assert "The person on the right (look 1) says in Japanese, haughty: 「ふん。」, then haughty: 「好きにして。」." in films[8]
    assert "The person on the left (look 2) says in Japanese, haughty: 「おはよう。」" in films[5]
    assert made.data.decode(errors="ignore").index("隨便你") < made.data.decode(errors="ignore").index("早")


def images(service):
    return [(b["prompt"], b["input_references"]) for s, b in service.requests if s == "images"]


def jpg_again(data):
    """存成場景圖之後的樣子。"""
    path = FILES / "again.jpg"
    avatars.portrait_jpg(data, path)
    return path.read_bytes()


def stages():
    return [url(path.read_bytes()) for path in sorted((FILES / "stages").glob("*.jpg"), key=os.path.getmtime)]


def test_every_shot_starts_from_the_same_picture_with_everyone_in_it():
    service = Service()
    film(studio(service, Director(TALK_SCRIPT, TALK_BOARD)), PAIR, TALK)
    (opening, people), *frames = images(service)
    assert len(people) == 2 and "Reference image 3" not in opening and "hands are not visible" in opening
    assert len(frames) == 2 and all(references == [*people, *stages()] for _, references in frames)
    for prompt, _ in frames:
        assert "Reference image 3 is this same scene" in prompt
    for prompt in (opening, *(p for p, _ in frames)):
        assert "exactly 2 people" in prompt and "On the left: the person" in prompt and "On the right: the person" in prompt
    for prompt in (b["prompt"] for s, b in service.requests if s == "videos"):
        assert "exactly 2 people" in prompt and "Everyone stays in place, seated or standing" in prompt


# 玩家的手沒有作用的鏡頭
IDLE = PAIR_SHOT | {"wide": False, "reactions": "The person on the right nods."}
CLOSE_UP = "Medium close-up of exactly 1 person"


def filmed(shots, people=TALK_BOARD["people"], card=PAIR, recent=TALK, lines=TALK_SCRIPT):
    """回傳（每段的開頭圖, 每段的影片提示詞），照送出的順序；不含定場圖。"""
    service = Service()
    studio(service, Director(lines, BOARD | {"people": people, "shots": shots})).film(card, recent, Kept(card))
    frames = [drawing for drawing in images(service) if is_close(drawing) or "is this same scene" in drawing[0]]
    return frames, [b["prompt"] for s, b in service.requests if s == "videos"]


def is_close(shot):
    return CLOSE_UP in shot[0]


def test_speaker_is_filmed_alone_and_up_close():
    frames, motions = filmed([IDLE, IDLE])
    [(frame, references)] = filter(is_close, frames)
    # 久遠在左邊，立繪是她自己的，沒有附定場圖
    assert references == [url(jpg())] and "This person is the person in reference image 1, look 2" in frame and "arms crossed" in frame
    # 位置只是背景：放在最前面會照遠處的位置畫成遠景
    assert "In the room this person is here: on the left. The view has already moved close" in frame
    assert "Place: a castle hall at night\n" in frame
    assert "On the left:" not in frame and "On the right" not in frame and "bowl" not in frame and "hands are not visible" in frame
    [motion] = [m for m in motions if "exactly 1 person" in m]
    assert "The person (look 2) says in Japanese" in motion and "She turns around." in motion
    assert "nods" not in motion and "bowl" not in motion and "hands are not visible" in motion


def test_first_shot_shows_everyone_and_how_they_react():
    frames, motions = filmed([IDLE, IDLE])
    assert sorted(map(is_close, frames)) == [False, True]
    [motion] = [m for m in motions if "exactly 2 people" in m]
    assert "She turns around.\nThe person on the right nods." in motion


def test_only_person_there_is_up_close_from_the_first_shot():
    service, kept = Service(), Kept(OWNED)
    studio(service, Director(SCRIPT, BOARD | {"shots": [SHOT | {"wide": False}]})).film(OWNED, RECENT, kept)
    # 用不到定場圖，所以沒有畫
    assert [is_close(f) for f in images(service)] == [True]
    assert kept.last.picture == "" and [s.position for s in kept.last.spots] == ["in the center"]


def test_next_film_draws_the_scene_when_the_last_one_was_all_close_ups():
    kept = Kept(PAIR)
    lines = [Message("assistant", "[久遠] 「早。」")]
    alone = BOARD | {"people": [spot(1, "on the left")], "shots": [SHOT | {"wide": False}]}
    studio(Service(), Director(script(("おはよう。", 1)), alone)).film(PAIR, lines, kept)
    drawn, _ = film_next(kept)
    assert len(drawn) == 3 and len(drawn[0][1]) == 2


def test_close_up_wears_what_the_story_says():
    people = [spot(1, "on the left") | {"outfit": "a red winter coat"}, spot(2, "on the right")]
    frames, motions = filmed([IDLE, IDLE], people)
    [(frame, _)] = filter(is_close, frames)
    assert "right now this person wears a red winter coat" in frame
    assert any("The person (wearing a red winter coat) says in Japanese" in motion for motion in motions)


def test_director_is_asked_what_each_shot_has_to_show():
    shot = FILM_SCHEMA["properties"]["shots"]["items"]
    assert shot["properties"]["wide"]["type"] == "boolean" and {"wide", "action", "reactions"} <= set(shot["required"])


@pytest.mark.parametrize("second", [{"wide": True}, {"moves": ["on the far left", ""]}], ids=["asked-for", "someone-moves"])
def test_everyone_is_shown_when_the_shot_needs_them(second):
    # 兩段一樣的開頭圖只會畫一次，所以表情要不同
    frames, _ = filmed([IDLE, IDLE | {"states": ["smiling", "smiling"]} | second])
    assert [is_close(f) for f in frames] == [False, False]


def test_shot_without_a_line_is_not_a_close_up():
    frames, _ = filmed([SHOT | {"wide": False}], [spot(1)], OWNED, [Message("assistant", "[公主] （她點頭。）")], SCRIPT)
    assert [is_close(f) for f in frames] == [False]


def test_close_up_is_not_drawn_again_after_a_failure():
    kept = Kept(PAIR)
    with pytest.raises(MediaError, match="1/2 段"):
        studio(Flaky(broken=2), Director(TALK_SCRIPT, TALK_BOARD | {"shots": [IDLE, IDLE]})).film(PAIR, TALK, kept)
    service = Service()
    studio(service, Director()).film(kept.card, TALK, kept)
    assert service.steps() == ["videos", "videos/j1", "videos/j1/content"]


def test_pictures_are_drawn_in_the_style_of_the_portraits():
    frames, motions = filmed([IDLE, IDLE])
    assert all("drawing style of the character reference images" in prompt for prompt, _ in frames)
    assert all("exactly the drawing style of the first frame" in motion for motion in motions)


def test_illustration_is_drawn_in_the_style_of_the_portraits():
    service = Service()
    studio(service, Director(SCENE)).picture(OWNED, RECENT, Kept(OWNED))
    assert "drawing style of the character reference images" in images(service)[-1][0]


def test_style_does_not_mention_portraits_when_there_are_none():
    service = Service()
    scene = PLACE | {"people": [person(0, "behind", "An old man")]}
    studio(service, Director(scene)).picture(PAIR, TALK, Kept(PAIR))
    [drawing] = [b for s, b in service.requests if s == "images"]
    assert drawing["prompt"].startswith("2D Japanese anime illustration")
    assert "reference image" not in drawing["prompt"] and "input_references" not in drawing


MOVE = PAIR_SHOT | {"moves": ["", "on the far left."]}


def moving(*shots):
    return TALK_BOARD | {"shots": [MOVE, *shots]}


def test_next_shot_goes_on_from_where_someone_moved_to(fast):
    fast.setattr(media, "last_frame", lambda clip: jpg((640, 360), color="green"))
    service, kept = Service(), Kept(PAIR)
    studio(service, Director(TALK_SCRIPT, moving(TALK_BOARD["shots"][1]))).film(PAIR, TALK, kept)
    _, (before, first), (after, second) = images(service)
    start, end = stages()
    assert first[-1] == start and second[-1] == end and end == url(jpg_again(jpg((640, 360), color="green")))
    assert "On the right: the person" in before and "On the far left: the person" in after and "On the right" not in after
    prompts = [b["prompt"] for s, b in service.requests if s == "videos"]
    assert "The person on the right moves during this shot and ends up on the far left. Everyone else stays in place, seated or standing" in prompts[0]
    assert "Everyone stays in place, seated or standing" in prompts[1]
    # 下一支從走動之後接下去
    assert [s.position for s in kept.last.spots] == ["on the left", "on the far left"]
    assert url((FILES / "stages" / kept.last.picture).read_bytes()) == end


def test_shots_after_a_failed_move_wait_for_the_next_try():
    kept = Kept(PAIR)
    with pytest.raises(MediaError, match="只拍好 0/2 段"):
        studio(Flaky(broken=1), Director(TALK_SCRIPT, moving(PAIR_SHOT))).film(PAIR, TALK, kept)
    assert kept.last is None
    service = Service()
    studio(service, Director()).film(kept.card, TALK, kept)
    assert service.steps().count("videos") == 2 and service.steps().count("images") == 1


def test_film_goes_on_when_the_last_frame_cannot_be_read(fast):
    fast.setattr(media, "last_frame", lambda clip: b"")
    service, kept = Service(), Kept(PAIR)
    assert studio(service, Director(TALK_SCRIPT, moving(PAIR_SHOT))).film(PAIR, TALK, kept).data
    assert images(service)[-1][1][-1] == stages()[0]


def test_player_written_among_the_people_is_left_out():
    shot = PAIR_SHOT | {"states": ["me", "arms crossed", "hands on the table"], "moves": ["", "", "on the far left"]}
    board = TALK_BOARD | {"people": [spot(-1, "at the bottom"), *TALK_BOARD["people"]], "shots": [shot, shot | {"moves": []}]}
    service, kept = Service(), Kept(PAIR)
    studio(service, Director(TALK_SCRIPT, board)).film(PAIR, TALK, kept)
    assert "exactly 2 people" in images(service)[0][0] and "me\n" not in images(service)[1][0]
    assert [s.position for s in kept.last.spots] == ["on the left", "on the far left"]


def test_stranger_is_drawn_from_the_written_look():
    board = TALK_BOARD | {"people": [*TALK_BOARD["people"], spot(0, "behind", "an old man.")], "shots": [PAIR_SHOT | {"states": ["a", "b", "c"]}] * 2}
    service = Service()
    film(studio(service, Director(TALK_SCRIPT, board)), PAIR, TALK)
    assert all("Behind: an old man. " in prompt for prompt, _ in images(service)) and len(images(service)[0][1]) == 2


NEXT = [*TALK, Message("user", "kenny：嗯"), Message("assistant", "[凜] 「哼。」\n[久遠] 「早。」")]
NEXT_SCRIPT = script(("ふん。", 3), ("おはよう。", 1))


@pytest.fixture
def last():
    """剛拍完 TALK 的故事。"""
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, TALK, kept)
    return kept


def film_next(kept, **changes):
    blue = drawn(jpg((640, 360), color="blue"))
    service, director = Service(images=blue), Director(NEXT_SCRIPT, TALK_BOARD | {"same_place": True} | changes)
    studio(service, director).film(kept.card, NEXT, kept)
    return images(service), director.prompts[1]


def test_next_film_goes_on_in_the_same_picture(last):
    [picture] = stages()
    drawn, prompt = film_next(last)
    assert len(drawn) == 2 and all(references[-1] == picture for _, references in drawn)
    assert f"place: {TALK_BOARD['place']}\n" in prompt and "character 1: on the left\ncharacter 2: on the right\n" in prompt


def test_picture_in_the_old_drawing_style_is_drawn_again(last):
    """畫風還固定的那一版拍的場景沒有 style。"""
    [picture] = stages()
    saved = last.last.dump()
    del saved["style"]
    last.last = Stage.load(saved)
    drawn, _ = film_next(last)
    assert len(drawn) == 3 and drawn[0][1][-1] == picture and "but not its people or its drawing style" in drawn[0][0]


def test_room_is_remembered_through_a_film_of_close_ups(last):
    [picture] = stages()
    alone = {"people": [spot(2, "on the right")], "shots": [SHOT | {"wide": False}], "same_place": True}
    between = [*TALK, Message("user", "kenny：嗯"), Message("assistant", "[凜] 「哼。」")]
    studio(Service(), Director(SCRIPT, TALK_BOARD | alone)).film(last.card, between, last)
    assert last.last.portraits == {} and [s.position for s in last.last.spots] == ["on the right"]
    drawn, _ = film_next(last)
    assert len(drawn) == 3 and drawn[0][1][-1] == picture and "shows the same place earlier" in drawn[0][0]


# 畫風還固定的那一版寫的，一個字都不能改
SAME_ROOM_THEN = (
    "\nReference image 3 shows the same place earlier. Keep its room, furniture, light, camera and drawing style, "
    "but not its people: draw only the people described above."
)


def test_half_made_film_from_before_the_new_style_is_not_bought_again(last, monkeypatch):
    """同一個房間換了位置、拍好一段：定場圖要認得出來，不然會重畫，拍好的那段也重買。"""
    moved = TALK_BOARD | {"same_place": True, "people": [spot(1, "on the left"), spot(2, "at the door")]}
    then = Flaky(broken=2)
    with monkeypatch.context() as before:
        before.setattr(screenplay, "_style", lambda names: "")
        with pytest.raises(MediaError, match="1/2 段"):
            studio(then, Director(NEXT_SCRIPT, moved)).film(last.card, NEXT, last)
    assert images(then)[0][0].endswith(SAME_ROOM_THEN)
    # 重畫的話會是另一張圖
    service = Service(images=drawn(jpg((640, 360), color="blue")))
    studio(service, Director()).film(last.card, NEXT, last)
    assert service.steps() == ["videos", "videos/j1", "videos/j1/content"]


def test_same_room_is_kept_when_people_sit_elsewhere(last):
    [picture] = stages()
    drawn, _ = film_next(last, people=[spot(1, "on the left"), spot(2, "at the door")])
    assert len(drawn) == 3 and drawn[0][1][-1] == picture and "Reference image 3 shows the same place earlier" in drawn[0][0]
    assert all(references[-1] == stages()[-1] != picture for _, references in drawn[1:])


def test_new_place_is_drawn_from_nothing(last):
    drawn, _ = film_next(last, same_place=False, place="a garden")
    assert len(drawn) == 3 and len(drawn[0][1]) == 2 and "same place" not in drawn[0][0]


def test_lost_picture_of_the_last_scene_is_drawn_again(last):
    (FILES / "stages" / last.last.picture).unlink()
    drawn, _ = film_next(last)
    assert len(drawn) == 3 and len(drawn[0][1]) == 2


def test_resuming_still_uses_the_scene_it_started_from(last):
    """中斷的那次已經把故事的場景換成新的：接著拍時不能因此全部重畫。"""
    director = Director(NEXT_SCRIPT, TALK_BOARD | {"same_place": True, "people": [spot(1, "on the left"), spot(2, "at the door")]})
    with pytest.raises(MediaError):
        studio(Service(videos=httpx.Response(402, json={})), director).film(last.card, NEXT, last)
    service = Service()
    assert studio(service, Director()).film(last.card, NEXT, last).data and "images" not in service.steps()


COAT = "a red winter coat, a gray scarf"
RAINCOAT = "the sleeves of a black raincoat"
GLOVES = "black leather gloves, the sleeves of a navy trench coat"


def dressed(board=TALK_BOARD, coat=COAT, sleeves=RAINCOAT):
    """凜和玩家換了衣服，久遠沒有。"""
    left, right = board["people"]
    return board | {"people": [left, right | {"outfit": coat}], "player_outfit": sleeves}


def test_everyone_wears_the_same_changed_clothes_in_every_shot():
    service, kept = Service(), Kept(PAIR)
    studio(service, Director(TALK_SCRIPT, dressed())).film(PAIR, TALK, kept)
    opening, *frames = [prompt for prompt, _ in images(service)]
    for prompt in (opening, *frames):
        assert prompt.count(f"right now this person wears {COAT}.") == 1 and "look 1" not in prompt
        assert prompt.count("Keep the face, hair and clothes exactly") == 1
    motions = {b["duration"]: b["prompt"] for s, b in service.requests if s == "videos"}
    assert f"The person on the right (wearing {COAT}) says" in motions[8] and "The person on the left (look 2) says" in motions[5]
    for prompt in (*frames, *motions.values()):
        assert f"right now the player wears {RAINCOAT}." in prompt
    # 平常的樣子沒有變，之後的影片從這裡接下去
    assert kept.card == PAIR.with_traits(spoken(kept.card.voices()))
    assert [s.outfit for s in kept.last.spots] == ["", COAT] and kept.last.player_outfit == RAINCOAT


def test_clothes_carry_over_to_the_next_film():
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, dressed())).film(PAIR, TALK, kept)
    still, told = film_next(kept, **{k: dressed()[k] for k in ("people", "player_outfit")})
    assert f"<上次的衣著>\n凜：{COAT}\n玩家：{RAINCOAT}\n</上次的衣著>" in told
    # 穿的一樣就沿用上次的場景圖
    assert len(still) == 2


def test_clothes_stay_on_when_the_model_only_says_unchanged(changed):
    film_next(changed, **{k: dressed(coat="unchanged", sleeves="same as before")[k] for k in ("people", "player_outfit")})
    assert changed.last.outfits(changed.card) == ((changed.last.spots[1],), RAINCOAT) and changed.last.spots[1].outfit == COAT


def test_scene_is_drawn_again_when_someone_changes_back():
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, dressed())).film(PAIR, TALK, kept)
    back, _ = film_next(kept)
    assert len(back) == 3 and "right now" not in back[0][0] and [s.outfit for s in kept.last.spots] == ["", ""]


@pytest.mark.parametrize("written", [COAT, "unchanged"])
def test_picture_shows_the_clothes_from_the_last_film_and_leaves_the_stage_alone(written):
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, dressed())).film(PAIR, TALK, kept)
    before = kept.last
    service = Service()
    director = Director(PLACE | {"people": [person(2) | {"outfit": written}]})
    studio(service, director).picture(kept.card, NEXT, kept)
    assert f"<上次的衣著>\n凜：{COAT}\n</上次的衣著>" in director.prompts[0]
    [(prompt, _)] = images(service)
    assert f"In the center: the person in reference image 1. Keep the face, hair and body exactly as in that image, but not the clothes: right now this person wears {COAT}." in prompt
    assert kept.last is before


@pytest.fixture
def changed():
    """剛拍完凜和玩家都換了衣服的 TALK。"""
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, dressed())).film(PAIR, TALK, kept)
    return kept


def film_after(kept, *replies, **changes):
    """照 replies 接著各拍一支只有久遠說話的影片，回傳最後一份分鏡的提示詞。"""
    board = BOARD | changes
    for i in range(len(replies)):
        recent = [*TALK, *(Message("assistant", f"[久遠] 「{text}」") for text in replies[: i + 1])]
        director = Director(script(("ねえ。", 1)), board)
        studio(Service(), director).film(kept.card, recent, kept)
    return director.prompts[-1]


def test_clothes_of_someone_who_is_away_are_remembered(changed):
    told = film_after(changed, "嗯。", "走吧。", "回來了。")
    assert f"<上次的衣著>\n凜：{COAT}\n</上次的衣著>" in told
    # 只記衣著：不在場的人不會被說成在上次的場景裡
    assert "character 2" not in told and [s.name for s in changed.last.spots] == ["久遠"]
    assert Stage.restore(json.loads(json.dumps(changed.last.dump()))) == changed.last
    # 回來時換回平常的衣服：之前的不算了
    film_next(changed)
    assert changed.last.outfits(changed.card) == ((), "")


@pytest.mark.parametrize(
    "name, look, told", [(PLAYER, GLOVES, f"凜：{COAT}"), ("凜", "a girl in a blue dress", f"玩家：{RAINCOAT}")], ids=["player", "character"]
)
def test_clothes_start_over_for_whoever_got_a_new_look(changed, name, look, told):
    changed.card = changed.card.with_fields(name, look=look)
    assert f"<上次的衣著>\n{told}\n</上次的衣著>" in film_after(changed, "嗯。")


def test_picture_of_a_filmed_reply_shows_the_clothes_in_that_film(tmp_path):
    director = Director(TALK_SCRIPT, dressed(), SCENE)
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"), studio=studio(writer=director))
    story = bot.stories.start("a", PAIR)
    bot.stories.record_turn(story.id, "kenny：嗯", TALK[0].text)
    for command in ("/video", "/image"):
        assert bot.respond(command, "a").kind is Kind.MEDIA
    assert "<上次的衣著>\n（都和平常一樣）\n" in director.prompts[1]
    assert f"<上次的衣著>\n凜：{COAT}\n</上次的衣著>" in director.prompts[2]


def test_stage_saved_before_clothes_were_tracked_is_still_used(last):
    saved = last.last.dump()
    for added in ("player_outfit", "player_look", "away"):
        del saved[added]
    for spot in saved["spots"]:
        del spot["outfit"]
    assert Stage.restore(saved) == replace(last.last, player_look="")



class Crew:
    """每次都寫同一份配音稿與分鏡；prompts 是寫過的提示詞，sleeves 是替玩家寫的樣子（例外會丟出來）。"""

    def __init__(self):
        self.prompts, self.sleeves = [], GLOVES

    def structured(self, system, prompt, schema):
        self.prompts.append(prompt)
        if "look" in schema["properties"]:
            if isinstance(self.sleeves, Exception):
                raise self.sleeves
            return {"look": self.sleeves}
        return SCRIPT if "lines" in schema["properties"] else BOARD


class Walk(Crew):
    """公主每一支影片都走到窗邊；prompts 裡看得到她從哪裡開始。"""

    def structured(self, system, prompt, schema):
        made = super().structured(system, prompt, schema)
        if "shots" not in made:
            return made
        shots = [shot | {"moves": ["by the window"]} for shot in made["shots"]]
        return made | {"same_place": True, "shots": shots}

    def starts(self):
        """每一份分鏡看到的上次的場景裡，公主在哪裡；沒有上次的場景時是 None。"""
        boards = [p for p in self.prompts if "<上次的場景>" in p]
        return [(re.findall(r"^character 1: (.+)$", p, re.M) or [None])[0] for p in boards]


def last_stage(bot, chat="a"):
    return bot.stories.stage_before(bot.stories.active(chat).id, 10**9)


def test_next_film_starts_where_the_last_one_ended_even_after_a_restart(filming):
    bot, service, restart = filming
    bot.studio = studio(service, Walk())
    deliver(bot.respond("/video", "a"))
    bot, crew = restart(), Walk()
    bot.studio = studio(service, crew)
    assert (FILES / "stages" / last_stage(bot)["picture"]).is_file() and last_stage(bot, "b") is None
    bot.stories.record_turn(bot.stories.active("a").id, "嗯", "[公主] 「哼。」")
    assert bot.respond("/video", "a").media and crew.starts() == ["by the window"]


def test_filming_a_reply_again_starts_before_its_own_moves(filming):
    bot, service, _ = filming
    crew = Walk()
    bot.studio = studio(service, crew)
    deliver(bot.respond("/video", "a"))
    deliver(bot.respond("/video", "a"))
    assert crew.starts() == [None, None]


@pytest.mark.parametrize(
    "change",
    [
        lambda s, p: (replace(s, place="a garden"), p),
        lambda s, p: (replace(s, spots=(replace(s.spots[0], position="on the right"),)), p),
        lambda s, p: (replace(s, spots=(replace(s.spots[0], outfit="a red coat"),)), p),
        lambda s, p: (replace(s, style="watercolor"), p),
        lambda s, p: (s, {"公主": "new.jpg"}),
    ],
    ids=["place", "position", "outfit", "style", "portrait"],
)
def test_picture_of_a_stage_is_used_again_only_for_the_very_same_scene(change):
    start = Stage("a throne room", (Spot("公主", "a princess", "on the left"),), style="anime")
    last = start.drawn("room.jpg", {"公主": "old.jpg"})
    assert (last.picture, last.portraits) == ("room.jpg", {"公主": "old.jpg"})
    # 玩家換了衣服，圖裡沒有玩家，還是同一張
    assert last.shows(replace(start, player_outfit="a cloak"), {"公主": "old.jpg"})
    assert not last.shows(*change(start, {"公主": "old.jpg"}))


def test_stage_that_was_not_drawn_keeps_the_room_but_not_the_portraits():
    last = Stage("a throne room", (), "room.jpg", {"公主": "old.jpg"})
    end = Stage("a throne room", (Spot("公主", "a princess", "by the door"),)).undrawn(last)
    assert (end.picture, end.portraits, end.spots[0].position) == ("room.jpg", {}, "by the door")


@pytest.mark.parametrize("command", ["/undo", "/retry", "/restart 確定"])
def test_stage_goes_away_with_its_reply(filming, command):
    bot, service, _ = filming
    deliver(bot.respond("/video", "a"))
    assert last_stage(bot)
    bot.respond(command, "a", lambda beats: None)
    assert last_stage(bot) is None


def test_older_reply_does_not_overwrite_a_newer_stage(filming):
    bot, _, _ = filming
    story = bot.stories.active("a")
    old_id, old = bot.stories.active_with_recent("a")[1][-1]
    bot.stories.record_turn(story.id, "嗯", "[公主] 「走吧。」")
    new_id, new = bot.stories.active_with_recent("a")[1][-1]
    bot.stories.set_stage(new_id, new.text, {"place": "new"})
    bot.stories.set_stage(old_id, old.text, {"place": "old"})
    assert last_stage(bot) == {"place": "new"}
    # 拍的期間被 /retry 換掉的回覆：id 相同但內容不同
    bot.stories.set_stage(new_id, "換掉之前的內容", {"place": "gone"})
    assert last_stage(bot) == {"place": "new"}


@pytest.mark.parametrize("command", ["/undo", "/retry", "/restart 確定"])
@pytest.mark.parametrize("step", ["audio/speech", "images"])
def test_taking_the_reply_back_stops_the_film(filming, command, step):
    """/undo 不會取消 /video 那一輪，只會收回回覆：之後不能再花錢。"""
    bot, _, _ = filming

    class Interrupted(Service):
        def __call__(self, request):
            if request.url.path.endswith(step) and step not in self.steps():
                bot.respond(command, "a", lambda beats: None)
            return super().__call__(request)

    service = Interrupted()
    bot.studio = studio(service, Crew())
    assert bot.respond("/video", "a").kind is Kind.CANCELLED
    assert service.steps()[-1] == step and service.steps().count(step) == 1
    assert last_stage(bot) is None and bot.stories.claim_video(datetime.now(TAIWAN).date().isoformat(), 1)


def test_summary_between_two_tries_does_not_pay_again(filming):
    bot, service, _ = filming
    story = bot.stories.active("a")
    for i in range(3):
        bot.stories.record_turn(story.id, f"第{i}句", f"[公主] 「{i}。」")
    service.responses = {"videos/j1/content": httpx.Response(503)}
    assert bot.respond("/video", "a").kind is Kind.NOTICE
    service.responses = {}
    rows = bot.stories.active_with_recent("a")[1]
    with bot.stories._db:
        bot.stories._db.execute("UPDATE stories SET summarized_upto = ? WHERE id = ?", (rows[-3][0], story.id))
    assert len(bot.stories.active_with_recent("a")[1]) == 2
    assert bot.respond("/video", "a").media and service.steps().count("videos") == 1


def test_chats_sharing_a_film_both_remember_its_stage(filming):
    bot, service, _ = filming
    for chat in ("x", "y"):
        bot.stories.record_turn(bot.stories.start(chat, OWNED).id, RECENT[1].text, RECENT[2].text)
    # 成品還沒有送到，所以第二個聊天拿到同一支
    assert bot.respond("/video", "x").media
    bot.stories.update_card(bot.stories.active("y").id, bot.stories.active("x").card)
    ordered = service.steps().count("videos")
    assert bot.respond("/video", "y").media and service.steps().count("videos") == ordered
    assert last_stage(bot, "y") and last_stage(bot, "y") == last_stage(bot, "x")


def test_new_portrait_is_drawn_into_the_next_film(last):
    """有自己立繪的角色可能沒有外觀文字，只有檔名會變。"""
    avatars.portrait_jpg(jpg((600, 800), color="red"), FILES / "new.jpg")
    last.card = last.card.with_fields("凜", portrait="new.jpg")
    drawn, _ = film_next(last)
    assert len(drawn) == 3 and drawn[0][1][1] == url((FILES / "new.jpg").read_bytes())


def test_unreadable_last_frame_is_not_mistaken_for_the_new_positions(fast):
    fast.setattr(media, "last_frame", lambda clip: b"")
    kept = Kept(PAIR)
    studio(Service(), Director(TALK_SCRIPT, moving(PAIR_SHOT))).film(PAIR, TALK, kept)
    assert kept.last.picture == "" and kept.last.spots[1].position == "on the far left"
    drawn, _ = film_next(kept, people=[spot(1, "on the left"), spot(2, "on the far left")])
    assert len(drawn) == 3 and len(drawn[0][1]) == 2 and "shows the same place" not in drawn[0][0]


def test_shots_are_not_paid_again_when_the_last_frame_becomes_readable(fast):
    three = script(("ふん。", 3), ("ええ。", 1), ("はい。", 3))
    talk = [*TALK[:-1], Message("assistant", "[凜] 「哼。」\n[久遠] 「嗯。」\n[凜] 「好。」")]
    kept = Kept(PAIR)
    fast.setattr(media, "last_frame", lambda clip: b"")
    with pytest.raises(MediaError, match="2/3 段"):
        studio(Flaky(broken=3), Director(three, moving(PAIR_SHOT, PAIR_SHOT))).film(PAIR, talk, kept)
    fast.setattr(media, "last_frame", lambda clip: jpg((640, 360), color="green"))
    # 真的繪圖模型每次畫的都不同：重畫開頭圖就會重拍
    again = drawn(jpg((640, 360), color="blue"))
    service = Service(images=again)
    assert studio(service, Director()).film(kept.card, talk, kept).data and service.steps().count("videos") == 1


def test_shots_next_to_a_failed_one_are_still_filmed():
    talk = [*TALK[:-1], Message("assistant", "[凜] 「哼。」\n[久遠] 「嗯。」\n[凜] 「好。」")]
    service = Flaky(broken=1)
    with pytest.raises(MediaError, match="2/3 段"):
        film(studio(service, Director(script(("ふん。", 3), ("ええ。", 1), ("はい。", 3)), TALK_BOARD | {"shots": [PAIR_SHOT, MOVE, PAIR_SHOT]})), PAIR, talk)
    assert service.steps().count("videos") == 3


def test_finished_film_with_an_old_portrait_is_not_sent(last):
    kept = Kept(last.card)
    studio(Service(), Director(NEXT_SCRIPT, TALK_BOARD)).film(kept.card, NEXT, kept)
    avatars.portrait_jpg(jpg((600, 800), color="red"), FILES / "new.jpg")
    card = kept.card.with_fields("凜", portrait="new.jpg")
    service = Service()
    studio(service, Director()).film(card, NEXT, Kept(card))
    assert "images" in service.steps()


def test_lines_of_the_story_stay_out_of_the_log(fast, caplog):
    fast.setattr(media, "speech_seconds", lambda audio: 0)
    with pytest.raises(MediaError, match="配音沒有聲音"):
        film(studio(Service(), Crew()), OWNED, RECENT)
    assert "silent speech" in caplog.text and "ふん" not in caplog.text


def test_storyboard_reads_further_back_than_the_dubbing_script():
    earlier = [Message("user", f"第{i}則") for i in range(10)]
    director = Director(TALK_SCRIPT, TALK_BOARD)
    film(studio(Service(), director), PAIR, [*earlier, *TALK[-1:]])
    dubbing, board = director.prompts
    assert "第0則" in board and "第0則" not in dubbing


def test_saved_stage_of_another_format_is_ignored(filming):
    bot, service, _ = filming
    reply_id, reply = bot.stories.active_with_recent("a")[1][-1]
    bot.stories.record_turn(bot.stories.active("a").id, "嗯", "[公主] 「哼。」")
    for saved in ({"room": "a hall"}, {"place": "a hall", "spots": [{"who": 1}], "picture": "", "portraits": {}}):
        bot.stories.set_stage(reply_id, reply.text, saved)
        assert deliver(bot.respond("/video", "a"))
    assert last_stage(bot)["place"] == BOARD["place"]


def test_voice_already_chosen_is_not_changed():
    service = Service()
    card = PAIR.with_traits(spoken({"久遠": "mine"}))
    _, casting = film(studio(service, Director(TALK_SCRIPT, TALK_BOARD)), card, TALK)
    assert casting == {"凜": VOICES[2].id}
    assert [b["input"][0]["voice"] for s, b in service.requests if s == "audio/speech"][-1] == "mine"


def test_long_speech_continues_in_the_next_shot(fast):
    fast.setattr(media, "speech_seconds", lambda speech: 8.0)
    shots = TALK_BOARD | {"shots": [PAIR_SHOT] * 3}
    service = Service()
    film(studio(service, Director(TALK_SCRIPT, shots)), PAIR, TALK)
    assert [b["duration"] for s, b in service.requests if s == "videos"] == [9, 9, 9]


def test_film_that_would_be_too_long_is_never_paid_for(fast):
    fast.setattr(media, "FILM_SECONDS", 12)
    service = Service()
    with pytest.raises(MediaError, match="約 13 秒"):
        film(studio(service, Director(TALK_SCRIPT, TALK_BOARD)), PAIR, TALK)
    assert set(service.steps()) == {"audio/speech"}


def test_scene_without_dialogue_keeps_the_sound_of_the_video():
    service = Service()
    made, casting = film(studio(service, Director(BOARD)), recent=RECENT[:1])
    assert made.data == b"FILM" and casting == {}
    assert "audio/speech" not in service.steps() and "Nobody speaks" in service.body("videos")["prompt"]


@pytest.mark.parametrize(
    "bad",
    [
        ConnectionError("overloaded"),
        {},
        BOARD | {"place": ""},
        BOARD | {"place": "城堡"},
        BOARD | {"shots": []},
        BOARD | {"shots": [SHOT, SHOT]},
        BOARD | {"people": []},
        BOARD | {"people": [spot(7)]},
        BOARD | {"people": [spot(1, "")]},
        BOARD | {"people": [spot(1, "公主的位置")]},
        BOARD | {"shots": [SHOT | {"states": []}]},
        BOARD | {"shots": [SHOT | {"states": ["公主 smiles"]}]},
        BOARD | {"shots": [SHOT | {"moves": ["公主坐下"]}]},
        BOARD | {"shots": [SHOT | {"moves": "none"}]},
        BOARD | {"shots": [SHOT | {"states": "calm"}]},
        BOARD | {"shots": [SHOT | {"moves": [{"person": 1}]}]},
        # 走到別人的位置上
        BOARD | {"people": [spot(1), spot(2, "on the left")], "shots": [PAIR_SHOT | {"moves": ["on the left", ""]}]},
        # 同一個人兩次、兩個人同一個位置、不在名單上的人沒有外貌
        BOARD | {"people": [spot(1), spot(1, "on the left")], "shots": [PAIR_SHOT]},
        BOARD | {"people": [spot(1), spot(0, "in the center", "an old man")], "shots": [PAIR_SHOT]},
        BOARD | {"people": [spot(1), spot(0, "on the left")], "shots": [PAIR_SHOT]},
        BOARD | {"shots": [SHOT | {"action": "公主 turns around"}]},
        # 說話的人不在畫面裡
        BOARD | {"people": [spot(0, "in the center", "an old man")]},
    ],
)
def test_bad_storyboard_is_written_again_and_never_paid_for(bad):
    service = Service()
    assert film(studio(service, Director(SCRIPT, bad, bad, BOARD)))[0].data
    assert service.steps().count("videos") == 1

    service = Service()
    with pytest.raises(MediaError, match="分鏡"):
        film(studio(service, Director(SCRIPT, bad)), recent=[*RECENT[:-1], Message("assistant", "[公主] 「哼！」")])
    assert service.steps() == ["audio/speech"]


def test_silent_recording_is_made_again_and_never_paid_for(fast):
    lengths = [0, 3.0, 3.0]
    fast.setattr(media, "speech_seconds", lambda speech: lengths.pop(0))
    service = Service()
    made, _ = film(studio(service))
    assert service.steps().count("audio/speech") == 2
    made.delivered()

    fast.setattr(media, "speech_seconds", lambda speech: 0)
    service = Service()
    with pytest.raises(MediaError, match="配音"):
        film(studio(service))
    assert set(service.steps()) == {"audio/speech"}


def test_refused_storyboard_is_not_written_again():
    director = Director(SCRIPT, Refused("no"))
    with pytest.raises(MediaError, match="沒辦法拍"):
        film(studio(writer=director))
    assert len(director.prompts) == 2


# --- 中途失敗後接著拍 ---


class Flaky(Service):
    """第 broken 次送出的影片請求失敗。"""

    def __init__(self, broken=None, **kw):
        super().__init__(**kw)
        self.broken, self.lock = broken, threading.Lock()

    def __call__(self, request):
        with self.lock:
            if request.url.path.endswith("/videos") and self.steps().count("videos") + 1 == self.broken:
                self.requests.append(("videos", None))
                return httpx.Response(402, json={})
            return super().__call__(request)


def test_second_try_only_films_what_is_missing():
    kept = Kept(PAIR)
    with pytest.raises(MediaError, match="1/2 段.*餘額.*補拍"):
        studio(Flaky(broken=2), Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, TALK, kept)
    assert kept.claimed == 1
    # 還是沒有餘額：這次沒有花錢，不算一支
    with pytest.raises(MediaError, match="1/2 段"):
        studio(Service(videos=httpx.Response(402, json={})), Director()).film(kept.card, TALK, kept)
    assert kept.claimed == 1
    service, director = Service(), Director()
    made = studio(service, director).film(kept.card, TALK, kept)
    assert service.steps() == ["videos", "videos/j1", "videos/j1/content"] and director.prompts == []
    assert made.data.count(b"FILM") == 2
    # 送到之後再打一次是重新拍
    made.delivered()
    service = Service()
    studio(service, Director(TALK_SCRIPT, TALK_BOARD)).film(kept.card, TALK, kept)
    assert service.steps().count("videos") == 2


def test_voice_changed_after_a_failure_is_recorded_again():
    kept = Kept(PAIR)
    with pytest.raises(MediaError):
        studio(Flaky(broken=2), Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, TALK, kept)
    card, service = kept.card.with_fields("久遠", voice="new"), Service()
    studio(service, Director()).film(card, TALK, Kept(card))
    assert [b["input"][0]["voice"] for s, b in service.requests if s == "audio/speech"] == ["new"]


TROUBLE = {
    "late": {"polls": [JOB]},
    "download": {"videos/j1/content": httpx.Response(503)},
    "empty": {"videos/j1/content": httpx.Response(200, content=b"")},
    # 剛做好時可能暫時找不到：丟掉訂單就會再付一次
    "missing": {"videos/j1/content": httpx.Response(404)},
    "no progress": {"polls": [httpx.Response(200, json={"error": {"code": 502}})]},
    "not an object": {"polls": [httpx.Response(200, json=[])]},
}


@pytest.mark.parametrize("trouble", TROUBLE)
def test_paid_video_is_collected_later_instead_of_paid_again(fast, trouble):
    with fast.context() as slow:
        clock = iter(range(0, 100000, 100))
        slow.setattr(media.time, "monotonic", lambda: next(clock))
        with pytest.raises(MediaError):
            film(studio(Service(**TROUBLE[trouble])))
    service, kept = Service(), Kept(OWNED)
    assert studio(service, Director()).film(OWNED, RECENT, kept).data.startswith(b"FILM")
    assert "videos" not in service.steps() and "videos/j1" in service.steps()
    # 那張訂單上次已經算過一支
    assert kept.claimed == 0


def test_video_that_failed_is_ordered_again():
    with pytest.raises(MediaError):
        film(studio(Service([DONE | {"status": "failed", "error": "no"}])))
    service = Service()
    assert film(studio(service, Director()))[0].data.startswith(b"FILM")
    assert service.steps().count("videos") == 1


def test_leftovers_are_removed_after_a_while(tmp_path):
    takes = Takes(tmp_path / "films", "old")
    assert takes.get("a", lambda: b"1") == b"1" == takes.get("a", lambda: b"2")
    [folder] = (tmp_path / "films").iterdir()
    Takes(tmp_path / "films", "new")
    assert folder.exists()
    os.utime(folder, (0, 0))
    Takes(tmp_path / "films", "new")
    assert not folder.exists()


def test_failed_step_leaves_nothing_behind(tmp_path):
    takes = Takes(tmp_path, "k")
    with pytest.raises(ZeroDivisionError):
        takes.get("a", lambda: 1 / 0)
    assert takes.get("a", lambda: b"ok") == b"ok"


def test_progress_is_asked_again_after_a_hiccup():
    service = Service([httpx.ConnectError("x"), httpx.Response(502), httpx.Response(200, text="?"), JOB, DONE])
    assert film(studio(service))[0].data.startswith(b"FILM")
    assert service.steps().count("videos") == 1 and service.steps().count("videos/j1") == 5


def test_download_is_tried_again_without_paying_again():
    service = Service(**{"videos/j1/content": [httpx.Response(503), httpx.Response(200, content=b"FILM")]})
    assert film(studio(service))[0].data.startswith(b"FILM")
    assert service.steps().count("videos") == 1


def test_video_is_kept_when_dubbing_fails(fast):
    def broken(video, takes, texts):
        raise RuntimeError("ffmpeg")

    fast.setattr(media, "dub", broken)
    assert film(studio())[0].data == b"FILM"


ELSEWHERE = "https://openrouter.ai.evil.example/j1"


@pytest.mark.parametrize(
    ("service", "charged"),
    [
        (Service(images=httpx.Response(402, json={})), False),
        (Service(videos=httpx.Response(402, json={})), False),
        (Service(videos=httpx.Response(401, json={})), False),
        (Service(videos=httpx.Response(413, json={})), False),
        (Service(videos=httpx.Response(408, json={})), True),
        (Service(videos=httpx.Response(502, json={})), True),
        (Service(videos=httpx.ReadTimeout("x")), True),
        (Service(videos={"id": "j1"}), True),
        (Service([DONE | {"status": "failed", "error": "no"}]), True),
        (Service(**{"videos/j1/content": httpx.Response(503)}), True),
        # API key 不能送到別的地方
        (Service(videos=JOB | {"polling_url": ELSEWHERE}), True),
        (Service([DONE | {"unsigned_urls": [ELSEWHERE]}]), True),
    ],
)
def test_only_a_request_that_may_be_billed_counts_as_a_film(service, charged):
    kept = Kept(OWNED)
    with pytest.raises(MediaError):
        studio(service).film(OWNED, RECENT, kept)
    assert kept.claimed == charged and service.steps().count("videos") <= 1


def test_waiting_for_a_video_has_an_end(fast):
    clock = iter(range(0, 100000, 100))
    fast.setattr(media.time, "monotonic", lambda: next(clock))
    with pytest.raises(MediaError, match="太久"):
        film(studio(Service([JOB])))


@pytest.mark.parametrize("missing", ["image_model", "sound_model", "video_model"])
def test_film_needs_all_three_models(missing):
    service = Service()
    with pytest.raises(MediaError, match="VIDEO_MODEL"):
        film(studio(service, **{missing: None}))
    assert service.requests == []


def test_command_taken_back_stops_the_next_payment():
    """錄三句、立繪都有：第 4 次是定場圖，之後是兩張開頭圖與兩段影片。"""
    for at, paid in ((4, set()), (5, {"images"})):
        kept, service = Kept(PAIR, cancel_at=at), Service()
        with pytest.raises(Cancelled):
            studio(service, Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, [*TALK[:-1], Message("assistant", f"{TALK[-1].text}\n[旁白] {at}")], kept)
        assert set(service.steps()) == {"audio/speech"} | paid and kept.claimed == 0


class UsedUp(Kept):
    def claim(self):
        raise MediaError("今天的影片額度用完了")


def test_day_used_up_is_told_before_writing_anything():
    service = Service()
    with pytest.raises(MediaError, match="額度"):
        studio(service, Director()).film(OWNED, RECENT, UsedUp(OWNED))
    assert service.requests == []


def test_day_used_up_is_the_reason_given_when_resuming():
    kept = Kept(PAIR)
    with pytest.raises(MediaError):
        studio(Service(videos=httpx.Response(402, json={})), Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, TALK, kept)
    service = Service()
    with pytest.raises(MediaError, match="^今天的影片額度用完了$"):
        studio(service, Director()).film(kept.card, TALK, UsedUp(kept.card))
    assert service.requests == []


def test_storyboard_is_kept_when_someone_else_joins_the_story():
    kept = Kept(OWNED)
    with pytest.raises(MediaError):
        studio(Service(**{"videos/j1/content": httpx.Response(503)})).film(OWNED, RECENT, kept)
    card = kept.card.with_npc({"name": "騎士", "description": "x", "look": "a knight"})
    service = Service()
    assert studio(service, Director()).film(card, RECENT, Kept(card)).data and "videos" not in service.steps()


def test_recording_is_tried_again_only_when_the_service_is_busy():
    fine = httpx.Response(200, content=MP3, headers={"content-type": "audio/mpeg"})
    service = Service(**{"audio/speech": [httpx.Response(429), httpx.Response(503), fine]})
    assert film(studio(service))[0].data and service.steps().count("audio/speech") == 3
    for trouble in (httpx.Response(402, json={}), httpx.ReadTimeout("可能已經計費")):
        service = Service(**{"audio/speech": trouble})
        with pytest.raises(MediaError):
            film(studio(service), recent=[*RECENT[:-1], Message("assistant", "[公主] 「喂。」")])
        assert service.steps() == ["audio/speech"]


def test_leftovers_of_another_version_are_made_again():
    """部署了新版，上一版存的配音稿與分鏡欄位不同。"""
    with pytest.raises(MediaError):
        film(studio(Service(videos=httpx.Response(402, json={}))))
    [folder] = (FILES / "films").iterdir()
    for path in folder.iterdir():
        if path.read_bytes().startswith((b"[", b'{"start"')):
            path.write_text('[{"old": 1}]')
    service, director = Service(), Director(SCRIPT, BOARD)
    assert film(studio(service, director))[0].data.startswith(b"FILM")
    assert len(director.prompts) == 2 and service.steps() == ["videos", "videos/j1", "videos/j1/content"]


# --- 指令與每日上限 ---


@pytest.fixture
def filming(tmp_path):
    """開著兩個故事的 bot，每天最多 2 支。改 service.responses 決定服務怎麼回應。"""
    service, path = Service(), tmp_path / "s.db"

    def start():
        return make_bot(Numbered(), StoryStore(path), studio=studio(service, Crew()), video_daily_limit=2)

    bot = start()
    for chat in ("a", "b"):
        story = bot.stories.start(chat, OWNED)
        bot.stories.record_turn(story.id, RECENT[1].text, f"{RECENT[2].text}\n[旁白] {chat}")
    return bot, service, start


def deliver(reply):
    """聊天室收到影片了。"""
    reply.media.delivered()
    return reply


def test_video_command_sends_the_film_and_keeps_the_voice(filming):
    bot, _, _ = filming
    reply = bot.respond("/video", "a")
    assert reply.kind is Kind.MEDIA and reply.media.data.startswith(b"FILM")
    assert bot.stories.active("a").card.voices() == {"公主": VOICES[1].id}


def test_daily_limit_is_shared_by_chats_and_survives_a_restart(filming):
    bot, _, restart = filming
    assert deliver(bot.respond("/video", "a")) and deliver(bot.respond("/video", "b"))
    reply = restart().respond("/video", "a")
    assert reply.kind is Kind.NOTICE and "每天 2 支" in reply.beats[0].text


def test_limit_starts_over_the_next_day_in_taiwan(filming, monkeypatch):
    bot, _, _ = filming
    real = bot_module.datetime

    class Clock(real):
        at = real(2026, 1, 1, 15, 59, tzinfo=bot_module.timezone.utc)  # noqa: UP017

        @classmethod
        def now(cls, tz):
            return cls.at.astimezone(tz)

    monkeypatch.setattr(bot_module, "datetime", Clock)
    assert deliver(bot.respond("/video", "a")) and deliver(bot.respond("/video", "a"))
    assert not bot.respond("/video", "a").media
    Clock.at = real(2026, 1, 1, 16, 1, tzinfo=bot_module.timezone.utc)  # noqa: UP017
    assert bot.respond("/video", "a").media


def test_only_failures_that_cost_nothing_are_given_back(filming):
    bot, service, _ = filming
    service.responses = {"videos": httpx.Response(402, json={})}
    for _ in range(3):
        assert "餘額" in bot.respond("/video", "a").beats[0].text
    service.responses = {"videos": httpx.ReadTimeout("可能已經收到")}
    assert bot.respond("/video", "a").kind is Kind.NOTICE
    service.responses = {}
    assert deliver(bot.respond("/video", "a")).media
    assert "額度" in bot.respond("/video", "a").beats[0].text


def test_paid_film_is_collected_even_when_the_day_is_used_up(filming):
    bot, service, _ = filming
    bot.video_daily_limit = 1
    service.responses = {"videos/j1/content": httpx.Response(503)}
    assert not bot.respond("/video", "a").media
    service.responses = {}
    assert bot.respond("/video", "a").media and service.steps().count("videos") == 1
    # 別的影片就真的沒有額度了，而且什麼都還沒做
    before = len(service.requests)
    assert "額度" in bot.respond("/video", "b").beats[0].text and len(service.requests) == before


def test_day_used_up_while_filming_the_rest_is_told(filming):
    bot, service, _ = filming
    service.responses = {"videos": httpx.Response(402, json={})}
    bot.respond("/video", "a")
    bot.video_daily_limit, service.responses = 0, {}
    assert "額度" in bot.respond("/video", "a").beats[0].text and service.steps().count("videos") == 1


@pytest.mark.parametrize(
    ("change", "again"),
    [
        (lambda card: card.with_npc({"name": "騎士", "description": "x", "look": "a knight"}), False),
        (lambda card: card.with_fields("公主", avatar="new.png"), False),
        (lambda card: card.with_fields("公主", voice="new"), True),
        (lambda card: card.with_fields("公主", look="a new dress"), True),
    ],
)
@pytest.mark.parametrize("finished", [True, False])
def test_only_changes_that_show_in_the_film_film_it_again(filming, change, again, finished):
    bot, service, _ = filming
    service.responses = {} if finished else {"videos/j1/content": httpx.Response(503)}
    bot.respond("/video", "a")
    story = bot.stories.active("a")
    bot.stories.update_card(story.id, change(story.card))
    service.responses, service.requests = {}, []
    assert bot.respond("/video", "a").media
    assert bool({"audio/speech", "videos"} & set(service.steps())) == again


def test_film_made_with_an_old_voice_is_not_sent_as_the_new_one():
    """錄音之後、存立繪之前，玩家用 /voice 換了聲音。"""

    class Changed(Kept):
        def keep(self, traits):
            if any("portrait" in t for t in traits.values()):
                self.card = self.card.with_fields("公主", voice="new")
            return super().keep(traits)

    picture = drawn(jpg())
    kept, service = Changed(PRINCESS.with_fields("公主", voice="old")), Service(images=picture)
    made = studio(service, Crew())
    made.film(kept.card, RECENT, kept)
    made.film(kept.card, RECENT, kept)
    assert [b["input"][0]["voice"] for s, b in service.requests if s == "audio/speech"] == ["old", "new"]


def test_late_upload_does_not_close_the_next_film():
    kept = Kept(OWNED)
    made = studio(Service(), Crew())
    first, second = made.film(OWNED, RECENT, kept), made.film(kept.card, RECENT, kept)
    first.delivered()
    with pytest.raises(MediaError):
        studio(Service(**{"videos/j1/content": httpx.Response(503)}), Crew()).film(kept.card, RECENT, kept)
    second.delivered()
    service = Service()
    assert studio(service, Crew()).film(kept.card, RECENT, kept).data and "videos" not in service.steps()


class Different(Service):
    """每張圖都不一樣；兩張同時在畫時等到彼此都開始，最多等 0.3 秒。"""

    def __init__(self, **responses):
        super().__init__(**responses)
        self.drawn, self.both = itertools.count(), threading.Barrier(2)

    def __call__(self, request):
        response = super().__call__(request)
        if request.url.path.endswith("images"):
            with contextlib.suppress(threading.BrokenBarrierError):
                self.both.wait(0.3)
            return httpx.Response(200, json=drawn(jpg(color=(next(self.drawn) * 40, 0, 0))))
        return response


def test_shots_that_open_the_same_way_share_one_picture(fast):
    fast.setattr(media, "speech_seconds", lambda speech: 8.0)
    board = TALK_BOARD | {"shots": [PAIR_SHOT] * 3}
    kept, service = Kept(PAIR), Different(**{"videos/j1/content": httpx.Response(503)})
    with pytest.raises(MediaError):
        studio(service, Director(TALK_SCRIPT, board)).film(PAIR, TALK, kept)
    assert service.steps().count("images") == 2
    service = Service()
    assert studio(service, Director()).film(kept.card, TALK, kept).data and "videos" not in service.steps()


def test_two_commands_draw_one_portrait():
    card = PRINCESS.with_fields("公主", look="a tall woman")
    service, kept = Different(), Kept(card)
    made = studio(service, Director(SCENE))
    with ThreadPoolExecutor(2) as pool:
        for job in [pool.submit(made.picture, card, RECENT, kept) for _ in range(2)]:
            job.result()
    # 一張立繪，兩張圖
    assert service.steps() == ["images"] * 3


def test_film_that_did_not_arrive_is_sent_again_for_free(filming):
    bot, service, restart = filming
    first = [bot.respond("/video", chat).media for chat in ("a", "b")]
    paid = len(service.requests)
    # 額度已經用完，但是不用重拍
    assert [restart().respond("/video", chat).media for chat in ("a", "b")] == first
    assert len(service.requests) == paid


class Broken(Screen):
    """第一次傳檔案失敗。"""

    failed = False

    async def send_media(self, place, media, sent):
        if not self.failed:
            self.failed = True
            raise ConnectionError("x")
        sent.append(await self.post("影片"))


def test_chat_room_decides_when_the_film_is_done(filming):
    bot, service, _ = filming
    screen = Broken()
    session = ChannelSession(bot, screen)
    screen.chat_id = lambda place: "a"

    def say(text):
        asyncio.run(session.handle(None, text, KENNY, None))
        return list(screen.shown.values())[-1]

    assert "直接重傳" in say("/video")
    assert say("/video") == "影片" and service.steps().count("videos") == 1
    # 送到之後再打一次是重新拍
    assert say("/video") == "影片" and service.steps().count("videos") == 2


def test_broken_recording_is_told_to_the_player_and_costs_nothing(filming, fast):
    bot, service, _ = filming
    fast.setattr(media, "speech_seconds", dub.speech_seconds)
    reply = bot.respond("/video", "a")
    assert reply.kind is Kind.NOTICE and "配音" in reply.beats[0].text
    assert set(service.steps()) == {"audio/speech"}
    fast.setattr(media, "speech_seconds", lambda speech: 3.0)
    assert deliver(bot.respond("/video", "a")).media and deliver(bot.respond("/video", "a")).media


# --- 設定 ---


@pytest.fixture
def models(env):
    for name in ("VIDEO_MODEL", "VIDEO_DAILY_LIMIT"):
        env.delenv(name, raising=False)
    env.setenv("LLM_BASE_URL", BASE)
    env.setenv("LLM_API_KEY", "key")
    env.setenv("IMAGE_MODEL", "draw")
    env.setenv("SOUND_MODEL", "fish-audio/s3-pro:free")
    return env


def test_video_settings(models):
    assert (Settings.from_env().video_model, Settings.from_env().video_daily_limit) == (None, 10)
    models.setenv("VIDEO_MODEL", "film")
    models.setenv("VIDEO_DAILY_LIMIT", "3")
    s = Settings.from_env()
    assert s.video_daily_limit == 3

    class Provider:
        def for_background(self, model):
            return Director(SCENE)

    assert build_studio(s, Provider())._service.video_model == "film"


@pytest.mark.parametrize("change", [("IMAGE_MODEL", ""), ("SOUND_MODEL", ""), ("VIDEO_DAILY_LIMIT", "0")])
def test_video_settings_that_cannot_work_stop_the_start(models, change):
    models.setenv("VIDEO_MODEL", "film")
    models.setenv(*change)
    with pytest.raises(RuntimeError, match="VIDEO"):
        Settings.from_env()



BARE = OWNED.with_fields(PLAYER, look="")
ROLLED = "tanned hands, rolled-up white shirt sleeves"


def worn(look):
    return f"Whatever is visible of the player always looks like this: {look}."


def test_player_gets_a_look_the_first_time_and_keeps_it():
    kept, service, director = Kept(BARE), Service(), Director(SCRIPT, {"look": f" {ROLLED}. "}, BOARD)
    studio(service, director).film(BARE, RECENT, kept)
    assert kept.card.user_look == ROLLED and "<玩家想要的樣子>\n（無）" in director.prompts[1]
    staging, frame = (prompt for prompt, _ in images(service))
    assert worn(ROLLED) in frame and worn(ROLLED) in service.body("videos")["prompt"] and ROLLED not in staging
    assert f"<玩家的樣子>\n{ROLLED}\n" in director.prompts[2]
    # 下一段不再寫一次，照同一句畫
    later, service = [*RECENT, Message("user", "kenny：嗯"), Message("assistant", "[公主] 「哼。」")], Service()
    studio(service, Director(SCRIPT, BOARD)).film(kept.card, later, kept)
    assert worn(ROLLED) in images(service)[-1][0]


@pytest.mark.parametrize(
    "written",
    ["the player's hands are not visible", "The player's hands are not visible.", "The player’s hands are not visible in this shot."],
    ids=["as-asked", "sentence", "curly-and-longer"],
)
def test_look_is_left_out_where_the_player_is_not_seen(written):
    unseen = PAIR_SHOT | {"player": written, "action": "He smiles."}
    service = Service()
    studio(service, Director(TALK_SCRIPT, TALK_BOARD | {"shots": [PAIR_SHOT, unseen]})).film(PAIR, TALK, Kept(PAIR))
    prompts = [b["prompt"] for s, b in service.requests if s in ("images", "videos")]
    assert len(prompts) == 5 and {("bowl" in p, worn(SLEEVES) in p) for p in prompts} == {(True, True), (False, False)}


def test_command_typed_before_the_look_was_written_does_not_pay_again():
    """同一段回覆連打兩次 /video：第二個指令手上是還沒有玩家樣子的設定，輪到它時第一支已經拍好。"""
    card = BARE.with_fields("公主", voice=VOICES[1].id)
    kept = Kept(card)
    first = studio(Service(), Director(SCRIPT, {"look": ROLLED}, BOARD)).film(card, RECENT, kept)
    service, director = Service(), Director()
    assert studio(service, director).film(card, RECENT, kept).data == first.data
    assert service.steps() == [] and director.prompts == []


@pytest.mark.parametrize(
    "answer",
    [RuntimeError("down"), {"look": "公主的袖子"}, {"look": " . "}, {}, {"look": "gray sleeves and " * 14}],
    ids=["down", "chinese", "only-a-dot", "missing", "too-long"],
)
def test_film_is_never_paid_for_when_the_look_cannot_be_written(answer):
    kept, service = Kept(BARE), Service()
    with pytest.raises(MediaError, match="影片沒有做出來：你在影片裡的樣子沒有寫成功"):
        studio(service, Director(SCRIPT, answer)).film(BARE, RECENT, kept)
    assert (set(service.steps()), kept.claimed, kept.card.user_look) == ({"audio/speech"}, 0, "")


@pytest.fixture
def wardrobe(tmp_path):
    """故事拍好了一支影片、還沒送到的 bot：再打一次 /video 會拿到同一支。"""
    service, crew = Service(), Crew()
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"), studio=studio(service, crew))
    story = bot.stories.start("a", OWNED)
    bot.stories.record_turn(story.id, RECENT[1].text, RECENT[2].text)
    bot.respond("/video", "a")
    return bot, service, crew


def say(bot, text, chat="a"):
    return bot.respond(text, chat).beats[0].text


def test_player_is_told_when_a_change_puts_adult_back_in_effect(wardrobe):
    bot, _, _ = wardrobe
    story = bot.stories.active("a")
    bot.stories.update_card(story.id, replace(story.card, adult=True, user_look="the small hands of a teen"))
    assert "沒有作用，因為玩家身分" in say(bot, "/adult")
    assert say(bot, "/mylook 黑色皮手套").endswith("\n\n（成人向恢復作用）")
    assert "成人向：開，" in say(bot, "/adult") and "成人向" not in say(bot, "/mylook 黑色皮手套")


def test_player_changes_their_look_and_the_same_reply_is_filmed_again(wardrobe):
    bot, service, crew = wardrobe
    assert SLEEVES in say(bot, "/mylook")
    assert GLOVES in say(bot, "/mylook 黑色皮手套") and "<玩家想要的樣子>\n黑色皮手套\n" in crew.prompts[-1]
    assert bot.stories.active("a").card.user_look == GLOVES and GLOVES in say(bot, "/mylook")
    paid = service.steps().count("videos")
    assert bot.respond("/video", "a").kind is Kind.MEDIA
    films = [b["prompt"] for s, b in service.requests if s == "videos"]
    assert len(films) == paid + 1 and worn(GLOVES) in films[-1] and SLEEVES not in films[-1]


@pytest.mark.parametrize(
    "trouble, told", [(Refused(), "這個樣子我沒辦法寫"), (RuntimeError("down"), "沒有寫成功"), ("公主的袖子", "沒有寫成功")], ids=["refused", "down", "chinese"]
)
def test_look_that_could_not_be_written_changes_nothing(wardrobe, fast, trouble, told):
    bot, service, crew = wardrobe
    crew.sleeves = trouble
    assert told in say(bot, "/mylook 黑色皮手套")
    assert bot.stories.active("a").card.user_look == SLEEVES
    # 拍好的那一支還能用：直接再給一次，不重接
    fast.setattr(media, "join", lambda clips: 1 / 0)
    assert bot.respond("/video", "a").kind is Kind.MEDIA and service.steps().count("videos") == 1


def test_look_needs_a_story_and_films(wardrobe, tmp_path):
    bot, _, crew = wardrobe
    asked = len(crew.prompts)
    assert say(bot, "/mylook", "nowhere") == NO_STORY and say(bot, "/mylook 手套", "nowhere") == NO_STORY
    assert len(crew.prompts) == asked
    # 沒有製作功能，或只開了圖片與語音：不寫，也不說下一次 /video 會用
    for number, made in enumerate([None, studio(writer=crew, video_model=None)]):
        plain = make_bot(Numbered(), StoryStore(tmp_path / f"{number}.db"), studio=made)
        plain.stories.start("a", BARE)
        assert "還沒決定" in say(plain, "/mylook") and "沒有開啟影片功能" in say(plain, "/mylook 手套")
        assert (plain.stories.active("a").card.user_look, len(crew.prompts)) == ("", asked)


def test_look_written_for_the_first_film_stays_with_the_story(tmp_path):
    service, crew = Service(), Crew()
    bot = make_bot(Numbered(), StoryStore(tmp_path / "s.db"), studio=studio(service, crew))
    story = bot.stories.start("a", BARE)
    for reply in ("[公主] 「哼。」", "[公主] 「早。」"):
        bot.stories.record_turn(story.id, "kenny：嗯", reply)
        deliver(bot.respond("/video", "a"))
        assert bot.stories.active("a").card.user_look == GLOVES
    films = [b["prompt"] for s, b in service.requests if s == "videos"]
    assert len(films) == 2 and all(worn(GLOVES) in prompt for prompt in films)
    assert sum("<玩家想要的樣子>" in prompt for prompt in crew.prompts) == 1


def half_made():
    """拍到一半的影片：回傳（委託人, 存下的分鏡在哪裡, 分鏡）。"""
    kept = Kept(PAIR)
    with pytest.raises(MediaError, match="1/2 段"):
        studio(Flaky(broken=2), Director(TALK_SCRIPT, TALK_BOARD)).film(PAIR, TALK, kept)
    [folder] = (FILES / "films").iterdir()
    [path] = [p for p in folder.iterdir() if p.read_bytes().startswith(b'{"start"')]
    return kept, path, json.loads(path.read_bytes())


@pytest.fixture
def before():
    """玩家還沒有固定樣子的那一版拍到一半的影片：分鏡沒有記玩家的樣子，也沒有記每張圖附不附場景圖。"""
    kept, path, board = half_made()
    assert board.pop("player") == SLEEVES
    for scene in (board["opening"], *(shot["frame"] for shot in board["shots"])):
        del scene["stage"]
    path.write_text(json.dumps(board))
    kept.card = kept.card.with_fields(PLAYER, look="")
    return kept


def test_half_made_film_from_before_players_had_a_look_is_not_bought_again(before):
    """照存下的分鏡補拍剩下的：不重寫、不重畫，也不用先替玩家寫樣子。"""
    service, director = Service(), Director()
    made = studio(service, director).film(before.card, TALK, before)
    assert service.steps() == ["videos", "videos/j1", "videos/j1/content"] and director.prompts == []
    assert made.data.count(b"FILM") == 2 and before.card.user_look == ""


def test_half_made_film_from_before_is_filmed_again_once_the_player_chooses_a_look(before):
    """/mylook 說下一次 /video 開始使用：存下的分鏡沒有那個樣子，重寫重拍。"""
    before.card = before.card.with_fields(PLAYER, look=GLOVES)
    service, director = Service(), Director(TALK_BOARD)
    studio(service, director).film(before.card, TALK, before)
    assert len(director.prompts) == 1 and f"<玩家的樣子>\n{GLOVES}\n" in director.prompts[0]
    assert service.steps().count("videos") == 2 and worn(GLOVES) in service.body("videos")["prompt"]


def test_film_finished_from_an_old_storyboard_is_handed_over_until_the_player_chooses_a_look(before):
    made = studio(Service(), Director()).film(before.card, TALK, before)
    service = Service()
    assert studio(service, Director()).film(before.card, TALK, before).data == made.data and service.steps() == []
    before.card = before.card.with_fields(PLAYER, look=GLOVES)
    service = Service()
    studio(service, Director(TALK_BOARD)).film(before.card, TALK, before)
    assert service.steps().count("videos") == 2


def test_film_finished_before_players_had_a_look_is_still_handed_over():
    """上一版拍好、還沒送到的影片沒有記玩家的樣子：不重拍。"""
    film(studio())
    takes = Takes(FILES / "films", tuple(m.text for m in RECENT))
    used = json.loads(takes.find("used"))
    made, old = takes.find(["film", used]), {name: traits for name, traits in used.items() if name}
    assert made and old != used
    takes.put("used", json.dumps(old).encode())
    takes.put(["film", old], made)
    service, card = Service(), OWNED.with_traits({"公主": {"voice": VOICES[1].id}}).with_fields(PLAYER, look=GLOVES)
    assert studio(service, Director()).film(card, RECENT, Kept(card)).data == made and service.steps() == []
