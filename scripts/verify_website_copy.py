#!/usr/bin/env python3
"""兰芯智能保客 · 官网商务口径门禁。

官网（website/index.html、website/contact/wecom/index.html 与英文文案 website/i18n.js）
面向主机厂业务负责人，必须是纯商务口径：
- 不得出现技术术语（接口、协议、端口、数据库、框架、内部组件名等），技术内容一律放在 website/docs/；
- 不得出现原厂品牌、车型与人名；
- 不得出现实心倒三角。
"""
from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from verify_desensitization import FORBIDDEN_LITERALS  # noqa: E402

# ASCII 技术词按单词边界匹配（大小写不敏感）
TECH_WORDS = [
    "MCP", "OAuth", "OIDC", "RBAC", "SSO", "JSON", "JSONL", "API", "SDK", "SQLite", "SQL", "Token", "Server",
    "localhost", "127.0.0.1", "Python", "Flask", "Starlette", "Casdoor", "Playwright", "Chromium", "LanClaw",
    "DMS", "Webhook", "HTTP", "HTTPS", "RFC", "Docker", "Kubernetes", "Git", "CLI", "slug", "room_id", "chat_id",
    "open_id", "external_userid", "PII", "LLM", "RAG", "Sandbox", "Gateway", "Connector",
]
# 中文技术词按子串匹配
TECH_ZH = [
    "端口", "数据库", "接口", "协议栈", "令牌", "脱敏", "爬虫", "爬取", "网关", "中间件", "源码仓", "命令行",
    "脚本", "部署脚本", "鉴权", "同权", "行级", "沙盒", "智能体", "大模型", "白标", "配置文件", "字段",
]
# 允许出现的业务化词汇（品牌、链接文字与协议名）
ALLOW = {"GitHub", "Apache-2.0", "LAN CLOUD AI", "LAN Cloud AI"}

# 标准 SEO / 社交卡片中承载规范链接或图片地址的 URL 元标签（仅跳过协议名误报，仍检查禁词）
URL_META_KEYS = {
    ("property", "og:url"),
    ("property", "og:image"),
    ("property", "og:image:secure_url"),
    ("name", "twitter:image"),
    ("name", "twitter:url"),
    ("itemprop", "image"),
}

BUSINESS_HTML_PAGES = [
    "website/index.html",
    "website/contact/wecom/index.html",
]

RE_TRIANGLE = re.compile(r"[▼▾]")


class TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[tuple[int, str, bool]] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        is_url_meta = tag == "meta" and any(attr_map.get(mk) == mv for mk, mv in URL_META_KEYS)
        for k, v in attrs:
            if v and (k in ("alt", "title", "aria-label") or (tag == "meta" and k == "content")):
                self.parts.append((self.getpos()[0], v, is_url_meta))

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append((self.getpos()[0], data, False))


def check_text(text: str, where: str, *, is_url_meta: bool = False) -> list[str]:
    issues: list[str] = []
    if not is_url_meta:
        scrub = text
        for a in ALLOW:
            scrub = scrub.replace(a, " ")
        for w in TECH_WORDS:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", scrub, re.IGNORECASE):
                if w in ("Git", "CLI", "SQL", "API", "SDK") and not re.search(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", scrub):
                    continue  # 短词仅按原始大小写匹配，避免误伤普通英文单词
                issues.append(f"[tech] {w!r} in {where}: {text.strip()[:80]}")
        for w in TECH_ZH:
            if w in scrub:
                issues.append(f"[tech-zh] {w!r} in {where}: {text.strip()[:80]}")
    low = text.lower()
    for tag, lit in FORBIDDEN_LITERALS:
        if lit.lower() in low:
            issues.append(f"[brand:{tag}] {lit!r} in {where}")
    if RE_TRIANGLE.search(text):
        issues.append(f"[ui:triangle] in {where}")
    return issues


def main() -> int:
    issues: list[str] = []
    for rel_path in BUSINESS_HTML_PAGES:
        page = ROOT / rel_path
        if not page.is_file():
            issues.append(f"[missing] required business page not found: {rel_path}")
            continue
        parser = TextCollector()
        parser.feed(page.read_text(encoding="utf-8"))
        for line, text, is_url_meta in parser.parts:
            issues.extend(check_text(text, f"{rel_path}:{line}", is_url_meta=is_url_meta))

    i18n = (ROOT / "website" / "i18n.js").read_text(encoding="utf-8")
    for m in re.finditer(r'^\s*([A-Za-z0-9_]+):\s*"((?:[^"\\]|\\.)*)"', i18n, re.M):
        issues.extend(check_text(m.group(2), f"website/i18n.js:{m.group(1)}"))

    print(f"Website Business-Copy Gate ({len(BUSINESS_HTML_PAGES)} HTML pages + i18n.js): {len(issues)} issue(s).")
    for it in issues[:80]:
        print("  ", it)
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
