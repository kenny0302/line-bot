"""把角色說話的影片換成我們自己的配音並加上字幕：找出兩邊每一句的時間，對齊後換掉整條聲音；再把幾段接成一支。"""

import math
import re
import subprocess
import tempfile
from array import array
from collections.abc import Sequence
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

RATE = 16000
STEP = RATE // 100
# 音量超過最大音量的這個比例才算在說話，其餘當成環境音
LOUD = 0.12
# 停頓超過這個秒數算下一句；比 BLIP 短的聲音是雜音，不是說話
PAUSE, BLIP = 0.18, 0.1
# 音量門檻會削掉字頭與字尾，剪的時候前後多留一點
HEAD, TAIL = 0.03, 0.08
# 配音可以放慢、加快的範圍，再多就不自然
SLOWEST, FASTEST = 0.85, 1.25
# 配音原本的音量很小，放大到最大聲時是滿格的這個比例
PEAK = 0.7
# 字幕的字型（Noto Sans TC，OFL 授權），以及說完後再停留幾秒
FONT = Path(__file__).parent / "fonts" / "NotoSansTC-Bold.otf"
LINGER = 0.4
# 影片裡聽不出誰在說話時，配音從這裡開始
LEAD = 0.2
# 同一段鏡頭裡兩句配音之間的停頓
GAP = 0.25
# 對齊時把兩句併成一句的代價：停頓的位置會對不準
MERGE = 0.15
# 一次顯示的字幕最多幾個字
SUBTITLE = 22
# Discord 沒有加成的伺服器只收 10 MB 以內的檔案
MAX_BYTES = 9_500_000
AUDIO_KBPS = 160


def split_text(text: str, limit: int) -> list[str]:
    """把一段話切成不超過 limit 個字的幾段：先在句子之間切，太長才在逗號切，一句話中間不切（所以仍可能超過）。"""
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?\n])(?![。！？!?」』])", text)]
    parts = []
    for sentence in sentences:
        parts += [sentence] if len(sentence) <= limit else re.split(r"(?<=[，、；,;…])(?![，、；,;…。！？!?」』])", sentence)
    pieces: list[str] = []
    for part in filter(None, parts):
        # 只有標點的一段沒有東西可以唸，跟著前後的話
        if pieces and (len(pieces[-1] + part) <= limit or not re.search(r"\w", part) or not re.search(r"\w", pieces[-1])):
            pieces[-1] += part
        else:
            pieces.append(part)
    return [p for p in pieces if re.search(r"\w", p)]


def _ffmpeg(*args: str) -> bytes:
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args]
    done = subprocess.run(command, capture_output=True, timeout=300)
    if done.returncode:
        raise RuntimeError(f"ffmpeg 失敗：{done.stderr.decode(errors='replace')[-300:]}")
    return done.stdout


