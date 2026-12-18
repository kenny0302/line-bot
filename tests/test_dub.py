"""配音對齊：用 ffmpeg 合成的影片與聲音，檢查換上去的聲音在什麼時間出現。"""

import pytest
from PIL import Image

from line_bot import dub


def make(tmp_path, *, start=1.0, end=4.0, hz=300, length=5.0, noise=0.0, picture=False, audio=True, last=(9, 9), loud=0.5, blip=9):
    """一段 start 到 end（以及 last）有聲音的檔案；picture 時是影片，否則是 mp3。"""
    out = tmp_path / ("clip.mp4" if picture else "voice.mp3")
    tone = f"aevalsrc='{loud}*sin(2*PI*{hz}*t)*(between(t,{start},{end})+between(t,{last[0]},{last[1]})+between(t,{blip},{blip}+0.04))+{noise}*sin(2*PI*90*t)':s=48000:d={length}"
    args = ["-f", "lavfi", "-i", tone] if audio else []
    if picture:
        args += ["-f", "lavfi", "-i", f"testsrc=s=160x90:r=24:d={length}", "-pix_fmt", "yuv420p", "-shortest"]
    dub._ffmpeg(*args, str(out))
    return out.read_bytes()


def heard(tmp_path, video):
    path = tmp_path / "result.mp4"
    path.write_bytes(video)
    return dub._speaking(path)


def seconds(tmp_path, video):
    path = tmp_path / "result.mp4"
    path.write_bytes(video)
    return dub.imageio_ffmpeg.count_frames_and_secs(str(path))


def near(expected):
    return pytest.approx(expected, abs=0.12)


def test_speech_seconds_ignores_silence_around_it(tmp_path):
    assert dub.speech_seconds(make(tmp_path, start=1.5, end=3.5)) == near(2)
    assert dub.speech_seconds(make(tmp_path, start=9, end=9)) == 0


def test_voice_starts_and_ends_with_the_mouth(tmp_path):
    # 影片裡 1 到 4 秒在說話，背景有很小的環境音；配音長 2.6 秒，前面空 0.5 秒
    video = make(tmp_path, start=1, end=4, noise=0.01, picture=True)
    result = dub.dub(video, [make(tmp_path, start=0.5, end=3.1, hz=500, length=4)], ["字幕"])
    assert heard(tmp_path, result) == (near(1), near(4))
    assert seconds(tmp_path, result) == seconds(tmp_path, video)


@pytest.mark.parametrize(
    ("mouth", "spoken", "span"),
    [
        # 差太多時不硬拉：放慢、加快都有限度
        ((0.5, 4.5), 1.7, (0.5, 2.5)),
        ((1, 2), 2.5, (1, 3)),
        # 開口太晚，照著開始會被切掉：提早開始
        ((4, 4.8), 2.5, (3, 5)),
    ],
)
def test_line_is_never_cut_off_or_stretched_too_far(tmp_path, mouth, spoken, span):
    video = make(tmp_path, start=mouth[0], end=mouth[1], picture=True)
    result = dub.dub(video, [make(tmp_path, start=0, end=spoken, length=spoken + 0.5)], ["字幕"])
    assert heard(tmp_path, result) == (near(span[0]), near(span[1]))


@pytest.mark.parametrize("loud", [0.02, 0.9])
def test_line_is_loud_enough_however_quiet_it_was_recorded(tmp_path, loud):
    result = tmp_path / "result.mp4"
    result.write_bytes(dub.dub(make(tmp_path, picture=True), [make(tmp_path, loud=loud)], ["字幕"]))
    assert max(map(abs, dub._samples(result))) / 32767 == pytest.approx(dub.PEAK, abs=0.1)


def test_each_phrase_follows_the_mouth(tmp_path):
    # 兩邊都是兩句，停頓的長度不同；影片最後還有一聲很短的雜音
    video = make(tmp_path, start=0.5, end=1.5, last=(3, 4), blip=4.6, picture=True)
    result = dub.dub(video, [make(tmp_path, start=0, end=1.1, last=(1.5, 2.4), length=3)], ["字幕"])
    path = tmp_path / "result.mp4"
    path.write_bytes(result)
    assert dub._phrases(path) == [(near(0.5), near(1.5)), (near(3), near(4))]


