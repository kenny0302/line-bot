"""角色的圖片：頭像轉成正方形 PNG，立繪轉成 JPEG；沒有頭像的角色依名字產生幾何圖案。

keep_avatar、keep_portrait 用圖片內容取檔名：換一張圖就換一個檔名，不會蓋掉別的故事正在用的圖。
故事設定的快照、影片是否過期、頭像的瀏覽器快取都靠這一點。
"""

import hashlib
import io
import logging
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

log = logging.getLogger(__name__)

SIZE = 256
# 只解這幾種格式：圖片可能來自陌生人，不讓其他解碼器碰到它
FORMATS = ("PNG", "JPEG", "WEBP")
# 像素上限。檔案大小擋不住壓縮率極高的圖：20KB 的 13000×13000 PNG 解開要 2GB 記憶體
MAX_PIXELS = 16_000_000


# 立繪給繪圖模型參考：長邊縮到這個大小；短邊太小的繪圖模型不收
PORTRAIT_SIZE, PORTRAIT_MIN = 1024, 256


class ImageTooLarge(ValueError):
    """圖片的像素尺寸超過 MAX_PIXELS。"""


class ImageTooSmall(ValueError):
    """立繪的短邊小於 PORTRAIT_MIN。"""


def _open(src: Path | bytes) -> Image.Image:
    with Image.open(io.BytesIO(src) if isinstance(src, bytes) else src, formats=FORMATS) as im:
        # open 只讀檔頭，要在 convert 解出全部像素之前檢查
        if im.width * im.height > MAX_PIXELS:
            raise ImageTooLarge(f"{im.width}×{im.height} 超過 {MAX_PIXELS} 像素")
        # 手機拍的照片常常橫著存，靠 EXIF 記下要轉的方向。EXIF 壞掉時照原樣用，圖本身還是好的
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            log.warning("picture EXIF unreadable", exc_info=True)
        return im.convert("RGBA")


def _square_png(src: Path | bytes, out: Path) -> None:
    """裁成置中正方形、縮到 256px、存成 PNG。"""
    im = _open(src)
    side = min(im.size)
    left, top = (im.width - side) // 2, (im.height - side) // 2
    with _whole(out) as part:
        im.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.LANCZOS).save(part, "PNG", optimize=True)


def portrait_jpg(src: Path | bytes, out: Path) -> None:
    """不裁切，長邊縮到 PORTRAIT_SIZE，透明的地方補成淺灰，存成 JPEG。"""
    im = _open(src)
    im.thumbnail((PORTRAIT_SIZE, PORTRAIT_SIZE), Image.LANCZOS)
    if min(im.size) < PORTRAIT_MIN:
        raise ImageTooSmall(f"{im.width}×{im.height} 的短邊不到 {PORTRAIT_MIN} 像素")
    flat = Image.new("RGB", im.size, (224, 224, 224))
    flat.paste(im, mask=im.getchannel("A"))
    with _whole(out) as part:
        flat.save(part, "JPEG", quality=92)


def keep_avatar(src: Path | bytes, folder: Path) -> str:
    """存成頭像，回傳檔名。"""
    return _keep(src, folder, ".png", _square_png)


def keep_portrait(src: Path | bytes, folder: Path) -> str:
    """存成立繪，回傳檔名。"""
    return _keep(src, folder, ".jpg", portrait_jpg)


def _keep(src: Path | bytes, folder: Path, suffix: str, convert: Callable[[bytes, Path], None]) -> str:
    data = src if isinstance(src, bytes) else src.read_bytes()
    out = folder / f"{hashlib.sha256(data).hexdigest()[:16]}{suffix}"
    # 已經有也重存：檔案遺失時 Studio 會用同一個檔名補畫一張，重新上傳要能換回原圖
    convert(data, out)
    return out.name


@contextmanager
def _whole(out: Path) -> Iterator[Path]:
    """先寫到別的檔名，寫完才換成 out：中途失敗、或兩邊同時存同一張圖時，不會留下壞掉的檔案。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(f"{uuid.uuid4().hex}.part")
    try:
        yield part
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)


def identicon(name: str, out_dir: Path) -> str:
    """依名字產生左右對稱的 5×5 圖案頭像；同名永遠相同，回傳檔名。"""
    digest = hashlib.sha256(name.encode()).digest()
    filename = f"auto-{digest[:6].hex()}.png"
    out = out_dir / filename
    if out.exists():
        return filename
    out_dir.mkdir(parents=True, exist_ok=True)
    hue = digest[6] / 255
    fg = tuple(int(c * 255) for c in _hsv(hue, 0.55, 0.85))
    bg = tuple(int(c * 255) for c in _hsv(hue, 0.15, 0.97))
    im = Image.new("RGB", (SIZE, SIZE), bg)
    draw = ImageDraw.Draw(im)
    cell, pad = 40, 28
    for row in range(5):
        for col in range(3):
            if digest[7 + row * 3 + col] % 2:
                for c in {col, 4 - col}:
                    x, y = pad + c * cell, pad + row * cell
                    draw.rectangle((x, y, x + cell - 1, y + cell - 1), fill=fg)
    im.save(out, "PNG", optimize=True)
    return filename


def _hsv(h: float, s: float, v: float) -> tuple[float, float, float]:
    import colorsys

    return colorsys.hsv_to_rgb(h, s, v)