def _samples(path: Path) -> array:
    return array("h", _ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"))


def _phrases(path: Path) -> list[tuple[float, float]]:
    """每一句開口與收尾的秒數。"""
    pcm = _samples(path)
    levels = [sum(map(abs, pcm[i : i + STEP])) / STEP for i in range(0, len(pcm) - STEP + 1, STEP)]
    # 低於這個音量（滿格是 32767）等於靜音
    floor = max(max(levels, default=0) * LOUD, 30)
    spans: list[list[float]] = []
    for start, end in ((i / 100, (i + 1) / 100) for i, level in enumerate(levels) if level > floor):
        if spans and start - spans[-1][1] <= PAUSE:
            spans[-1][1] = end
        else:
            spans.append([start, end])
    return [(start, end) for start, end in spans if end - start >= BLIP]


def _speaking(path: Path) -> tuple[float, float] | None:
    """整段開口與收尾的秒數；沒有聲音時是 None。"""
    phrases = _phrases(path)
    return (phrases[0][0], phrases[-1][1]) if phrases else None


def _size(path: Path) -> tuple[int, int]:
    reader = imageio_ffmpeg.read_frames(str(path))
    try:
        return next(reader)["size"]
    finally:
        reader.close()


def speech_seconds(speech: bytes) -> float:
    """配音從開口到收尾有幾秒。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "speech"
        path.write_bytes(speech)
        span = _speaking(path)
    return span[1] - span[0] if span else 0


type Span = tuple[float, float]
type Cue = tuple[float, float, float, float]


def _cues(spoken: list[Span], mouth: list[Span], length: float) -> list[Cue]:
    """配音怎麼放進影片：每段是（配音的開始、結束、在影片裡的開始、速度）。"""
    if cues := _match(spoken, mouth):
        return cues
    begin, end = spoken[0][0], spoken[-1][1]
    start, tempo = LEAD, 1.0
    if mouth:
        start, tempo = mouth[0][0], min(max((end - begin) / (mouth[-1][1] - mouth[0][0]), SLOWEST), FASTEST)
    # 說不完比說太快更糟
    tempo = max(tempo, (end - begin) / length)
    return [(begin, end, max(min(start, length - (end - begin) / tempo), 0), tempo)]


def _match(spoken: list[Span], mouth: list[Span]) -> list[Cue] | None:
    """逐句對上嘴型。兩邊斷句不同時，把相鄰的幾句併起來再對；怎麼併都塞不進去時回傳 None。"""
    # best[i, j]：前 i 句配音對上前 j 段嘴型，速度改變最少的對法
    best: dict[tuple[int, int], tuple[float, list[Cue]]] = {(0, 0): (0.0, [])}
    for i in range(1, len(spoken) + 1):
        for j in range(1, len(mouth) + 1):
            options = []
            for a in range(i):
                for b in range(j):
                    if (a, b) not in best:
                        continue
                    begin, end, start = spoken[a][0], spoken[i - 1][1], mouth[b][0]
                    tempo = (end - begin) / (mouth[j - 1][1] - start)
                    if tempo <= FASTEST:
                        cost = (end - begin) * abs(math.log(tempo)) + MERGE * (i - a + j - b - 2)
                        options.append((best[a, b][0] + cost, [*best[a, b][1], (begin, end, start, max(tempo, SLOWEST))]))
            if options:
                best[i, j] = min(options, key=lambda option: option[0])
    return best.get((len(spoken), len(mouth)), (0, None))[1]


def _when(cues: list[Cue], at: float, *, ending: bool = False) -> float:
    """配音裡的某一秒，放進影片後是第幾秒。落在兩段之間時算下一段的開頭；ending 時算上一段的結尾。"""
    # 單獨量一句與接成一條再量，開口與收尾會差幾百分之一秒
    if ending:
        begin, end, start, tempo = next((c for c in reversed(cues) if c[0] < at), cues[0])
    else:
        begin, end, start, tempo = next((c for c in cues if c[1] > at), cues[-1])
    return start + (min(max(at, begin), end) - begin) / tempo


def caption(text: str, size: tuple[int, int], out: Path) -> None:
    """畫一張和畫面一樣大的透明 PNG：字幕在下方置中，白字黑邊，太長就換行。"""
    width, height = size
    font = ImageFont.truetype(FONT, round(height * 0.07))
    lines = [""]
    for char in " ".join(text.split()):
        # 標點不放在行首
        if font.getlength(lines[-1] + char) > width * 0.88 and char not in "，。！？、…」』）～—":
            lines.append("")
        lines[-1] += char
    im = Image.new("RGBA", size)
    ImageDraw.Draw(im).multiline_text(
        (width / 2, height * 0.95),
        "\n".join(line.strip() for line in lines),
        "white",
        font,
        anchor="md",
        align="center",
        stroke_width=max(round(height * 0.008), 2),
        stroke_fill="black",
    )
    im.save(out, "PNG")


def _record(takes: Sequence[bytes], out: Path) -> list[Span]:
    """把幾句錄音接成一條，前後的空白換成固定的停頓；回傳每一句在裡面的開始與結束。"""
    inputs, filters, spans, at = [], [], [], 0.0
    for i, take in enumerate(takes):
        path = out.with_name(f"take{i}")
        path.write_bytes(take)
        if not (span := _speaking(path)):
            raise RuntimeError("配音沒有聲音")
        begin = max(span[0] - HEAD, 0)
        length = span[1] + TAIL - begin
        inputs += ["-i", str(path)]
        filters.append(
            f"[{i}:a]aresample=48000,aformat=channel_layouts=mono,atrim={begin}:{begin + length},asetpts=PTS-STARTPTS,"
            f"apad=whole_dur={length + GAP}[t{i}]"
        )
        spans.append((at + span[0] - begin, at + span[1] - begin))
        at += length + GAP
    joined = "".join(f"[t{i}]" for i in range(len(takes)))
    _ffmpeg(*inputs, "-filter_complex", ";".join(filters) + f";{joined}concat=n={len(takes)}:v=0:a=1[a]", "-map", "[a]", str(out))
    return spans


def _subtitles(takes: list[Span], texts: Sequence[str], cues: list[Cue], length: float) -> list[tuple[str, float, float]]:
    """每條字幕的文字、出現與消失的秒數；一句太長時照字數分配時間，輪流顯示。"""
    shown: list[tuple[str, float, float]] = []
    for (begin, end), text in zip(takes, texts, strict=True):
        parts = split_text(text, SUBTITLE) or [text]
        total, at = sum(map(len, parts)), begin
        # 說完再停一下才消失
        stop = min(_when(cues, end, ending=True) + LINGER, length)
        for part in parts:
            shown.append((part, _when(cues, at), stop))
            at += (end - begin) * len(part) / total
    # 下一條很快接上時直接換
    return [
        (text, start, min(stop, after[1]) if after else stop)
        for (text, start, stop), after in zip(shown, [*shown[1:], None], strict=True)
    ]


def dub(video: bytes, takes: Sequence[bytes], texts: Sequence[str]) -> bytes:
    """回傳依序換成 takes 的 mp4，說到哪一句就顯示 texts 的哪一句；畫面內容與長度不變，原本的聲音全部拿掉。"""
    with tempfile.TemporaryDirectory() as tmp:
        source, voice, out = (Path(tmp) / name for name in ("in.mp4", "voice.wav", "out.mp4"))
        source.write_bytes(video)
        spans = _record(takes, voice)
        _, length = imageio_ffmpeg.count_frames_and_secs(str(source))
        try:
            mouth = _phrases(source)
        except RuntimeError:
            # 影片沒有聲音軌
            mouth = []
        gain = PEAK * 32767 / max(map(abs, _samples(voice)))
        cues = _cues(_phrases(voice), mouth, length)
        # adelay 之後要重編時間戳，否則寫成 AAC 時開頭的空白會不見
        graph = [f"[1:a]asplit={len(cues)}" + "".join(f"[s{i}]" for i in range(len(cues)))]
        graph += [
            f"[s{i}]atrim={max(begin - HEAD, 0)}:{end + TAIL},asetpts=PTS-STARTPTS,atempo={tempo:.4f},volume={gain:.3f},"
            f"aresample=48000,adelay={round(max(start - min(HEAD, begin) / tempo, 0) * 1000)}:all=1,asetpts=N/SR/TB,apad[c{i}]"
            for i, (begin, end, start, tempo) in enumerate(cues)
        ]
        graph.append("".join(f"[c{i}]" for i in range(len(cues))) + f"amix=inputs={len(cues)}:normalize=0[a]")
        captions, picture = [], "0:v:0"
        for i, (text, start, stop) in enumerate(_subtitles(spans, texts, cues, length)):
            path = Path(tmp) / f"text{i}.png"
            caption(text, _size(source), path)
            captions += ["-i", str(path)]
            graph.append(f"[{picture}][{i + 2}:v]overlay=enable='between(t,{start:.3f},{stop:.3f})'[v{i}]")
            picture = f"v{i}"
        graph.append(f"[{picture}]format=yuv420p[v]")
        _ffmpeg(
            *("-i", str(source), "-i", str(voice), *captions, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]"),
            *("-t", str(length), "-c:v", "libx264", "-preset", "fast", "-crf", "18"),
            *("-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart", str(out)),
        )
        return out.read_bytes()


def last_frame(clip: bytes) -> bytes:
    """影片的最後一格（PNG）。"""
    with tempfile.TemporaryDirectory() as tmp:
        path, out = Path(tmp) / "clip.mp4", Path(tmp) / "last.png"
        path.write_bytes(clip)
        # 每一格都寫到同一個檔案，留下來的就是最後一格。從尾端往回算的是最長的音軌或畫面，
        # 聲音比畫面長很多時最後幾秒沒有畫面，就整支讀完
        for near_end in (["-sseof", "-1"], []):
            _ffmpeg(*near_end, "-i", str(path), "-an", "-update", "1", str(out))
            if out.is_file():
                break
        return out.read_bytes()


def join(clips: Sequence[bytes]) -> bytes:
    """把幾段影片依序接成一支，大小不超過 MAX_BYTES。"""
    if len(clips) == 1 and len(clips[0]) <= MAX_BYTES:
        return clips[0]
    with tempfile.TemporaryDirectory() as tmp:
        inputs, parts, length, size = [], [], 0.0, None
        for i, clip in enumerate(clips):
            path = Path(tmp) / f"{i}.mp4"
            path.write_bytes(clip)
            inputs += ["-i", str(path)]
            size = size or _size(path)
            seconds = imageio_ffmpeg.count_frames_and_secs(str(path))[1]
            length += seconds
            parts.append(
                f"[{i}:v:0]scale={size[0]}:{size[1]},setsar=1,fps=24,format=yuv420p[v{i}];"
                f"[{i}:a:0]aresample=48000,aformat=channel_layouts=mono,apad,atrim=0:{seconds}[a{i}]"
            )
        both = "".join(f"[v{i}][a{i}]" for i in range(len(clips)))
        # 留一成給封裝與碼率的起伏
        kbps = min(int(MAX_BYTES * 8 / 1000 / length * 0.9) - AUDIO_KBPS, 4000)
        out = Path(tmp) / "out.mp4"
        _ffmpeg(
            *(*inputs, "-filter_complex", ";".join(parts) + f";{both}concat=n={len(clips)}:v=1:a=1[v][a]", "-map", "[v]", "-map", "[a]"),
            *("-c:v", "libx264", "-preset", "fast", "-crf", "19", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k"),
            *("-c:a", "aac", "-b:a", f"{AUDIO_KBPS}k", "-movflags", "+faststart", str(out)),
        )
        return out.read_bytes()
