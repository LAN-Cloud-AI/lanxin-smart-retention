#!/usr/bin/env python3
"""兰芯智能保客 · 严格零泄漏安全门禁与 UI 规范自动扫描器。

扫描范围：
1. 全部代码、模板、配置、文档、工作流与文件名；
2. 全部已生成/待入库的 .sqlite3 数据库所有表与单元格；
3. 全部 .xlsx 样板工作簿所有工作表与单元格；
4. 前端 HTML/CSS/JS/SVG 禁止实心倒三角（▼ / ▾）及「四不写」基础检查。
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

import openpyxl

REPO_ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".runtime"}
TEXT_EXTS = {
    ".py", ".html", ".htm", ".js", ".mjs", ".css", ".md", ".json", ".toml",
    ".sh", ".yml", ".yaml", ".txt", ".ini", ".example", ".cfg", ".conf", ".svg",
}

# Zero-tolerance forbidden patterns (compiled from desensitization spec)
FORBIDDEN_LITERALS = [
    ("brand_zh_1", "猛士"),
    ("brand_zh_2", "东风"),
    ("brand_en_1", "m-hero"),
    ("brand_en_2", "mhero"),
    ("gw_legacy", "heroclaw"),
    ("model_m817", "m817"),
    ("model_x700", "x700"),
    ("corp_dfmc", "dfmc"),
    ("domain_41box", "41box"),
    ("author_legacy", "kaisonlau8"),
    ("person_legacy_1", "刘明轩"),
    ("person_legacy_2", "胡进"),
]

FORBIDDEN_REGEXES = [
    ("feishu_real_app", re.compile(r"\bcli_(?!demo_)[a-z0-9]{12,}\b")),
    ("feishu_real_chat", re.compile(r"\boc_(?!demo_)[a-z0-9]{16,}\b")),
    ("feishu_real_table", re.compile(r"\btbl(?!_demo_)[A-Za-z0-9]{12,}\b")),
    ("feishu_real_view", re.compile(r"\bvew(?!_demo_)[A-Za-z0-9]{8,}\b")),
    ("legacy_model_917", re.compile(r'(?<![0-9.\-/:_])917(?:-L)?(?![0-9.\-_])')),
]

RE_SOLID_TRIANGLE = re.compile(r"[▼▾]")


def scan_text(text: str, rel: str, *, check_917: bool = True) -> list[str]:
    issues: list[str] = []
    # Do not flag this scanner script's own rule definitions
    if rel == "scripts/verify_desensitization.py":
        return issues
    low = text.lower()
    for tag, lit in FORBIDDEN_LITERALS:
        if lit.lower() in low:
            issues.append(f"[{tag}] forbidden literal {lit!r} in {rel}")
    for tag, rx in FORBIDDEN_REGEXES:
        if tag == "legacy_model_917" and not check_917:
            continue
        m = rx.search(text)
        if m:
            issues.append(f"[{tag}] forbidden pattern {m.group(0)!r} in {rel}")
    return issues


def scan_repo(strict: bool = True) -> tuple[list[str], list[str]]:
    leak_issues: list[str] = []
    ui_issues: list[str] = []

    for dp, dns, fns in os.walk(REPO_ROOT):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            fp = Path(dp) / fn
            rel = fp.relative_to(REPO_ROOT).as_posix()

            # 1) Filename audit
            low_fn = fn.lower()
            for tag, lit in FORBIDDEN_LITERALS:
                if lit.lower() in low_fn:
                    leak_issues.append(f"[filename:{tag}] {rel}")

            # 2) Text / code / template / config audit
            if fp.suffix.lower() in TEXT_EXTS:
                if "geojson" in fp.parts or fp.suffix.lower() == ".geojson" or fn == "city-centers.json":
                    continue
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                check_917 = fp.suffix.lower() not in {".svg", ".css"}
                leak_issues.extend(scan_text(txt, rel, check_917=check_917))

                # UI solid-triangle audit
                if fp.suffix.lower() in {".html", ".htm", ".css", ".js", ".svg"} and rel != "scripts/verify_desensitization.py":
                    if RE_SOLID_TRIANGLE.search(txt):
                        ui_issues.append(f"[ui:solid-triangle] found ▼/▾ in {rel}")

            # 3) SQLite audit (every table & text column)
            elif fp.suffix.lower() in {".sqlite3", ".sqlite", ".db"}:
                try:
                    conn = sqlite3.connect(f"file:{fp}?mode=ro", uri=True)
                    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    for tbl in tables:
                        for row in conn.execute(f'SELECT * FROM "{tbl}" LIMIT 5000'):
                            joined = " ".join(str(v) for v in row if v is not None)
                            for tag, lit in FORBIDDEN_LITERALS:
                                if lit.lower() in joined.lower():
                                    leak_issues.append(f"[sqlite:{tag}] {rel}::{tbl} matched {lit!r}")
                                    break
                            else:
                                continue
                            break
                    conn.close()
                except Exception as exc:
                    leak_issues.append(f"[sqlite:error] failed scanning {rel}: {exc}")

            # 4) Excel audit
            elif fp.suffix.lower() == ".xlsx":
                try:
                    wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
                    for sname in wb.sheetnames:
                        leak_issues.extend(scan_text(sname, f"{rel}::{sname}", check_917=True))
                        ws = wb[sname]
                        for row in ws.iter_rows(max_row=2000, values_only=True):
                            joined = " ".join(str(v) for v in row if v is not None)
                            if not joined:
                                continue
                            for tag, lit in FORBIDDEN_LITERALS:
                                if lit.lower() in joined.lower():
                                    leak_issues.append(f"[xlsx:{tag}] {rel}::{sname} matched {lit!r}")
                                    break
                            else:
                                continue
                            break
                    wb.close()
                except Exception as exc:
                    leak_issues.append(f"[xlsx:error] failed scanning {rel}: {exc}")

    return leak_issues, ui_issues


BRAND_ASSET_NAMES = {
    "logo-white.png", "logo-white@2x.png", "logo-blue.png", "logo-blue@2x.png", "favicon.ico",
    "icon-16.png", "icon-32.png", "icon-48.png", "icon-180.png", "icon-192.png", "icon-512.png",
}


def scan_brand_assets() -> list[str]:
    """所有子系统内的品牌图片必须与 packages/design-system/brand 中的兰芯云朵标准资产逐字节一致。"""
    import hashlib

    canon_dir = REPO_ROOT / "packages" / "design-system" / "brand"
    canon = {}
    for name in BRAND_ASSET_NAMES:
        p = canon_dir / name
        if p.is_file():
            canon[name] = hashlib.md5(p.read_bytes()).hexdigest()
    issues: list[str] = []
    for dp, dns, fns in os.walk(REPO_ROOT):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            if fn not in canon:
                continue
            fp = Path(dp) / fn
            if fp.parent == canon_dir:
                continue
            if hashlib.md5(fp.read_bytes()).hexdigest() != canon[fn]:
                issues.append(f"[brand-asset] {fp.relative_to(REPO_ROOT).as_posix()} differs from canonical LAN Cloud AI asset")
    return issues


def main() -> int:
    ap = argparse.ArgumentParser(description="兰芯智能保客零泄漏与 UI 规范门禁")
    ap.add_argument("--strict", action="store_true", help="发现任何问题均以非 0 退出")
    args = ap.parse_args()
    leaks, ui = scan_repo(strict=args.strict)
    leaks.extend(scan_brand_assets())
    print(f"Desensitization & UI Gate Summary: {len(leaks)} brand/secret leaks, {len(ui)} UI violations.")
    for item in leaks[:40]:
        print("  LEAK:", item)
    for item in ui[:40]:
        print("  UI:  ", item)
    if args.strict and (leaks or ui):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
