#!/usr/bin/env python3
"""兰芯智能保客 · 官网与文档中心全站 SEO 与结构化数据自动化门禁。

检查范围（website/**）：
1. 爬虫与索引发现文件：robots.txt、llms.txt、sitemap.xml、32 位十六进制 IndexNow 验证文件；
2. 404.html 必须包含 noindex；其余全部公开 HTML 页面必须包含 index,follow；
3. 全站所有页面 <title> 与 <meta name="description"> 非空且全局唯一；
4. 所有可索引页面具备自引用规范链接（canonical = https://retention.lancloudtech.com/...）；
5. 完整 Open Graph、微信 itemprop、微信 JS-SDK 脚本与 Twitter Card 元数据，且分享图指向本地真实存在的 600x600 兰芯 Logo JPEG（≤ 64 KB）；
6. 所有可索引页面包含合法的 Schema.org JSON-LD（@graph 结构与必备实体类型校验）；
7. 所有可索引 HTML 页面规范 URL 与 website/sitemap.xml 达到 100% 一一对应。
"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
WEBSITE = ROOT / "website"
ORIGIN = "https://retention.lancloudtech.com"

REQUIRED_OG = {
    "og:type",
    "og:site_name",
    "og:locale",
    "og:title",
    "og:description",
    "og:url",
    "og:image",
    "og:image:secure_url",
    "og:image:type",
    "og:image:width",
    "og:image:height",
    "og:image:alt",
}
REQUIRED_TWITTER = {
    "twitter:card",
    "twitter:title",
    "twitter:description",
    "twitter:image",
}
REQUIRED_ITEMPROP = {
    "name",
    "description",
    "image",
}
RE_HEX32 = re.compile(r"^[0-9a-f]{32}$")


class HeadSEOParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._in_ld_json = False
        self._ld_buf: list[str] = []
        self.title_parts: list[str] = []
        self.canonical: list[str] = []
        self.meta_name: dict[str, str] = {}
        self.meta_prop: dict[str, str] = {}
        self.meta_itemprop: dict[str, str] = {}
        self.json_ld_blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "link":
            rels = {r.strip().lower() for r in amap.get("rel", "").split() if r.strip()}
            if "canonical" in rels and amap.get("href"):
                self.canonical.append(amap["href"].strip())
        elif tag == "meta":
            content = amap.get("content", "").strip()
            if amap.get("name"):
                self.meta_name[amap["name"].lower()] = content
            if amap.get("property"):
                self.meta_prop[amap["property"].lower()] = content
            if amap.get("itemprop"):
                self.meta_itemprop[amap["itemprop"].lower()] = content
        elif tag == "script" and amap.get("type", "").lower() == "application/ld+json":
            self._in_ld_json = True
            self._ld_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_ld_json:
            self._in_ld_json = False
            self.json_ld_blocks.append("".join(self._ld_buf).strip())

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        elif self._in_ld_json:
            self._ld_buf.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def expected_canonical_for(html_file: Path) -> str:
    rel = html_file.relative_to(WEBSITE).as_posix()
    if rel == "index.html":
        return f"{ORIGIN}/"
    if rel.endswith("/index.html"):
        prefix = rel[: -len("index.html")]
        return f"{ORIGIN}/{prefix}"
    return f"{ORIGIN}/{rel}"


def check_static_discovery_files() -> tuple[list[str], set[str], list[str]]:
    issues: list[str] = []
    sitemap_urls: set[str] = set()
    indexnow_keys: list[str] = []

    # 1) robots.txt
    robots_file = WEBSITE / "robots.txt"
    if not robots_file.is_file():
        issues.append("[robots] missing website/robots.txt")
    else:
        rtxt = robots_file.read_text(encoding="utf-8")
        if f"Sitemap: {ORIGIN}/sitemap.xml" not in rtxt:
            issues.append("[robots] missing exact Sitemap directive")
        if "Content-Signal:" not in rtxt:
            issues.append("[robots] missing Content-Signal directive")
        for bot in ("Googlebot", "Bingbot", "Baiduspider", "GPTBot", "OAI-SearchBot", "ClaudeBot", "PerplexityBot"):
            if f"User-agent: {bot}" not in rtxt:
                issues.append(f"[robots] missing explicit User-agent: {bot}")

    # 2) llms.txt
    llms_file = WEBSITE / "llms.txt"
    if not llms_file.is_file() or len(llms_file.read_text(encoding="utf-8").strip()) < 200:
        issues.append("[llms] missing or empty website/llms.txt")
    else:
        ltxt = llms_file.read_text(encoding="utf-8")
        for must in (
            "兰芯智能保客",
            "https://lancloudtech.com/",
            f"{ORIGIN}/contact/wecom/",
            "lance@lancloudtech.com",
            "https://demo-retention.lancloudtech.com/",
        ):
            if must not in ltxt:
                issues.append(f"[llms] missing required reference {must!r} in website/llms.txt")

    # 3) IndexNow key file (<32hex>.txt)
    for txt_fp in sorted(WEBSITE.glob("*.txt")):
        stem = txt_fp.stem
        if RE_HEX32.match(stem):
            body = txt_fp.read_text(encoding="utf-8").strip()
            if body == stem:
                indexnow_keys.append(stem)
            else:
                issues.append(f"[indexnow] {txt_fp.name} content does not match filename stem")
    if not indexnow_keys:
        issues.append("[indexnow] missing 32-char lowercase hex IndexNow key file in website/<key>.txt")

    # 4) sitemap.xml
    sitemap_file = WEBSITE / "sitemap.xml"
    if not sitemap_file.is_file():
        issues.append("[sitemap] missing website/sitemap.xml")
    else:
        try:
            tree = ET.parse(sitemap_file)
            root = tree.getroot()
            ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            locs = [el.text.strip() for el in root.findall("sm:url/sm:loc", ns) if el.text and el.text.strip()]
            if len(locs) != len(set(locs)):
                issues.append("[sitemap] duplicate <loc> entries in website/sitemap.xml")
            sitemap_urls = set(locs)
        except Exception as exc:
            issues.append(f"[sitemap] invalid XML in website/sitemap.xml: {exc}")

    return issues, sitemap_urls, indexnow_keys


def verify_og_asset(og_image_url: str, rel: str) -> list[str]:
    issues: list[str] = []
    prefix = f"{ORIGIN}/"
    if not og_image_url.startswith(prefix):
        issues.append(f"[og:image] {rel} og:image must start with {prefix!r}, got {og_image_url!r}")
        return issues
    local_rel = og_image_url[len(prefix) :]
    local_fp = WEBSITE / local_rel
    if not local_fp.is_file():
        issues.append(f"[og:image] {rel} points to missing local file website/{local_rel}")
        return issues
    try:
        size_bytes = local_fp.stat().st_size
        if size_bytes > 65536:
            issues.append(f"[og:image] website/{local_rel} exceeds 64 KB WeChat budget ({size_bytes} bytes)")
        with Image.open(local_fp) as im:
            if im.size != (600, 600):
                issues.append(f"[og:image] website/{local_rel} expected (600, 600) square WeChat logo, got {im.size}")
    except Exception as exc:
        issues.append(f"[og:image] failed reading website/{local_rel}: {exc}")
    return issues


def main() -> int:
    issues, sitemap_urls, indexnow_keys = check_static_discovery_files()
    html_files = sorted(WEBSITE.rglob("*.html"))
    if not html_files:
        print("SEO Gate: no HTML files found under website/.")
        return 1

    seen_titles: dict[str, str] = {}
    seen_descriptions: dict[str, str] = {}
    indexable_urls: set[str] = set()
    saw_404 = False

    for fp in html_files:
        rel = fp.relative_to(WEBSITE).as_posix()
        p = HeadSEOParser()
        p.feed(fp.read_text(encoding="utf-8"))

        # Unique non-empty title & description on EVERY HTML page (including 404.html)
        if not p.title:
            issues.append(f"[title] missing or empty <title> in website/{rel}")
        elif p.title in seen_titles:
            issues.append(f"[title] duplicate <title> {p.title!r} in website/{rel} and website/{seen_titles[p.title]}")
        else:
            seen_titles[p.title] = rel

        desc = p.meta_name.get("description", "")
        if not desc:
            issues.append(f"[description] missing or empty <meta name='description'> in website/{rel}")
        elif desc in seen_descriptions:
            issues.append(
                f"[description] duplicate description in website/{rel} and website/{seen_descriptions[desc]}"
            )
        else:
            seen_descriptions[desc] = rel

        robots = p.meta_name.get("robots", "").replace(" ", "").lower()
        if rel == "404.html":
            saw_404 = True
            if "noindex" not in robots:
                issues.append(f"[robots-meta] website/404.html must include 'noindex', got {robots!r}")
            continue

        # Indexable page checks
        if "index,follow" not in robots or "noindex" in robots:
            issues.append(f"[robots-meta] website/{rel} must include 'index,follow', got {robots!r}")

        if not p.meta_name.get("keywords"):
            issues.append(f"[keywords] missing or empty <meta name='keywords'> in website/{rel}")

        exp_canon = expected_canonical_for(fp)
        indexable_urls.add(exp_canon)
        if len(p.canonical) != 1 or p.canonical[0] != exp_canon:
            issues.append(f"[canonical] website/{rel} expected canonical {exp_canon!r}, got {p.canonical!r}")

        # Open Graph, WeChat itemprop & Twitter Card
        for k in sorted(REQUIRED_OG):
            if not p.meta_prop.get(k):
                issues.append(f"[og] website/{rel} missing <meta property='{k}'>")
        if p.meta_prop.get("og:url") and p.meta_prop["og:url"] != exp_canon:
            issues.append(f"[og:url] website/{rel} og:url {p.meta_prop['og:url']!r} != canonical {exp_canon!r}")
        if p.meta_prop.get("og:image:width") != "600" or p.meta_prop.get("og:image:height") != "600":
            issues.append(f"[og:image] website/{rel} must declare og:image:width=600 and og:image:height=600")
        if p.meta_prop.get("og:image:type") != "image/jpeg":
            issues.append(f"[og:image] website/{rel} must declare og:image:type='image/jpeg'")
        if p.meta_prop.get("og:image:secure_url") != p.meta_prop.get("og:image"):
            issues.append(f"[og:image] website/{rel} og:image:secure_url must match og:image")
        if p.meta_prop.get("og:image"):
            issues.extend(verify_og_asset(p.meta_prop["og:image"], f"website/{rel}"))

        for k in sorted(REQUIRED_ITEMPROP):
            if not p.meta_itemprop.get(k):
                issues.append(f"[wechat-itemprop] website/{rel} missing <meta itemprop='{k}'>")
        if p.meta_itemprop.get("image") and p.meta_itemprop.get("image") != p.meta_prop.get("og:image"):
            issues.append(f"[wechat-itemprop] website/{rel} itemprop='image' must match og:image")
        raw_html = fp.read_text(encoding="utf-8")
        if "wechat-share.js" not in raw_html or "data-share-route=" not in raw_html:
            issues.append(f"[wechat] website/{rel} missing wechat-share.js or data-share-route")
        if "wx-share-img" not in raw_html:
            issues.append(f"[wechat] website/{rel} missing fallback wx-share-img")

        for k in sorted(REQUIRED_TWITTER):
            if not p.meta_name.get(k):
                issues.append(f"[twitter] website/{rel} missing <meta name='{k}'>")
        if p.meta_name.get("twitter:card") and p.meta_name["twitter:card"] != "summary":
            issues.append(f"[twitter] website/{rel} twitter:card should be 'summary' for 600x600 square logo")

        # JSON-LD validation
        if not p.json_ld_blocks:
            issues.append(f"[json-ld] website/{rel} missing <script type='application/ld+json'>")
        else:
            types_found: set[str] = set()
            for idx, raw in enumerate(p.json_ld_blocks):
                try:
                    data = json.loads(raw)
                except Exception as exc:
                    issues.append(f"[json-ld] invalid JSON in website/{rel} block #{idx + 1}: {exc}")
                    continue
                graph = data.get("@graph") if isinstance(data, dict) else None
                if not isinstance(graph, list) or not graph:
                    issues.append(f"[json-ld] website/{rel} JSON-LD must contain a non-empty '@graph' list")
                    continue
                for node in graph:
                    if isinstance(node, dict) and isinstance(node.get("@type"), str):
                        types_found.add(node["@type"])
            for base_req in ("Organization", "BreadcrumbList"):
                if base_req not in types_found:
                    issues.append(f"[json-ld] website/{rel} missing Schema.org @type {base_req!r}")
            if rel == "index.html":
                for req_t in ("WebSite", "SoftwareApplication", "WebPage"):
                    if req_t not in types_found:
                        issues.append(f"[json-ld] website/index.html missing Schema.org @type {req_t!r}")
            elif rel == "contact/wecom/index.html":
                if "ContactPage" not in types_found:
                    issues.append("[json-ld] website/contact/wecom/index.html missing Schema.org @type 'ContactPage'")
            elif rel.startswith("docs/"):
                for req_t in ("WebSite", "TechArticle"):
                    if req_t not in types_found:
                        issues.append(f"[json-ld] website/{rel} missing Schema.org @type {req_t!r}")

    if not saw_404:
        issues.append("[404] missing website/404.html")

    # 100% 1-to-1 match between indexable HTML pages and sitemap.xml
    missing_in_sitemap = sorted(indexable_urls - sitemap_urls)
    extra_in_sitemap = sorted(sitemap_urls - indexable_urls)
    for u in missing_in_sitemap:
        issues.append(f"[sitemap] indexable page missing from website/sitemap.xml: {u}")
    for u in extra_in_sitemap:
        issues.append(f"[sitemap] website/sitemap.xml contains non-existent or non-indexable URL: {u}")

    print(
        f"Website SEO & Structured-Data Gate: {len(indexable_urls)} indexable pages, "
        f"1 noindex 404 page, {len(sitemap_urls)} sitemap URLs, "
        f"IndexNow key={indexnow_keys[0] if indexnow_keys else 'MISSING'}, {len(issues)} issue(s)."
    )
    for it in issues[:80]:
        print("  ", it)
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