def test_phrase_much_shorter_than_the_mouth_still_starts_with_it(tmp_path):
    video = make(tmp_path, start=0.5, end=1.5, last=(2.5, 4.5), picture=True)
    result = dub.dub(video, [make(tmp_path, start=0, end=1, last=(1.5, 2.35), length=3)], ["字幕"])
    path = tmp_path / "result.mp4"
    path.write_bytes(result)
    assert dub._phrases(path) == [(near(0.5), near(1.5)), (near(2.5), near(3.5))]


def test_line_longer_than_the_video_is_sped_up_until_it_fits(tmp_path):
    # 最後一個字在 5.6 到 6 秒；沒有加快的話會被切掉，聽到的就停在 2 秒
    speech = make(tmp_path, start=0, end=2, last=(5.6, 6), length=6.5)
    result = dub.dub(make(tmp_path, picture=True, audio=False), [speech], ["字幕"])
    assert heard(tmp_path, result) == (near(0), near(5))


@pytest.mark.parametrize("silent", [{"audio": False}, {"start": 9, "end": 9}])
def test_video_without_a_voice_still_gets_the_line(tmp_path, silent):
    result = dub.dub(make(tmp_path, picture=True, **silent), [make(tmp_path, start=0, end=2, length=3)], ["字幕"])
    assert heard(tmp_path, result) == (near(dub.LEAD), near(dub.LEAD + 2))


def test_broken_files_are_refused(tmp_path):
    with pytest.raises(RuntimeError):
        dub.speech_seconds(b"not audio")
    with pytest.raises(RuntimeError):
        dub.dub(make(tmp_path, picture=True), [make(tmp_path, start=9, end=9)], ["字幕"])


def frame(path, at):
    """那一秒的畫面下方三分之一，灰階。"""
    raw = dub._ffmpeg("-ss", str(at), "-i", str(path), "-frames:v", "1", "-vf", "crop=iw:ih/3:0:ih*2/3", "-pix_fmt", "gray", "-f", "rawvideo", "-")
    return list(raw)


def test_subtitle_is_shown_only_while_the_line_is_spoken(tmp_path):
    video = make(tmp_path, start=1, end=3, picture=True)
    before, after = tmp_path / "before.mp4", tmp_path / "after.mp4"
    before.write_bytes(video)
    after.write_bytes(dub.dub(video, [make(tmp_path, start=0, end=2, length=3)], ["這次別再弄丟了"]))

    def changed(at):
        pairs = zip(frame(before, at), frame(after, at), strict=True)
        return sum(abs(a - b) > 60 for a, b in pairs)

    assert changed(0.5) < 20 and changed(2) > 200 and changed(4.5) < 20


@pytest.mark.parametrize(("text", "rows"), [("短句", 1), ("這句很長" * 8, 2), ("", 0)], ids=["short", "long", "empty"])
def test_caption_wraps_inside_the_picture(tmp_path, text, rows):
    out = tmp_path / "c.png"
    dub.caption(text, (720, 416), out)
    with Image.open(out) as im:
        box = im.getchannel("A").getbbox()
    if not rows:
        assert box is None
        return
    left, top, right, bottom = box
    assert left > 10 and right < 710 and bottom < 416 and abs(left + right - 720) < 12
    assert round((bottom - top) / 38) == rows


def test_pauses_that_differ_are_merged_until_the_phrases_match(tmp_path):
    # 配音多停了一次：前兩句併起來對上第一段嘴型，最後一句仍然對得準
    cues = dub._cues([(0, 1), (1.3, 2), (3, 4)], [(0.5, 2.5), (3.5, 4.5)], 5)
    assert [(begin, end, start) for begin, end, start, _ in cues] == [(0, 2, 0.5), (3, 4, 3.5)]


def test_several_lines_follow_each_other_with_their_own_subtitles(tmp_path, monkeypatch):
    shown = []
    monkeypatch.setattr(dub, "caption", lambda text, size, out, draw=dub.caption: shown.append(text) or draw(text, size, out))
    video = make(tmp_path, start=0.5, end=1.5, last=(2.5, 4), picture=True)
    takes = [make(tmp_path, start=1, end=2, length=4), make(tmp_path, start=0.3, end=1.8, length=2)]
    path = tmp_path / "result.mp4"
    path.write_bytes(dub.dub(video, takes, ["第一句。", "第二句。"]))
    assert dub._phrases(path) == [(near(0.5), near(1.5)), (near(2.5), near(4))]
    assert shown == ["第一句。", "第二句。"]


