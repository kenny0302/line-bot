"""角色頭像：使用者提供的圖片轉成正方形 PNG；沒有圖的角色依名字產生幾何圖案頭像。"""

import hashlib
import io
from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 256
# 只解這幾種格式：圖片可能來自陌生人，不讓其他解碼器碰到它
FORMATS = ("PNG", "JPEG", "WEBP")
# 像素上限。檔案大小擋不住壓縮率極高的圖：20KB 的 13000×13000 PNG 解開要 2GB 記憶體
MAX_PIXELS = 16_000_000


class ImageTooLarge(ValueError):
    """圖片的像素尺寸超過 MAX_PIXELS。"""


def square_png(src: Path | bytes, out: Path) -> str:
    """裁成置中正方形、縮到 256px、存成 PNG，回傳檔名。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(io.BytesIO(src) if isinstance(src, bytes) else src, formats=FORMATS) as im:
        # open 只讀檔頭，要在 convert 解出全部像素之前檢查
        if im.width * im.height > MAX_PIXELS:
            raise ImageTooLarge(f"{im.width}×{im.height} 超過 {MAX_PIXELS} 像素")
        im = im.convert("RGBA")
        side = min(im.size)
        left, top = (im.width - side) // 2, (im.height - side) // 2
        im.crop((left, top, left + side, top + side)).resize((SIZE, SIZE), Image.LANCZOS).save(out, "PNG", optimize=True)
    return out.name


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
