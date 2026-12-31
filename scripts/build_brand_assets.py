#!/usr/bin/env python3
"""从兰芯云朵官方品牌标志生成全套真透明背景高清 PNG / ICO 资产。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
SVG_DIR = REPO_ROOT / "packages" / "design-system" / "brand" / "svg"
OUT_DIR = REPO_ROOT / "packages" / "design-system" / "brand"

FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            for idx in (2, 1, 0):  # prefer Semibold/Medium in PingFang.ttc
                try:
                    return ImageFont.truetype(path, size=size, index=idx)
                except Exception:
                    continue
    return ImageFont.load_default()


def _load_cloud_mark() -> Image.Image:
    src = SVG_DIR / "logo无背景蓝色-180.png"
    img = Image.open(src).convert("RGBA")
    bbox = img.getbbox()
    if bbox:
        img = img.crop(bbox)
    return img


def _make_white_mark(mark: Image.Image) -> Image.Image:
    """Convert blue cloud mark with white >_ glyph into a crisp monochrome white mark preserving the >_ cutout."""
    w, h = mark.size
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    px_in = mark.load()
    px_out = out.load()
    for y in range(h):
        for x in range(w):
            r, g, b, a = px_in[x, y]
            if a < 10:
                continue
            # White interior prompt (>_): high r, g, b -> punch out semi-transparent so it reads sharply on dark headers
            if r > 200 and g > 200 and b > 200:
                px_out[x, y] = (255, 255, 255, int(a * 0.22))
            else:
                px_out[x, y] = (255, 255, 255, a)
    return out


def _compose_wordmark(
    mark: Image.Image,
    text: str,
    text_rgb: tuple[int, int, int],
    height: int,
) -> Image.Image:
    mark_h = int(height * 0.72)
    mark_w = max(1, round(mark.width * (mark_h / mark.height)))
    mark_r = mark.resize((mark_w, mark_h), Image.Resampling.LANCZOS)

    font = _load_cjk_font(int(height * 0.46))
    dummy = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    bbox = dummy.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    pad_x = max(4, int(height * 0.10))
    gap = max(10, int(height * 0.18))
    total_w = pad_x * 2 + mark_w + gap + tw + 4

    canvas = Image.new("RGBA", (total_w, height), (0, 0, 0, 0))
    canvas.alpha_composite(mark_r, (pad_x, (height - mark_h) // 2))

    draw = ImageDraw.Draw(canvas)
    tx = pad_x + mark_w + gap - bbox[0]
    ty = (height - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=(*text_rgb, 255), font=font)
    return canvas


def _make_square_icon(mark: Image.Image, size: int) -> Image.Image:
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pad = max(1, int(size * 0.08))
    inner = size - pad * 2
    ratio = min(inner / mark.width, inner / mark.height)
    w = max(1, round(mark.width * ratio))
    h = max(1, round(mark.height * ratio))
    resized = mark.resize((w, h), Image.Resampling.LANCZOS)
    canvas.alpha_composite(resized, ((size - w) // 2, (size - h) // 2))
    return canvas


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mark_blue = _load_cloud_mark()
    mark_white = _make_white_mark(mark_blue)

    logo_blue_2x = _compose_wordmark(mark_blue, "兰芯云朵", (20, 71, 230), 72)
    logo_blue_1x = logo_blue_2x.resize(
        (max(1, logo_blue_2x.width // 2), max(1, logo_blue_2x.height // 2)),
        Image.Resampling.LANCZOS,
    )
    logo_white_2x = _compose_wordmark(mark_white, "兰芯云朵", (255, 255, 255), 72)
    logo_white_1x = logo_white_2x.resize(
        (max(1, logo_white_2x.width // 2), max(1, logo_white_2x.height // 2)),
        Image.Resampling.LANCZOS,
    )

    logo_blue_2x.save(OUT_DIR / "logo-blue@2x.png")
    logo_blue_1x.save(OUT_DIR / "logo-blue.png")
    logo_white_2x.save(OUT_DIR / "logo-white@2x.png")
    logo_white_1x.save(OUT_DIR / "logo-white.png")

    icons = {}
    for sz in (16, 32, 48, 180, 192, 512):
        ic = _make_square_icon(mark_blue, sz)
        ic.save(OUT_DIR / f"icon-{sz}.png")
        icons[sz] = ic

    icons[48].save(
        OUT_DIR / "favicon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48)],
    )
    print(f"Rebuilt crisp alpha brand assets in {OUT_DIR}")


if __name__ == "__main__":
    main()
