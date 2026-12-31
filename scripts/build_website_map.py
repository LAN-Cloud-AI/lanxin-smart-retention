#!/usr/bin/env python3
"""从 maps/store-map/assets/china.geojson 与 stores.json 生成官网专用真实中国网点热力矢量图（浅色/深色双态）。"""
from __future__ import annotations

import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GEOJSON_PATH = ROOT / "maps" / "store-map" / "assets" / "china.geojson"
STORES_PATH = ROOT / "maps" / "store-map" / "assets" / "stores.json"
OUT_DIR = ROOT / "website" / "assets" / "maps"

MAP_W = 640.0
MAP_H = 470.0
MAP_PAD = 18.0
DISPLAY_CENTER_LAT = 35.0
SOUTH_SEA_BASE_LAT = 18.0
SOUTH_SEA_COMPRESSION = 0.35

# 重点 30 城客户高密热力中心（真实经纬度与强度半径）
HEAT_HUBS = [
    (121.47, 31.23, 46, "hot"),   # 上海/长三角
    (120.15, 30.28, 30, "warm"),  # 杭州
    (118.80, 32.06, 26, "warm"),  # 南京
    (116.40, 39.90, 44, "hot"),   # 北京/京津冀
    (113.26, 23.13, 42, "hot"),   # 广州/大湾区
    (114.06, 22.54, 34, "hot"),   # 深圳
    (104.06, 30.67, 40, "hot"),   # 成都
    (106.55, 29.56, 32, "warm"),  # 重庆
    (114.30, 30.59, 34, "warm"),  # 武汉
    (108.94, 34.34, 30, "warm"),  # 西安
    (113.62, 34.75, 28, "warm"),  # 郑州
    (112.94, 28.23, 26, "warm"),  # 长沙
    (123.43, 41.80, 26, "warm"),  # 沈阳
]

# 建议补网观察区域（如西北核心干线）
GAP_ZONES = [
    (103.83, 36.06, 22),  # 兰州-西北补网观察带
]


def display_point(lng: float, lat: float) -> tuple[float, float]:
    eff_lat = (
        SOUTH_SEA_BASE_LAT + (lat - SOUTH_SEA_BASE_LAT) * SOUTH_SEA_COMPRESSION
        if lat < SOUTH_SEA_BASE_LAT
        else lat
    )
    return (lng * math.cos(math.radians(DISPLAY_CENTER_LAT)), eff_lat)


def walk_coords(obj, fn):
    if not isinstance(obj, list) or not obj:
        return
    if isinstance(obj[0], (int, float)):
        fn(obj[0], obj[1])
        return
    for item in obj:
        walk_coords(item, fn)


