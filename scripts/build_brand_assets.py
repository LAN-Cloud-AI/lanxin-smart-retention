#!/usr/bin/env python3
"""从兰芯云朵官网官方 SVG 标志（lan-mark-bright.svg / lan-mark-black.svg）生成全套真透明背景高清 PNG / ICO 资产。"""

from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[1]
SVG_DIR = REPO_ROOT / "packages" / "design-system" / "brand" / "svg"
OUT_DIR = REPO_ROOT / "packages" / "design-system" / "brand"
WEBSITE_LOGO_DIR = REPO_ROOT / "website" / "assets" / "logo"
WEBSITE_SHARE_DIR = REPO_ROOT / "website" / "assets" / "share"

BRAND_BLUE = (0, 82, 217)  # 兰芯云朵官网主色 #0052D9

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
]

FONT_CANDIDATES = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
]


def _find_chrome() -> str:
    for cand in CHROME_CANDIDATES:
        if cand and Path(cand).is_file():
            return cand
    raise RuntimeError("Headless Chrome/Chromium is required to rasterize SVG brand marks with true alpha.")


def _rasterize_svg_alpha(svg_path: Path, width: int, height: int) -> Image.Image:
    """Use headless Chrome canvas to rasterize an SVG with full clipPath/mask support and true alpha."""
    chrome = _find_chrome()
    svg_b64 = base64.b64encode(svg_path.read_bytes()).decode("ascii")
    html = f"""<!doctype html><html><body>
<canvas id="c" width="{width}" height="{height}"></canvas>
<pre id="out"></pre>
<script>
const img = new Image();
img.onload = () => {{
  const c = document.getElementById('c');
  const ctx = c.getContext('2d');
  ctx.clearRect(0, 0, {width}, {height});
  ctx.drawImage(img, 0, 0, {width}, {height});
  document.getElementById('out').textContent = 'DATAURL_START:' + c.toDataURL('image/png') + ':DATAURL_END';
}};
img.src = 'data:image/svg+xml;base64,{svg_b64}';
</script></body></html>"""
    with tempfile.TemporaryDirectory(prefix="lx-svg-") as td:
        hp = Path(td) / "render.html"
        hp.write_text(html, encoding="utf-8")
        res = subprocess.run(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                "--virtual-time-budget=3000",
                f"--user-data-dir={td}/prof",
                "--dump-dom",
                hp.as_uri(),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    m = re.search(r"DATAURL_START:data:image/png;base64,([A-Za-z0-9+/=]+):DATAURL_END", res.stdout)
    if not m:
        raise RuntimeError(f"Failed to rasterize SVG {svg_path.name}")
    img = Image.open(io.BytesIO(base64.b64decode(m.group(1)))).convert("RGBA")
    bbox = img.getbbox()
    return img.crop(bbox) if bbox else img


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            for idx in (2, 1, 0):  # prefer Semibold/Medium in PingFang.ttc
                try:
                    return ImageFont.truetype(path, size=size, index=idx)
                except Exception:
                    continue
    return ImageFont.load_default()


def _recolor_dark_cutout(white_mark: Image.Image, target_rgba: tuple[int, int, int, int]) -> Image.Image:
    """In lan-mark-black.svg, the inner cloud cutout is painted #181D27. Replace dark pixels with target_rgba."""
    out = white_mark.copy()
    px = out.load()
    w, h = out.size
    tr, tg, tb, ta = target_rgba
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a < 10:
                continue
            lum = (r * 299 + g * 587 + b * 114) // 1000
            if lum < 90:
                px[x, y] = (tr, tg, tb, int(ta * a / 255))
            elif lum < 235:
                # Anti-aliased boundary between white stroke and #181D27 cutout
                t = (lum - 90) / (235 - 90)
                if ta == 0:
                    px[x, y] = (255, 255, 255, int(a * t))
                else:
                    nr = int(tr * (1 - t) + 255 * t)
                    ng = int(tg * (1 - t) + 255 * t)
                    nb = int(tb * (1 - t) + 255 * t)
                    px[x, y] = (nr, ng, nb, a)
    return out


def _recolor_white_cutout_to_alpha(blue_mark: Image.Image) -> Image.Image:
    """In lan-mark-bright.svg, the inner cloud cutout is painted pure white (#FFFFFF).
    Un-premultiply white against #0052D9 (r=0) so logo-blue.png has true transparent alpha."""
    out = blue_mark.copy()
    px = out.load()
    w, h = out.size
    br, bg, bb = BRAND_BLUE
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a == 0:
                continue
            ink = 1.0 - (r / 255.0)
            na = max(0, min(255, round(a * ink)))
            if na == 0:
                px[x, y] = (0, 0, 0, 0)
            else:
                px[x, y] = (br, bg, bb, na)
    return out


def _compose_mark_only(mark: Image.Image, height: int) -> Image.Image:
    """Render ONLY the LAN emblem (no '兰芯云朵' text) centered on a crisp transparent canvas."""
    mark_h = max(1, round(height * 0.78))
    mark_w = max(1, round(mark.width * (mark_h / mark.height)))
    mark_r = mark.resize((mark_w, mark_h), Image.Resampling.LANCZOS)

    pad_x = max(2, round(height * 0.04))
    total_w = mark_w + pad_x * 2
    canvas = Image.new("RGBA", (total_w, height), (0, 0, 0, 0))
    canvas.alpha_composite(mark_r, (pad_x, (height - mark_h) // 2))
    return canvas


def _make_square_icon(white_mark_blue_cutout: Image.Image, size: int) -> Image.Image:
    """Create a crisp #0052D9 rounded-square app icon / favicon with centered white LAN mark."""
    ss = max(size * 4, 256)
    canvas = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    radius = int(ss * 0.22)
    draw.rounded_rectangle([(0, 0), (ss - 1, ss - 1)], radius=radius, fill=(*BRAND_BLUE, 255))

    pad_x = int(ss * 0.11)
    inner_w = ss - pad_x * 2
    ratio = inner_w / white_mark_blue_cutout.width
    mw = inner_w
    mh = max(1, round(white_mark_blue_cutout.height * ratio))
    resized = white_mark_blue_cutout.resize((mw, mh), Image.Resampling.LANCZOS)
    canvas.alpha_composite(resized, ((ss - mw) // 2, (ss - mh) // 2))
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def _make_wechat_share_logo(white_mark_blue_cutout: Image.Image, size: int = 600) -> Image.Image:
    """Create an opaque 600x600 #0052D9 square share thumbnail with centered white LAN mark for WeChat/WeCom cards."""
    ss = size * 2
    canvas = Image.new("RGBA", (ss, ss), (*BRAND_BLUE, 255))
    pad_x = int(ss * 0.14)
    inner_w = ss - pad_x * 2
    ratio = inner_w / white_mark_blue_cutout.width
    mw = inner_w
    mh = max(1, round(white_mark_blue_cutout.height * ratio))
    resized = white_mark_blue_cutout.resize((mw, mh), Image.Resampling.LANCZOS)
    canvas.alpha_composite(resized, ((ss - mw) // 2, (ss - mh) // 2))
    return canvas.resize((size, size), Image.Resampling.LANCZOS).convert("RGB")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    mark_bright = _recolor_white_cutout_to_alpha(
        _rasterize_svg_alpha(SVG_DIR / "lan-mark-bright.svg", 920, 352)
    )
    mark_black_raw = _rasterize_svg_alpha(SVG_DIR / "lan-mark-black.svg", 920, 352)

    # White mark with transparent inner cloud cutout for any dark/colored navbar
    mark_white_alpha = _recolor_dark_cutout(mark_black_raw, (0, 0, 0, 0))
    # White mark with #0052D9 inner cloud cutout for #0052D9 square app icon / favicon
    mark_white_on_blue = _recolor_dark_cutout(mark_black_raw, (*BRAND_BLUE, 255))

    logo_blue_2x = _compose_mark_only(mark_bright, 56)
    logo_blue_1x = logo_blue_2x.resize(
        (max(1, logo_blue_2x.width // 2), max(1, logo_blue_2x.height // 2)),
        Image.Resampling.LANCZOS,
    )
    logo_white_2x = _compose_mark_only(mark_white_alpha, 56)
    logo_white_1x = logo_white_2x.resize(
        (max(1, logo_white_2x.width // 2), max(1, logo_white_2x.height // 2)),
        Image.Resampling.LANCZOS,
    )

    logo_blue_2x.save(OUT_DIR / "logo-blue@2x.png")
    logo_blue_1x.save(OUT_DIR / "logo-blue.png")
    logo_white_2x.save(OUT_DIR / "logo-white@2x.png")
    logo_white_1x.save(OUT_DIR / "logo-white.png")

    icons: dict[int, Image.Image] = {}
    for sz in (16, 32, 48, 180, 192, 512):
        ic = _make_square_icon(mark_white_on_blue, sz)
        ic.save(OUT_DIR / f"icon-{sz}.png")
        icons[sz] = ic

    icons[48].save(
        OUT_DIR / "favicon.ico",
        format="ICO",
        sizes=[(16, 16), (32, 32), (48, 48)],
    )

    if WEBSITE_LOGO_DIR.is_dir():
        shutil.copy2(OUT_DIR / "icon-180.png", WEBSITE_LOGO_DIR / "icon-180.png")
    shutil.copy2(OUT_DIR / "favicon.ico", REPO_ROOT / "website" / "favicon.ico")
    shutil.copy2(OUT_DIR / "icon-180.png", REPO_ROOT / "website" / "apple-touch-icon.png")

    WEBSITE_SHARE_DIR.mkdir(parents=True, exist_ok=True)
    share_img = _make_wechat_share_logo(mark_white_on_blue, 600)
    share_path = WEBSITE_SHARE_DIR / "lanxin-logo-share.jpg"
    share_img.save(share_path, format="JPEG", quality=88, optimize=True, progressive=True)

    print(f"Rebuilt official LAN Cloud AI brand assets in {OUT_DIR}")


if __name__ == "__main__":
    main()