def test_subtitles_take_turns_and_stay_a_moment_after_the_last_word():
    cues = [(0.0, 4.0, 1.0, 1.0), (5.0, 6.0, 6.0, 1.0)]
    texts = ["這是很長的第一個句子喔，真的。這是很長的第二個句子喔，真的。", "短句。"]
    got = dub._subtitles([(0, 4), (5, 6)], texts, cues, 10)
    assert [text for text, _, _ in got] == ["這是很長的第一個句子喔，真的。", "這是很長的第二個句子喔，真的。", "短句。"]
    assert [(a, b) for _, a, b in got] == [(1, 3), (3, near(5.4)), (6, near(7.4))]


@pytest.mark.parametrize(
    ("text", "pieces"),
    [
        ("早。你好嗎？", ["早。你好嗎？"]),
        ("第一句話說完了。第二句話說完了！", ["第一句話說完了。", "第二句話說完了！"]),
        # 太長的一句才在逗號切；引號與連續的標點不拆開
        ("這一句非常非常長，所以要切開……對吧？！", ["這一句非常非常長，", "所以要切開……對吧？！"]),
        ("………………普通。", ["………………普通。"]),
        ("沒有標點的一句話就算太長也不切", ["沒有標點的一句話就算太長也不切"]),
        ("……", []),
    ],
)
def test_text_is_split_between_sentences(text, pieces):
    assert dub.split_text(text, 12) == pieces


def test_clips_are_joined_in_order_and_fit_the_upload_limit(tmp_path, monkeypatch):
    clips = [make(tmp_path, start=1, end=2, length=3, picture=True), make(tmp_path, start=1, end=2, length=4, picture=True)]
    assert dub.join(clips[:1]) == clips[0]
    path = tmp_path / "result.mp4"
    path.write_bytes(dub.join(clips))
    assert dub._phrases(path) == [(near(1), near(2)), (near(4), near(5))]
    assert dub.imageio_ffmpeg.count_frames_and_secs(str(path))[1] == near(7)
    # 雜訊很難壓縮，不限制大小時會超過
    noisy = tmp_path / "noisy.mp4"
    dub._ffmpeg("-f", "lavfi", "-i", "nullsrc=s=320x180:r=24:d=4,geq=random(1)*255:128:128", "-f", "lavfi", "-i", "sine=d=4", "-crf", "10", str(noisy))
    monkeypatch.setattr(dub, "MAX_BYTES", 600_000)
    assert len(noisy.read_bytes()) > 600_000 and len(dub.join([noisy.read_bytes()])) <= 600_000


def test_subtitle_stays_for_the_whole_line_when_the_two_measurements_differ_a_little():
    # 單獨量時 4.84 開口、4.45 收尾，接成一條再量是 4.88 與 4.48
    cues = [(0.0, 4.48, 0.2, 1.0), (4.88, 11.1, 5.7, 1.0)]
    got = dub._subtitles([(0, 4.45), (4.84, 11.14)], ["第一句。", "第二句。"], cues, 13)
    assert got == [("第一句。", near(0.2), near(5.05)), ("第二句。", near(5.7), near(12.3))]


def test_last_frame_is_the_very_last_one(tmp_path):
    from io import BytesIO

    from PIL import Image

    clip = tmp_path / "clip.mp4"
    # 24 格，只有最後一格是藍的
    dub._ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=1,drawbox=color=blue:t=fill:enable='gte(n,23)'", str(clip))
    red, _, blue = Image.open(BytesIO(dub.last_frame(clip.read_bytes()))).convert("RGB").getpixel((160, 90))
    assert blue > 150 > 60 > red


def test_last_frame_is_found_when_the_sound_is_much_longer(tmp_path):
    clip = tmp_path / "clip.mp4"
    dub._ffmpeg("-f", "lavfi", "-i", "color=red:s=320x180:r=24:d=1", "-f", "lavfi", "-i", "sine=d=4", str(clip))
    assert dub.last_frame(clip.read_bytes())