def rdp(pts: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    if len(pts) <= 3:
        return pts
    # Iterative Douglas-Peucker to avoid deep recursion on dense coast rings
    keep = [False] * len(pts)
    keep[0] = True
    keep[-1] = True
    stack = [(0, len(pts) - 1)]
    eps_sq = eps * eps
    while stack:
        s, e = stack.pop()
        if e - s <= 1:
            continue
        x1, y1 = pts[s]
        x2, y2 = pts[e]
        dx = x2 - x1
        dy = y2 - y1
        denom = dx * dx + dy * dy
        max_d = -1.0
        idx = -1
        for i in range(s + 1, e):
            px, py = pts[i]
            if denom == 0.0:
                d = (px - x1) ** 2 + (py - y1) ** 2
            else:
                t = ((px - x1) * dx + (py - y1) * dy) / denom
                t = max(0.0, min(1.0, t))
                proj_x = x1 + t * dx
                proj_y = y1 + t * dy
                d = (px - proj_x) ** 2 + (py - proj_y) ** 2
            if d > max_d:
                max_d = d
                idx = i
        if max_d > eps_sq and idx != -1:
            keep[idx] = True
            stack.append((s, idx))
            stack.append((idx, e))
    return [p for p, k in zip(pts, keep) if k]


def build_projection(geojson: dict):
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    for feat in geojson.get("features", []):
        geom = feat.get("geometry") or {}
        def acc(lng, lat):
            nonlocal min_x, max_x, min_y, max_y
            x, y = display_point(lng, lat)
            min_x = min(min_x, x)
            max_x = max(max_x, x)
            min_y = min(min_y, y)
            max_y = max(max_y, y)
        walk_coords(geom.get("coordinates"), acc)
    scale = min(
        (MAP_W - MAP_PAD * 2) / (max_x - min_x),
        (MAP_H - MAP_PAD * 2) / (max_y - min_y),
    )
    off_x = (MAP_W - (max_x - min_x) * scale) / 2
    off_y = (MAP_H - (max_y - min_y) * scale) / 2

    def project(lng: float, lat: float) -> tuple[float, float]:
        x, y = display_point(lng, lat)
        return (off_x + (x - min_x) * scale, off_y + (max_y - y) * scale)

    return project


def ring_to_path(ring: list, project, eps: float = 1.15) -> str:
    pts = [project(c[0], c[1]) for c in ring]
    if len(pts) < 3:
        return ""
    # Skip tiny sub-pixel islets (< 2px bounding box) unless it's a line feature
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if (max(xs) - min(xs)) < 2.2 and (max(ys) - min(ys)) < 2.2:
        return ""
    simp = rdp(pts, eps)
    if len(simp) < 3:
        return ""
    parts = [f"M{simp[0][0]:.1f},{simp[0][1]:.1f}"]
    for x, y in simp[1:]:
        parts.append(f"L{x:.1f},{y:.1f}")
    parts.append("Z")
    return "".join(parts)


def line_to_path(coords: list, project, eps: float = 1.0) -> str:
    pts = [project(c[0], c[1]) for c in coords]
    if len(pts) < 2:
        return ""
    simp = rdp(pts, eps)
    parts = [f"M{simp[0][0]:.1f},{simp[0][1]:.1f}"]
    for x, y in simp[1:]:
        parts.append(f"L{x:.1f},{y:.1f}")
    return "".join(parts)


def render_svg(theme: str, province_paths: list[str], line_paths: list[str], stores: list[dict], project) -> str:
    dark = theme == "dark"
    bg = "#0a1324" if dark else "#f4f7fc"
    grid = "rgba(148,163,184,0.08)" if dark else "rgba(15,23,42,0.05)"
    land = "#14223d" if dark else "#e4edf9"
    stroke = "#28416c" if dark else "#bfd1ea"
    sea_line = "#38568a" if dark else "#9ab4d8"
    pin1_fill = "#4f8eff" if dark else "#0052d9"
    pin1_ring = "#0a1324" if dark else "#ffffff"
    pin2_fill = "#38bdf8" if dark else "#0284c7"
    gap_stroke = "#fbbf24" if dark else "#d97706"
    gap_fill = "rgba(251,191,36,0.14)" if dark else "rgba(217,119,6,0.10)"

    grid_lines = []
    for y in range(60, int(MAP_H), 68):
        grid_lines.append(f'<line x1="0" y1="{y}" x2="{int(MAP_W)}" y2="{y}"/>')
    for x in range(80, int(MAP_W), 80):
        grid_lines.append(f'<line x1="{x}" y1="0" x2="{x}" y2="{int(MAP_H)}"/>')

    heat_circles = []
    for lng, lat, radius, kind in HEAT_HUBS:
        x, y = project(lng, lat)
        grad = "heatHot" if kind == "hot" else "heatWarm"
        heat_circles.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="url(#{grad})"/>')

    gap_markup = []
    for lng, lat, radius in GAP_ZONES:
        x, y = project(lng, lat)
        gap_markup.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="{gap_fill}" stroke="{gap_stroke}" stroke-width="1.6" stroke-dasharray="4 3"/>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="{gap_stroke}"/>'
        )

    # Render Tier-2 first, then Tier-1 on top so primary centers stand out crisply
    tier2_pins = []
    tier1_pins = []
    for s in stores:
        lng = s.get("lng")
        lat = s.get("lat")
        if lng is None or lat is None:
            continue
        x, y = project(float(lng), float(lat))
        if s.get("network") == "一网":
            tier1_pins.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.3" fill="{pin1_fill}" stroke="{pin1_ring}" stroke-width="1"/>'
            )
        else:
            tier2_pins.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.3" fill="{pin2_fill}" opacity="0.88"/>'
            )

    prov_d = " ".join(province_paths)
    line_d = " ".join(line_paths)
    hot_op = "0.62" if dark else "0.52"
    mid_op = "0.26" if dark else "0.22"

    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {int(MAP_W)} {int(MAP_H)}" width="{int(MAP_W)}" height="{int(MAP_H)}" role="img" aria-label="China Service Network and Owner Density Map">
  <defs>
    <radialGradient id="heatHot" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#f97316" stop-opacity="{hot_op}"/>
      <stop offset="52%" stop-color="#fb923c" stop-opacity="{mid_op}"/>
      <stop offset="100%" stop-color="#fb923c" stop-opacity="0"/>
    </radialGradient>
    <radialGradient id="heatWarm" cx="50%" cy="50%" r="50%">
      <stop offset="0%" stop-color="#f59e0b" stop-opacity="0.46"/>
      <stop offset="55%" stop-color="#38bdf8" stop-opacity="0.16"/>
      <stop offset="100%" stop-color="#38bdf8" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="{int(MAP_W)}" height="{int(MAP_H)}" fill="{bg}"/>
  <g stroke="{grid}" stroke-width="1">{"".join(grid_lines)}</g>
  <path d="{prov_d}" fill="{land}" stroke="{stroke}" stroke-width="0.9" stroke-linejoin="round"/>
  {f'<path d="{line_d}" fill="none" stroke="{sea_line}" stroke-width="1" stroke-dasharray="3 2.5"/>' if line_d else ''}
  <g>{"".join(heat_circles)}</g>
  <g>{"".join(gap_markup)}</g>
  <g>{"".join(tier2_pins)}</g>
  <g>{"".join(tier1_pins)}</g>
</svg>
"""


def main() -> None:
    geojson = json.loads(GEOJSON_PATH.read_text(encoding="utf-8"))
    stores_raw = json.loads(STORES_PATH.read_text(encoding="utf-8"))
    stores = stores_raw.get("stores", stores_raw)
    project = build_projection(geojson)

    province_paths: list[str] = []
    line_paths: list[str] = []
    for feat in geojson.get("features", []):
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "Polygon":
            for ring in coords:
                p = ring_to_path(ring, project)
                if p:
                    province_paths.append(p)
        elif gtype == "MultiPolygon":
            for poly in coords:
                for ring in poly:
                    p = ring_to_path(ring, project)
                    if p:
                        province_paths.append(p)
        elif gtype == "LineString":
            p = line_to_path(coords, project)
            if p:
                line_paths.append(p)
        elif gtype == "MultiLineString":
            for line in coords:
                p = line_to_path(line, project)
                if p:
                    line_paths.append(p)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for theme in ("light", "dark"):
        svg = render_svg(theme, province_paths, line_paths, stores, project)
        out = OUT_DIR / f"china-network-{theme}.svg"
        out.write_text(svg, encoding="utf-8")
        print(f"wrote {out.relative_to(ROOT)} ({len(svg):,} bytes, {len(stores)} stores)")


if __name__ == "__main__":
    main()
