#!/usr/bin/env python3
"""生成兰芯智能保客文档中心（website/docs/*.html）。

用法：.venv/bin/python scripts/build_docs_site.py
文档统一使用官网品牌外观（../styles.css + docs.css），交互逻辑位于 website/docs/docs.js。
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "website" / "docs"
sys.path.insert(0, str(ROOT / "services" / "mcp"))

from lanxin_mcp.policy import TOOL_POLICIES  # noqa: E402

BRAND = json.loads((ROOT / "config" / "oem_brand.json").read_text(encoding="utf-8"))
PORTS = BRAND["ports"]

PAGES = [
    ("index", "快速开始", "本地演示环境部署、服务访问入口与五级角色核验指南"),
    ("architecture", "产品架构", "兰芯智能保客 · 集团售后保客的 AI 运营中台：四层技术架构与跨模块数据流"),
    ("services", "子系统与端口", "12 个中台与业务子系统、2 项空间可视化服务及核心共享包规范"),
    ("roles", "角色与权限", "五级角色权限隔离模型与 39 项 MCP 工具授权矩阵"),
    ("ai-assistant", "AI 助理接入与沙盒", "Model Context Protocol 服务端接入配置与五级角色权限沙盒"),
    ("white-label", "品牌白标", "主机厂品牌元数据解耦架构与多品牌配置切换规范"),
    ("sample-data", "样板数据", "云驰汽车确定性合成数据集规格、存储分布与全量重建规范"),
    ("deployment", "生产部署与安全", "企业统一身份认证、飞书应用、DMS 数据源对接与生产上线安全基线"),
]

PAGE_KEYWORDS = {
    "index": "兰芯智能保客文档中心,快速开始,售后保客演示环境,汽车售后AI运营中台,兰芯云朵",
    "architecture": "兰芯智能保客架构,售后保客四层架构,汽车售后运营中台架构,MCP架构,兰芯云朵",
    "services": "兰芯智能保客子系统,售后保客服务清册,BoardUI设计系统,lanxin-auth,兰芯云朵",
    "roles": "五级角色权限,RBAC行级隔离,售后保客数据脱敏,MCP工具授权矩阵,兰芯智能保客",
    "ai-assistant": "Model Context Protocol,兰芯保客MCP,汽车售后AI助理,RFC 9728,OAuth 2.0受保护资源",
    "white-label": "主机厂品牌白标,多品牌配置切换,oem_brand.json,经销商集团保客定制,兰芯智能保客",
    "sample-data": "汽车售后合成数据集,确定性样板数据,云驰汽车样板数据,售后保客数据模型,兰芯智能保客",
    "deployment": "私有化生产部署,Casdoor统一身份认证,飞书交互卡片对接,DMS数据源对接,Cloudflare Containers",
}

PAGE_SHARE = {
    "index": ("docs-home", "兰芯智能保客文档中心", "快速开始、演示部署与角色核验指南"),
    "architecture": ("docs-architecture", "产品架构 · 兰芯智能保客", "四层技术架构与跨模块数据流"),
    "services": ("docs-services", "子系统与端口 · 兰芯智能保客", "12 个核心子系统与空间地图规范"),
    "roles": ("docs-roles", "角色与权限 · 兰芯智能保客", "五级权限隔离与 AI 工具授权矩阵"),
    "ai-assistant": ("docs-ai-assistant", "AI 助理接入 · 兰芯智能保客", "MCP 服务端配置与角色权限沙盒"),
    "white-label": ("docs-white-label", "品牌白标 · 兰芯智能保客", "多品牌解耦架构与快速适配配置"),
    "sample-data": ("docs-sample-data", "样板数据 · 兰芯智能保客", "合成数据集规格与全量重建规范"),
    "deployment": ("docs-deployment", "生产部署与安全 · 兰芯智能保客", "单点登录、办公集成与上线安全基线"),
}

ROLE_LABEL = {
    "user": "普通用户",
    "store": "门店",
    "supervisor": "区域督导",
    "readonly_admin": "只读管理员",
    "admin": "超级管理员",
}

TOOL_DESC = {
    "whoami": "查询当前调用者身份信息、角色等级与已授权业务系统",
    "list_stores": "查询特约门店名录（门店角色仅返回绑定门店）",
    "get_store": "查询指定门店主数据详情与业务联系人",
    "list_supervisors": "查询区域督导名录及管辖大区",
    "hub_list_announcements": "查询运营门户公告列表",
    "hub_get_announcement": "查询指定门户公告正文详情",
    "hub_list_access_requests": "查询账号权限申请记录（按调用者角色范围过滤）",
    "report_snapshots": "查询区域售后报表历史快照列表",
    "report_summary": "查询全国、大区及门店核心保客指标汇总",
    "report_exemptions": "查询考核豁免申请及审批记录",
    "report_detail": "查询保客指标单车与单客明细数据",
    "nss_status": "查询交付满意度问卷前置提醒运行状态与命中统计",
    "nss_sent_log": "查询交付满意度问卷提醒触达日志",
    "nss_weekly_reports": "查询交付满意度周期周报归档列表",
    "vip_customers": "查询 VIP 客户档案与保养跟进任务明细",
    "vip_status": "查询 VIP 保养提醒运行状态与闭环汇总",
    "vip_recipients": "查询 VIP 保养提醒接收人路由配置",
    "get_store_profile": "查询门店综合画像（保有车辆、车主规模与企微群覆盖）",
    "get_vehicle_profile": "查询单车全生命周期保客档案",
    "get_owner_profile": "查询车主档案及关联车辆信息",
    "list_user_cohorts": "查询自定义门店与用户分群列表",
    "list_store_mappings": "查询门店编码与标准简称映射关系",
    "accident_summary": "查询事故车超期分级预警汇总与按期完工率指标",
    "accident_orders": "查询事故维修在修工单明细",
    "cleaner_summary": "查询企业微信客户服务群覆盖率与响应超时汇总",
    "cleaner_groups": "查询企业微信客户服务群明细",
    "lanclaw_overview": "查询通知中心每日触达与待办闭环统计",
    "lanclaw_logs": "查询交互卡片通知与待办下发审计日志",
    "dms_sync_status": "查询 DMS 数据同步流水线运行状态与数据集目录",
    "admin_publish_announcement": "发布运营门户全员公告",
    "admin_recall_announcement": "撤回已发布的运营门户公告",
    "admin_review_access_request": "审批账号权限申请单",
    "admin_update_account_permissions": "变更指定账号的系统角色与绑定门店范围",
    "admin_review_report_exemption": "审批区域报表考核豁免申请",
    "admin_update_store_contact": "更新门店主数据及业务联系人配置",
    "admin_set_store_mapping": "配置门店编码与标准名称映射关系",
    "admin_create_cohort": "创建自定义业务分群",
    "admin_assign_wecom_group": "指派企业微信客户服务群归属门店",
    "admin_send_lanclaw_message": "经由通知中心主动下发业务消息或交互卡片",
}

SYSTEM_LABEL = {
    None: "通用",
    "any": "通用",
    "hub": "运营门户",
    "report": "区域报表",
    "nss": "NSS 问卷提醒",
    "vip": "VIP 保养提醒",
    "groups": "门店与用户分群",
    "accident": "事故车提醒",
    "cleaner": "企业微信管理",
    "lanclaw": "LanClaw 通知中心",
    "district": "DMS 数据同步",
    "contacts": "兰芯联络人",
}

THEME_SWITCH = """<div class="theme-switch" role="group" aria-label="外观模式">
          <button type="button" data-theme-option="system" aria-pressed="true" title="跟随系统" aria-label="跟随系统"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="8" rx="1"/><path d="M6 14h4M8 11v3"/></svg></button>
          <button type="button" data-theme-option="light" aria-pressed="false" title="浅色模式" aria-label="浅色模式"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1v1M8 14v1M1 8h1M14 8h1M3 3l.75.75M12.25 12.25 13 13M13 3l-.75.75M3.75 12.25 3 13"/></svg></button>
          <button type="button" data-theme-option="dark" aria-pressed="false" title="深色模式" aria-label="深色模式"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 9.5A5.75 5.75 0 0 1 6.5 2.5a5.75 5.75 0 1 0 7 7Z"/></svg></button>
        </div>
        <button type="button" class="theme-cycle-btn" data-theme-cycle aria-label="切换深浅色模式" title="切换深浅色模式"><svg class="ico-sun" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.2M8 13.3v1.2M1.5 8h1.2M13.3 8h1.2M3.4 3.4l.85.85M11.75 11.75l.85.85M12.6 3.4l-.85.85M4.25 11.75l-.85.85"/></svg><svg class="ico-moon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 9.5A5.75 5.75 0 0 1 6.5 2.5a5.75 5.75 0 1 0 7 7Z"/></svg></button>"""


def code(text: str, lang: str = "Shell") -> str:
    label = html.escape(lang) if lang else "Code"
    return (
        f'<div class="code-block">'
        f'<div class="code-head"><span class="code-lang">{label}</span></div>'
        f'<pre><code>{html.escape(text.strip())}</code></pre>'
        f"</div>"
    )


def table(headers: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{h}</th>" for h in headers)
    trs = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="table-wrap"><table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table></div>'


def layout(slug: str, title: str, lead: str, body: str) -> str:
    idx = [p[0] for p in PAGES].index(slug)
    side = []
    for i, (s, t, _) in enumerate(PAGES, 1):
        href = "./" if s == "index" else f"./{s}.html"
        cur = ' aria-current="page"' if s == slug else ""
        side.append(f'<a href="{href}"{cur}><span class="n">{i:02d}</span>{t}</a>')
    prev_html = next_html = ""
    if idx > 0:
        s, t, _ = PAGES[idx - 1]
        href = "./" if s == "index" else f"./{s}.html"
        prev_html = f'<a class="prev" href="{href}"><small>上一篇</small><span>{t}</span></a>'
    if idx < len(PAGES) - 1:
        s, t, _ = PAGES[idx + 1]
        next_html = f'<a class="next" href="./{s}.html"><small>下一篇</small><span>{t}</span></a>'
    page_title = (
        f"{title} · 兰芯智能保客文档中心"
        if slug != "index"
        else "兰芯智能保客文档中心 · 集团售后保客的 AI 运营中台"
    )
    full_title = f"{page_title} | 兰芯云朵"
    desc_text = f"兰芯智能保客（集团售后保客的 AI 运营中台）技术文档：{lead}"
    keywords_text = PAGE_KEYWORDS.get(slug, "兰芯智能保客,技术文档,售后保客,兰芯云朵")
    canonical_url = (
        "https://retention.lancloudtech.com/docs/"
        if slug == "index"
        else f"https://retention.lancloudtech.com/docs/{slug}.html"
    )
    og_image_url = "https://retention.lancloudtech.com/assets/share/lanxin-logo-share.jpg"
    share_route, share_title, share_desc = PAGE_SHARE.get(
        slug, (f"docs-{slug}", page_title, lead)
    )
    og_type = "website" if slug == "index" else "article"
    breadcrumb_items = [
        {"@type": "ListItem", "position": 1, "name": "兰芯智能保客", "item": "https://retention.lancloudtech.com/"},
        {"@type": "ListItem", "position": 2, "name": "文档中心", "item": "https://retention.lancloudtech.com/docs/"},
    ]
    if slug != "index":
        breadcrumb_items.append(
            {"@type": "ListItem", "position": 3, "name": title, "item": canonical_url}
        )
    json_ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "Organization",
                    "@id": "https://lancloudtech.com/#organization",
                    "name": "四川兰芯云朵智能科技有限公司",
                    "alternateName": ["兰芯云朵", "LAN Cloud AI"],
                    "url": "https://lancloudtech.com/",
                    "logo": {
                        "@type": "ImageObject",
                        "url": "https://retention.lancloudtech.com/assets/logo/icon-180.png",
                        "width": 180,
                        "height": 180,
                    },
                    "email": "lance@lancloudtech.com",
                    "telephone": "+86-17380566771",
                    "contactPoint": [
                        {
                            "@type": "ContactPoint",
                            "contactType": "sales",
                            "url": "https://retention.lancloudtech.com/contact/wecom/",
                            "email": "lance@lancloudtech.com",
                            "telephone": "+86-17380566771",
                            "availableLanguage": ["zh-CN", "en"],
                        }
                    ],
                    "sameAs": [
                        "https://lancloudtech.com/",
                        "https://github.com/LAN-Cloud-AI",
                        "https://github.com/LAN-Cloud-AI/lanxin-smart-retention",
                    ],
                },
                {
                    "@type": "WebSite",
                    "@id": "https://retention.lancloudtech.com/#website",
                    "url": "https://retention.lancloudtech.com/",
                    "name": "兰芯智能保客",
                    "alternateName": "Lanxin Smart Retention",
                    "publisher": {"@id": "https://lancloudtech.com/#organization"},
                    "inLanguage": ["zh-CN", "en"],
                },
                {
                    "@type": "TechArticle",
                    "@id": f"{canonical_url}#article",
                    "url": canonical_url,
                    "headline": page_title,
                    "name": full_title,
                    "description": desc_text,
                    "image": og_image_url,
                    "author": {"@id": "https://lancloudtech.com/#organization"},
                    "publisher": {"@id": "https://lancloudtech.com/#organization"},
                    "isPartOf": {"@id": "https://retention.lancloudtech.com/#website"},
                    "about": {
                        "@type": "SoftwareApplication",
                        "name": "兰芯智能保客",
                        "url": "https://retention.lancloudtech.com/",
                    },
                    "datePublished": "2026-12-31",
                    "dateModified": "2026-12-31",
                    "inLanguage": "zh-CN",
                },
                {
                    "@type": "BreadcrumbList",
                    "@id": f"{canonical_url}#breadcrumb",
                    "itemListElement": breadcrumb_items,
                },
            ],
        },
        ensure_ascii=False,
        indent=2,
    )
    esc_title = html.escape(full_title)
    esc_share_title = html.escape(share_title)
    esc_share_desc = html.escape(share_desc)
    esc_desc = html.escape(desc_text)
    esc_kw = html.escape(keywords_text)
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="format-detection" content="telephone=no, email=no">
  <title>{esc_title}</title>
  <meta name="description" content="{esc_desc}">
  <meta name="keywords" content="{esc_kw}">
  <meta name="robots" content="index,follow,max-image-preview:large,max-snippet:-1,max-video-preview:-1">
  <link rel="canonical" href="{canonical_url}">
  <meta property="og:type" content="{og_type}">
  <meta property="og:site_name" content="兰芯智能保客 · 兰芯云朵">
  <meta property="og:locale" content="zh_CN">
  <meta property="og:title" content="{esc_share_title}">
  <meta property="og:description" content="{esc_share_desc}">
  <meta property="og:url" content="{canonical_url}">
  <meta property="og:image" content="{og_image_url}">
  <meta property="og:image:secure_url" content="{og_image_url}">
  <meta property="og:image:type" content="image/jpeg">
  <meta property="og:image:width" content="600">
  <meta property="og:image:height" content="600">
  <meta property="og:image:alt" content="兰芯云朵 Logo">
  <meta itemprop="name" content="{esc_share_title}">
  <meta itemprop="description" content="{esc_share_desc}">
  <meta itemprop="image" content="{og_image_url}">
  <meta name="twitter:card" content="summary">
  <meta name="twitter:title" content="{esc_share_title}">
  <meta name="twitter:description" content="{esc_share_desc}">
  <meta name="twitter:image" content="{og_image_url}">
  <meta name="twitter:image:alt" content="兰芯云朵 Logo">
  <link rel="icon" href="../assets/logo/lan-mark-bright.svg" type="image/svg+xml">
  <link rel="apple-touch-icon" href="../assets/logo/icon-180.png">
  <script type="application/ld+json">
{json_ld}
  </script>
  <script src="../geo-host.js"></script>
  <script src="../theme.js"></script>
  <link rel="stylesheet" href="../styles.css">
  <link rel="stylesheet" href="./docs.css">
</head>
<body data-share-route="{share_route}">
  <img class="wx-share-img" src="../assets/share/lanxin-logo-share.jpg" width="300" height="300" alt="" aria-hidden="true">
  <a class="skip-link" href="#doc">跳转至正文</a>
  <header class="site-header">
    <div class="container header-inner" style="max-width:1280px">
      <a class="brand" href="../" aria-label="兰芯智能保客 · 集团售后保客的 AI 运营中台">
        <span class="brand-mark">
          <img class="mark-light" src="../assets/logo/lan-mark-bright.svg" width="230" height="88" alt="">
          <img class="mark-dark" src="../assets/logo/lan-mark-black.svg" width="230" height="88" alt="">
        </span>
        <span class="brand-copy"><span class="brand-name">兰芯云朵</span><small>LAN CLOUD AI</small></span>
        <span class="brand-divider" aria-hidden="true"></span>
        <span class="brand-product">文档中心</span>
      </a>
      <nav class="primary-nav" id="primaryNav" aria-label="主导航">
        <a href="../">产品官网</a>
        <a href="./" aria-current="page">文档</a>
        <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention" target="_blank" rel="noopener">GitHub</a>
      </nav>
      <div class="header-actions">
        {THEME_SWITCH}
        <a class="btn btn-primary btn-sm" href="../#contact">预约演示</a>
        <button type="button" class="menu-toggle" id="menuToggle" aria-controls="primaryNav" aria-expanded="false" aria-label="导航菜单"><span></span><span></span></button>
      </div>
    </div>
  </header>

  <div class="docs-shell">
    <aside class="docs-side" id="docsSide" aria-label="文档目录">
      <button type="button" class="docs-side-toggle" id="docsSideToggle" aria-expanded="false" aria-controls="docsSideNav">
        <span>文档目录 · {title}</span>
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg>
      </button>
      <p class="side-title">文档目录</p>
      <nav id="docsSideNav">
        {"".join(side)}
      </nav>
      <div class="side-foot">
        <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention" target="_blank" rel="noopener">GitHub 代码仓库</a>
        <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention/issues" target="_blank" rel="noopener">问题与建议反馈</a>
        <a href="../contact/wecom/">企业微信联系销售经理</a>
        <a href="mailto:lance@lancloudtech.com?subject=%E9%A2%84%E7%BA%A6%E5%85%B0%E8%8A%AF%E6%99%BA%E8%83%BD%E4%BF%9D%E5%AE%A2%E6%BC%94%E7%A4%BA">lance@lancloudtech.com</a>
        <a href="tel:+86-17380566771">+86 173 8056 6771</a>
      </div>
    </aside>
    <main class="docs-main" id="doc">
      <article class="doc">
        <div class="crumb">文档中心 / {title}</div>
        <h1>{title}</h1>
        <p class="lead">{lead}</p>
        {body}
        <nav class="pager" aria-label="章节翻页">{prev_html}{next_html}</nav>
      </article>
    </main>
  </div>

  <footer class="site-footer">
    <div class="container" style="max-width:1280px">
      <div class="footer-main">
        <div class="footer-brand">
          <a class="brand" href="../" aria-label="兰芯云朵">
            <span class="brand-mark">
              <img class="mark-light" src="../assets/logo/lan-mark-bright.svg" width="230" height="88" alt="">
              <img class="mark-dark" src="../assets/logo/lan-mark-black.svg" width="230" height="88" alt="">
            </span>
            <span class="brand-copy"><span class="brand-name">兰芯云朵</span><small>LAN CLOUD AI</small></span>
          </a>
          <p>让前沿 AI 能力深度融入企业日常经营。</p>
        </div>
        <nav class="footer-links" aria-label="页脚导航">
          <a href="../">产品官网</a>
          <a href="https://demo-retention.lancloudtech.com/" target="_blank" rel="noopener">在线体验</a>
          <a href="./">文档中心</a>
          <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention" target="_blank" rel="noopener">GitHub</a>
          <a href="https://lancloudtech.com" target="_blank" rel="noopener">兰芯云朵官网</a>
        </nav>
        <div class="footer-contact">
          <a href="../contact/wecom/">企业微信</a>
          <a href="mailto:lance@lancloudtech.com?subject=%E9%A2%84%E7%BA%A6%E5%85%B0%E8%8A%AF%E6%99%BA%E8%83%BD%E4%BF%9D%E5%AE%A2%E6%BC%94%E7%A4%BA">lance@lancloudtech.com</a>
          <a href="tel:+86-17380566771">+86 173 8056 6771</a>
        </div>
      </div>
      <div class="footer-legal">
        <div>
          <p>四川兰芯云朵智能科技有限公司 · Apache-2.0 开源许可协议</p>
          <p>统一社会信用代码：91510100MAEP9GMR9R</p>
          <p>中国（四川）自由贸易试验区成都高新区新程南一路19号3栋15层1501-1504号</p>
        </div>
        <div class="footer-reg"><a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener">蜀ICP备2026002396号</a><a href="https://lancloudtech.com" target="_blank" rel="noopener">兰芯云朵官网</a><span>© 2026 LAN Cloud AI</span></div>
      </div>
    </div>
  </footer>
  <script src="../wechat-share.js"></script>
  <script src="./docs.js"></script>
</body>
</html>
"""


# ---------------------------------------------------------------- pages
def page_index() -> str:
    entries = [
        ["运营门户（含五级角色切换）", f"<code>http://127.0.0.1:{PORTS['hub']}</code>", "统一门户入口、服务健康监测、全员公告与权限申请审批中心"],
        ["产品官网本地预览", f"<code>http://127.0.0.1:{PORTS['website']}</code>", "产品官方网站与技术文档中心本地预览服务"],
        ["兰芯保客 MCP 接入指南", f"<code>http://127.0.0.1:{PORTS['mcp']}/docs</code>", "39 项 MCP 工具目录、接入配置说明与演示访问令牌签发"],
        ["区域报表与豁免审批", f"<code>http://127.0.0.1:{PORTS['report']}</code>", "连续 30 天保客指标快照、单车单客明细与考核豁免审批"],
        ["兰芯联络人", f"<code>http://127.0.0.1:{PORTS['contacts']}</code>", "全国大区、特约门店、区域督导及服务经理权威主数据管理"],
        ["门店与用户分群", f"<code>http://127.0.0.1:{PORTS['groups']}</code>", "保有车辆档案、车主画像、企微客户群归属与自定义分群引擎"],
        ["LanClaw 云爪通知中心", f"<code>http://127.0.0.1:{PORTS['lanclaw']}</code>", "飞书交互卡片、群组通知、待办事项闭环网关与每日触达审计"],
        ["DMS 数据同步中台", f"<code>http://127.0.0.1:{PORTS['dms_sync']}</code>", "主机厂 DMS 数据标准化采集、数据集目录发布与同步调度控制台"],
        ["事故车超期提醒", f"<code>http://127.0.0.1:{PORTS['accident']}</code>", "事故维修在修工单 7 / 10 / 14 天三级超期预警与按期完工率核算"],
        ["VIP 保养提醒", f"<code>http://127.0.0.1:{PORTS['vip']}</code>", "S / A / B 级高净值客户保养跟进任务路由与督导确认闭环"],
        ["NSS 问卷提醒", f"<code>http://127.0.0.1:{PORTS['nss']}</code>", "新车交付第 89 天满意度调研前置提醒、NPS 追踪与周期周报"],
        ["企业微信管理与响应评分", f"<code>http://127.0.0.1:{PORTS['wecom']}</code>", "企业微信专属客户群覆盖率监测、响应超时判定与门店评分榜单"],
        ["全国一二网网点地图", f"<code>http://127.0.0.1:{PORTS['store_map']}</code>", "全国 210 家一网与二网售后服务网点地理空间分布可视化"],
        ["TOP 30 城客户热力图", f"<code>http://127.0.0.1:{PORTS['heatmap']}</code>", "全国重点 30 座城市区县级保客保有密度空间热力分布"],
    ]
    personas = [
        ["超级管理员", "<code>admin</code>", "林致远", "全平台读写、业务审批与账号权限治理；授权调用 39 / 39 项 MCP 工具"],
        ["只读管理员", "<code>readonly_admin</code>", "苏清河", "全平台全国业务明细只读查阅；授权调用 29 / 39 项只读 MCP 工具"],
        ["区域督导", "<code>supervisor</code>", "周明哲", "华东大区业务协同，智能体侧严格只读；授权调用 26 / 39 项 MCP 工具"],
        ["门店", "<code>store</code>", "陈思远", "行级隔离锁定绑定门店 <code>YC-SH01</code>；授权调用 21 / 39 项 MCP 工具"],
        ["普通用户", "<code>user</code>", "赵语桐", "仅限查阅汇总统计看板与通讯录，敏感明细自动脱敏掩码；授权调用 15 / 39 项 MCP 工具"],
    ]
    return f"""
<p><strong>兰芯智能保客 · 集团售后保客的 AI 运营中台</strong>面向汽车经销商集团与主机厂售后运营体系，统一整合组织与客户主数据中台、五大售后保客业务场景、地理空间可视化及 Model Context Protocol（MCP）智能体服务。本文介绍本地完整演示环境的部署、核验与访问方法。</p>
<div class="callout"><b>云端在线演示（免本地部署）：</b>可直接访问云端演示门户 <a href="https://demo-retention.lancloudtech.com/" target="_blank" rel="noopener">demo-retention.lancloudtech.com</a>。该环境托管于 Cloudflare Containers，空闲满 5 分钟自动转入休眠状态，首次冷启动唤醒约需 30 秒；页面右上角支持五级演示角色即时切换并跨子域同步会话。</div>
<div class="callout"><b>本地演示环境零外部依赖：</b>本地运行无需配置外部统一身份认证服务、飞书开放平台应用或真实 DMS 数据源，全套业务数据均由「云驰汽车」确定性样板数据生成器自动构建。</div>
<h2>运行环境要求</h2>
<ul>
  <li><strong>操作系统与运行时</strong>：macOS 或 Linux，Python 3.10 及以上版本（推荐 Python 3.12）。</li>
  <li><strong>存储空间</strong>：约需 300 MB 可用磁盘空间，用于存放 Python 虚拟环境与本地合成样板数据库。</li>
  <li><strong>网络端口</strong>：需确保本机以下 {len(entries)} 个本地回环端口未被占用：{", ".join(f"<code>{p}</code>" for p in sorted(set(PORTS.values())))}。</li>
</ul>
<h2>快速部署与启动</h2>
{code('''git clone https://github.com/LAN-Cloud-AI/lanxin-smart-retention.git
cd lanxin-smart-retention
./start_demo.sh''', 'Shell')}
<p>首次执行启动脚本时，系统将自动创建 <code>.venv</code> 虚拟环境并安装全部依赖项，随后在约 2 秒内完成全量样板数据初始化（<code>scripts/seed_oem_demo.py --if-missing</code>）。各服务运行日志统一输出至 <code>.runtime/logs/</code> 目录。</p>
<h2>服务访问入口</h2>
{table(["服务模块", "本地访问地址", "功能职责说明"], entries)}
<h2>五级演示身份</h2>
<p>各业务控制台右上角的身份菜单支持免密即时切换五级预设角色，角色切换将同步作用于网页端视图与 AI 助理演示令牌签发端点（<code>/demo/token</code>）。</p>
{table(["角色名称", "角色标识", "演示用户姓名", "数据与工具授权范围"], personas)}
<h2>服务停止与数据重置</h2>
{code('''# 停止全部本地演示服务进程
./stop_demo.sh

# 基于固定随机种子强制重建全量样板数据（生成结果完全可复现）
.venv/bin/python scripts/seed_oem_demo.py --seed 2026''', 'Shell')}
<h2>质量门禁与自动化验证</h2>
{code('''# 品牌脱敏、密钥零泄漏与前端界面规范严格扫描
.venv/bin/python scripts/verify_desensitization.py --strict

# 官方网站纯商务文案口径自动校验
.venv/bin/python scripts/verify_website_copy.py

# 核心五级权限模型与脱敏掩码策略单元测试
.venv/bin/pytest -q packages/lanxin-auth/tests services/mcp/tests

# 全系统启动与端到端冒烟测试：服务探活、五级 MCP 权限校验与通知闭环核验
./start_demo.sh && .venv/bin/python scripts/smoke_test_suite.py''', 'Shell')}
<h2>延伸阅读</h2>
<div class="card-grid">
  <a href="./architecture.html"><b>产品架构</b><span>四层解耦技术架构交互蓝图与跨模块数据流</span></a>
  <a href="./ai-assistant.html"><b>AI 助理接入与沙盒</b><span>在 Claude 与 Cursor 客户端接入兰芯保客 MCP 服务</span></a>
  <a href="./white-label.html"><b>品牌白标</b><span>通过单一品牌配置文件切换主机厂标识与业务参数</span></a>
  <a href="./deployment.html"><b>生产部署与安全</b><span>企业统一身份认证、飞书应用与 DMS 数据源对接规范</span></a>
</div>
"""


def page_architecture() -> str:
    return """
<p><strong>兰芯智能保客 · 集团售后保客的 AI 运营中台</strong>采用四层解耦架构设计：<strong>底座层</strong>提供统一身份认证、五级权限控制与主机厂品牌白标配置；<strong>中台层</strong>集中沉淀组织主数据、客户与门店分群、DMS 标准化数据集及消息通知网关；<strong>应用层</strong>承载五大售后保客业务场景与两项空间可视化服务；<strong>入口层</strong>同时面向业务人员（运营门户）与智能体客户端（兰芯保客 MCP）。全平台所有子系统共享同一权威主数据源、同一套权限策略与统一通知闭环网关。</p>
<h2>交互式架构蓝图</h2>
<p>点选下方任意架构节点（或右侧面板中的关联模块标签），即可检视对应模块的核心职责、监听端口及上下游数据联动关系。</p>
<div class="arch-legend" aria-hidden="true">
  <span class="arch-legend-item"><span class="arch-swatch"></span>当前选中模块</span>
  <span class="arch-legend-item"><span class="arch-swatch linked"></span>上下游关联模块</span>
</div>
<div class="arch-layout">
  <div class="arch-layers">
    <div class="arch-layer">
      <div class="layer-label"><span>第 4 层 · 统一门户入口与智能体服务</span><span>Portal / MCP</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="hub" aria-pressed="false"><strong>运营门户</strong><span>:9004 · Hub</span></button>
        <button type="button" class="arch-node" data-node="mcp" aria-pressed="true"><strong>兰芯保客 MCP</strong><span>:9014 · 39 Tools</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 3 层 · 五大售后保客场景与空间地图</span><span>Apps &amp; Maps</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="report" aria-pressed="false"><strong>区域报表与豁免</strong><span>:9013</span></button>
        <button type="button" class="arch-node" data-node="accident" aria-pressed="false"><strong>事故车超期提醒</strong><span>:9000 · 7/10/14d</span></button>
        <button type="button" class="arch-node" data-node="vip" aria-pressed="false"><strong>VIP 保养闭环</strong><span>:9002</span></button>
        <button type="button" class="arch-node" data-node="nss" aria-pressed="false"><strong>NSS 90 天满意度</strong><span>:9005 · Day-89</span></button>
        <button type="button" class="arch-node" data-node="wecom" aria-pressed="false"><strong>企微群与响应评分</strong><span>:5001</span></button>
        <button type="button" class="arch-node" data-node="maps" aria-pressed="false"><strong>网点地图与热力图</strong><span>:9018 / :9019</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 2 层 · 主数据、分群与协同中台</span><span>Core Platform</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="contacts" aria-pressed="false"><strong>兰芯联络人</strong><span>:9015 · Master Data</span></button>
        <button type="button" class="arch-node" data-node="groups" aria-pressed="false"><strong>门店与用户分群</strong><span>:9016</span></button>
        <button type="button" class="arch-node" data-node="dms" aria-pressed="false"><strong>DMS 数据同步中台</strong><span>:9003 · Connector</span></button>
        <button type="button" class="arch-node" data-node="lanclaw" aria-pressed="false"><strong>LanClaw 云爪通知中心</strong><span>:9017 · IM Gateway</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 1 层 · 统一身份与品牌白标底座</span><span>Foundation</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="auth" aria-pressed="false"><strong>lanxin-auth 五级权限</strong><span>OIDC + Demo Switcher</span></button>
        <button type="button" class="arch-node" data-node="brand" aria-pressed="false"><strong>oem_brand.json 白标</strong><span>BoardUI Design System</span></button>
      </div>
    </div>
  </div>
  <aside class="arch-detail" aria-live="polite">
    <div class="arch-detail-head"><h3 id="archDetailTitle">兰芯保客 MCP 服务端</h3><span class="port-pill" id="archDetailPort">:9014</span></div>
    <p class="detail-desc" id="archDetailDesc"></p>
    <ul class="detail-list" id="archDetailBullets"></ul>
    <div class="detail-sub">上下游关联模块（点击跳转）</div>
    <div class="pipe-tags" id="archDetailLinks"></div>
  </aside>
</div>
<h2>核心跨模块数据流</h2>
<ol>
  <li><strong>权威主数据分发</strong>：兰芯联络人与门店及用户分群服务在每次写操作提交后，以原子方式导出 <code>store_directory.json</code> 与 <code>store_groups.json</code>；下游各业务子系统按统一数据契约读取，确保全平台组织架构与分群口径严格一致。</li>
  <li><strong>业务数据采集与标准化</strong>：DMS 数据同步中台通过可插拔连接器（Connector）统一采集维修工单、保养任务与售后源表，经标准化转换后写入 <code>reportdb.sqlite3</code> 与 <code>data/dms_hub/</code> 数据集目录。</li>
  <li><strong>业务规则评估与预警触发</strong>：事故车超期提醒、VIP 保养提醒、NSS 问卷提醒及企业微信管理等应用按既定调度策略计算命中清单，并调用 LanClaw 云爪通知中心定向下发交互卡片与飞书待办任务。</li>
  <li><strong>一线处置与闭环回写</strong>：业务人员在交互卡片完成处置确认后，LanClaw 云爪通知中心实时回调对应业务子系统更新闭环状态，并按日汇总各业务线触达率与待办完成率。</li>
  <li><strong>智能体同权受控查询</strong>：兰芯保客 MCP 严格以调用者本人身份访问上述业务数据源，依据五级角色策略执行行级数据过滤与敏感字段脱敏掩码，并将全量调用明细实时落盘至审计日志。</li>
</ol>
<h2>代码仓库目录结构</h2>
""" + code(
        """
lanxin-smart-retention/
├── config/                 # oem_brand.json 主机厂品牌白标配置、permissions-policy.json 权限策略
├── packages/
│   ├── lanxin-auth/        # 统一身份认证与五级权限控制底座（含演示身份即时切换）
│   ├── lanxin-brand/       # 品牌白标元数据读取与模板上下文注入
│   └── design-system/      # BoardUI 设计系统样式与标准品牌资产（sync.sh 分发至全部子系统）
├── services/               # 核心中台服务：hub / contacts / groups / lanclaw / dms-sync / mcp
├── apps/                   # 售后保客应用：accident / vip / nss / wecom
├── maps/                   # 空间地理可视化：store-map / top30-heatmap
├── scripts/                # 合成样板数据构建、品牌同步、安全门禁与冒烟测试、文档中心生成
└── website/                # 产品官方网站与技术文档中心（支持静态托管部署）
""",
        "目录结构",
    )


def page_services() -> str:
    rows = [
        ["运营门户", "<code>services/hub</code>", PORTS["hub"], "Flask", "统一访问入口、门户公告、权限申请与审批、服务端口健康监测"],
        ["兰芯联络人", "<code>services/contacts</code>", PORTS["contacts"], "Flask", "大区、特约门店、督导及服务经理权威主数据维护、退网交接与变更审计"],
        ["门店与用户分群", "<code>services/groups</code>", PORTS["groups"], "Flask", "保有车辆与车主档案管理、企微客户群归属映射及自定义业务分群"],
        ["LanClaw 云爪通知中心", "<code>services/lanclaw</code>", PORTS["lanclaw"], "Flask", "飞书交互卡片、群组通知、待办事项统一网关与每日触达审计统计"],
        ["DMS 数据同步中台", "<code>services/dms-sync</code>", PORTS["dms_sync"], "Flask", "主机厂 DMS 业务数据标准化采集、清洗转换与数据集目录发布"],
        ["区域报表与豁免审批", "<code>services/dms-sync/reportdb</code>", PORTS["report"], "Flask", "11 张业务源表联动指标核算、门店考核豁免提报与区域督导审批"],
        ["兰芯保客 MCP", "<code>services/mcp</code>", PORTS["mcp"], "Starlette / MCP", "39 项受控业务工具、OAuth 2.0 受保护资源服务端与结构化调用审计"],
        ["事故车超期提醒", "<code>apps/accident</code>", PORTS["accident"], "Flask", "在修事故工单 7 / 10 / 14 天三级超期预警、升级触达与完工率核算"],
        ["VIP 保养提醒", "<code>apps/vip</code>", PORTS["vip"], "Flask", "S / A / B 级客户保养任务识别、督导交互卡片路由与确认闭环回写"],
        ["NSS 问卷提醒", "<code>apps/nss</code>", PORTS["nss"], "Flask", "新车交付第 89 天满意度调研前置提醒、售后 NPS 追踪与周期周报"],
        ["企业微信管理", "<code>apps/wecom</code>", PORTS["wecom"], "Flask", "专属客户服务群覆盖率监测、响应超时判定与门店服务评分榜单"],
        ["全国一二网网点地图", "<code>maps/store-map</code>", PORTS["store_map"], "静态站点", "全国 210 家一网与二网售后服务网点地理空间分布可视化"],
        ["TOP 30 城客户热力图", "<code>maps/top30-heatmap</code>", PORTS["heatmap"], "静态站点", "重点 30 座城市区县级保客保有密度空间热力分布"],
        ["产品官网与文档中心", "<code>website</code>", PORTS["website"], "静态站点", "产品商务官网与技术文档中心"],
    ]
    rows = [[r[0], r[1], f"<code>{r[2]}</code>", r[3], r[4]] for r in rows]
    return f"""
<p>全平台各服务监听端口集中声明于 <code>config/oem_brand.json</code> 的 <code>ports</code> 配置节点，由本地编排脚本 <code>start_demo.sh</code> 统一读取并拉起各服务进程。</p>
<h2>子系统与端口清册</h2>
{table(["服务名称", "代码目录", "监听端口", "技术栈", "核心职责说明"], rows)}
<h2>核心共享包</h2>
{table(["共享包名称", "代码目录", "架构职责说明"], [
    ["lanxin-auth", "<code>packages/lanxin-auth</code>", "承载统一身份认证（Casdoor OIDC 与飞书验证码）、五级角色鉴权、演示身份即时切换及系统间服务令牌校验"],
    ["lanxin-brand", "<code>packages/lanxin-brand</code>", "读取 <code>config/oem_brand.json</code> 白标配置，向各子系统后端与前端模板统一注入技术平台署名与主机厂品牌元数据"],
    ["design-system", "<code>packages/design-system</code>", "维护 BoardUI 共享设计系统样式、线性图标与标准品牌图像资产；通过 <code>sync.sh</code> 统一分发至全部子系统"],
])}
<h2>服务健康检查</h2>
{code('''# 各 Flask 业务子系统均提供根路径探活响应；MCP 服务端提供独立健康检查端点
curl -s http://127.0.0.1:9014/healthz
.venv/bin/python scripts/smoke_test_suite.py''', 'Shell')}
<div class="callout"><b>共享设计系统同步规范：</b>修改 <code>packages/design-system</code> 目录下的共享样式、图标或品牌资产后，须执行 <code>bash packages/design-system/sync.sh</code> 将标准资源同步至全部子系统；安全门禁脚本 <code>verify_desensitization.py</code> 将逐字节核验各子系统品牌图像与标准资产的一致性。</div>
"""


def page_roles() -> str:
    rank = {"user": 0, "store": 1, "supervisor": 2, "readonly_admin": 3, "admin": 4}
    tools = sorted(TOOL_POLICIES.items(), key=lambda kv: (kv[1].is_write, rank.get(kv[1].min_role, 0), kv[0]))
    rows = []
    for name, pol in tools:
        kind = '<span class="pill w">写</span>' if pol.is_write else '<span class="pill r">读</span>'
        rows.append([
            f"<code>{name}</code>",
            SYSTEM_LABEL.get(pol.system, pol.system or "通用"),
            ROLE_LABEL.get(pol.min_role, pol.min_role),
            kind,
            TOOL_DESC.get(name, ""),
        ])
    n_write = sum(1 for p in TOOL_POLICIES.values() if p.is_write)
    return f"""
<p>网页控制台与 AI 助理（MCP）共用同一套五级角色体系与集中式声明权限策略（<code>config/permissions-policy.json</code>），实现<strong>网页端与智能体端严格的实时身份同权控制</strong>。权限策略更新后无需重新登录，即可跨全部子系统即时生效。</p>
<h2>五级角色权限矩阵</h2>
{table(["角色名称", "角色标识", "网页端数据与操作范围", "AI 助理（MCP）权限约束", "可见工具数（演示身份）"], [
    ["超级管理员", "<code>admin</code>", "全平台系统读写、业务审批与账号权限治理", "唯一允许调用管理类写操作工具的角色", "<b>39</b> / 39"],
    ["只读管理员", "<code>readonly_admin</code>", "全平台全国业务明细只读查阅", "全局明细只读，禁止一切写操作", "<b>29</b> / 39"],
    ["区域督导", "<code>supervisor</code>", "已授权子系统的全国明细只读查阅与辖区业务协同", "已授权系统明细只读，禁止写操作", "<b>26</b> / 39"],
    ["门店", "<code>store</code>", "仅限访问绑定门店数据（按 <code>store_codes</code> 行级隔离）", "只读访问，查询结果自动按绑定门店行级过滤", "<b>21</b> / 39"],
    ["普通用户", "<code>user</code>", "仅限查阅汇总统计看板与通讯录，单车单客敏感明细隐藏", "仅可调用汇总统计类工具，禁止访问单车单客明细", "<b>15</b> / 39"],
])}
<h2>核心授权与安全机制</h2>
<ul>
  <li><strong>写操作权限严格隔离</strong>：全部 {n_write} 项管理类写操作工具仅对全局超级管理员（<code>admin</code>）公开并授权执行；其余角色在工具发现阶段（<code>tools/list</code>）即自动隐藏写操作工具，任何越权调用请求均在协议层直接拦截拒绝。</li>
  <li><strong>子系统级访问授权核验</strong>：每次工具调用均首先校验调用者是否拥有目标业务子系统的访问授权，继而核验其在该子系统内的有效角色等级是否满足工具最低角色要求。</li>
  <li><strong>门店数据行级隔离锁定</strong>：门店角色（<code>store</code>）的所有数据查询请求均强制注入 <code>store_codes</code> 行级过滤条件，严格隔离非绑定门店的业务数据。</li>
  <li><strong>敏感字段自动脱敏掩码</strong>：针对不具备完整明细查阅权限的角色，返回数据载荷中的车主姓名、车架号（VIN）等个人敏感字段均由脱敏模块（<code>masking.py</code>）自动执行脱敏掩码处理。</li>
  <li><strong>全链路结构化操作审计</strong>：每次 MCP 工具调用均实时追加写入 <code>services/mcp/data/mcp_audit.jsonl</code>（文件权限强制设为 <code>0600</code>），完整记录调用者账号、角色范围、工具名称、执行状态及返回记录行数。</li>
</ul>
<h2>MCP 工具授权目录（{len(TOOL_POLICIES)} 项）</h2>
<p>下表列出全部 {len(TOOL_POLICIES)} 项 MCP 工具的所属业务子系统、读写类型及最低授权角色（调用者须同时具备对应业务子系统的访问权限）。</p>
{table(["工具名称", "所属系统", "最低角色", "读写类型", "功能职责说明"], rows)}
"""


def page_ai() -> str:
    mcp = f"http://127.0.0.1:{PORTS['mcp']}"
    claude_cfg = {
        "mcpServers": {
            "lanxin-retention": {
                "type": "http",
                "url": f"{mcp}/mcp",
                "headers": {"Authorization": "Bearer <从 /demo/token 获取的演示访问令牌>"},
            }
        }
    }
    return f"""
<p>兰芯保客 MCP 服务端遵循 Model Context Protocol（Streamable HTTP 传输规范）构建，并符合 OAuth 2.0 受保护资源元数据标准（RFC 9728）。外部智能体客户端严格以<strong>调用者本人身份</strong>受控访问业务数据，其可见工具集、行级数据隔离范围及脱敏掩码策略与网页端保持完全一致。</p>
<h2>服务端点说明</h2>
{table(["端点地址", "协议与功能说明"], [
    [f"<code>{mcp}/mcp</code>", "MCP 核心协议通信端点（Streamable HTTP）"],
    [f"<code>{mcp}/docs</code>", "开发者交互式接入指南、工具目录与角色授权说明"],
    [f"<code>{mcp}/demo/token</code>", "本地演示模式令牌签发端点，支持按五级预设身份签发测试令牌（需启用 <code>LANXIN_MCP_DEMO_TOKENS=1</code>）"],
    [f"<code>{mcp}/.well-known/oauth-protected-resource</code>", "OAuth 2.0 受保护资源元数据端点（RFC 9728），供客户端自动发现授权服务器"],
    [f"<code>{mcp}/healthz</code>", "服务存活与健康状态检查端点"],
])}
<h2>客户端接入配置（演示模式）</h2>
<ol>
  <li>在项目根目录执行 <code>./start_demo.sh</code> 启动全套本地服务。</li>
  <li>访问 <code>{mcp}/docs</code> 接入指南页面，选定目标演示身份并复制对应的访问令牌。</li>
  <li>在支持远程 HTTP MCP 的智能体客户端（如 Claude Desktop、Claude Code、Cursor 等）配置文件中写入以下服务声明：</li>
</ol>
{code(json.dumps(claude_cfg, ensure_ascii=False, indent=2), 'JSON')}
<p>亦可通过命令行直接发起协议初始化握手请求以验证连通性：</p>
{code(f'''TOKEN=$(curl -s "{mcp}/demo/token?role=store" | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -X POST {mcp}/mcp \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -H "Accept: application/json, text/event-stream" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"initialize","params":{{"protocolVersion":"2025-06-18","capabilities":{{}},"clientInfo":{{"name":"curl","version":"1"}}}}}}\'''', 'Shell')}
<div class="callout warn"><b>生产环境安全约束：</b>生产部署时必须显式禁用演示令牌签发功能（设置 <code>LANXIN_MCP_DEMO_TOKENS=0</code>），统一由企业身份认证服务（如 Casdoor）签发标准 OAuth 2.0 访问令牌，并正确配置 <code>LANXIN_MCP_ISSUER</code> 与 <code>LANXIN_MCP_RESOURCE_URL</code>。详细配置规范请参阅 <a href="./deployment.html">生产部署与安全</a>。</div>
<h2>五级角色权限沙盒模拟器</h2>
<p>在下方沙盒中切换登录身份与业务查询指令，可直观对比不同角色下的可见工具数量、协议响应载荷及底层结构化审计记录（示例数据源自「云驰汽车」合成样板数据集）。</p>
<div class="mcp-grid">
  <div class="mcp-controls">
    <div>
      <div class="ctrl-title">第 1 步 · 选择当前登录身份</div>
      <div class="persona-list">
        <button type="button" class="persona-btn active" data-persona="admin" aria-pressed="true"><div><strong>林致远 · 超级管理员</strong><small>全平台读写，唯一可执行写操作角色</small></div><span class="tool-count-badge">39</span></button>
        <button type="button" class="persona-btn" data-persona="readonly_admin" aria-pressed="false"><div><strong>苏清河 · 只读管理员</strong><small>全平台全国明细只读</small></div><span class="tool-count-badge">29</span></button>
        <button type="button" class="persona-btn" data-persona="supervisor" aria-pressed="false"><div><strong>周明哲 · 华东区督导</strong><small>已授权子系统明细只读</small></div><span class="tool-count-badge">26</span></button>
        <button type="button" class="persona-btn" data-persona="store" aria-pressed="false"><div><strong>陈思远 · 上海浦东店经理</strong><small>行级隔离锁定 YC-SH01</small></div><span class="tool-count-badge">21</span></button>
        <button type="button" class="persona-btn" data-persona="user" aria-pressed="false"><div><strong>赵语桐 · 售后运营专员</strong><small>仅限汇总工具，敏感字段脱敏掩码</small></div><span class="tool-count-badge">15</span></button>
      </div>
    </div>
    <div>
      <div class="ctrl-title">第 2 步 · 选择向 AI 助理下达的业务指令</div>
      <div class="prompt-list">
        <button type="button" class="prompt-btn active" data-prompt="accident" aria-pressed="true">“查询当前在修超期 10 天以上的事故车工单明细”</button>
        <button type="button" class="prompt-btn" data-prompt="vip" aria-pressed="false">“查询上海浦东店待跟进的 S / A 级 VIP 保养客户清单”</button>
        <button type="button" class="prompt-btn" data-prompt="write" aria-pressed="false">“向全平台发布一条冬季售后保客关怀公告”（管理写操作）</button>
      </div>
    </div>
  </div>
  <div class="mcp-output">
    <div class="mcp-out-bar"><strong id="mcpRoleLabel">林致远 · 超级管理员 · 可见工具 39 / 39</strong><div class="mcp-badges" id="mcpBadges"></div></div>
    <pre class="mcp-json" id="mcpJsonOut"></pre>
    <div class="mcp-audit" id="mcpAuditOut"></div>
  </div>
</div>
<h2>MCP 资源目录（Resources）</h2>
<ul>
  <li><code>lanxin://stores</code>：特约门店权威名录（依据调用者角色与绑定门店范围自动过滤）。</li>
  <li><code>lanxin://reports/latest-summary</code>：最新一期区域售后保客报表核心指标汇总快照。</li>
</ul>
"""


def page_white_label() -> str:
    oem = BRAND["oem"]
    fields = [
        ["<code>brand_zh</code> / <code>brand_en</code>", "主机厂中英文正式品牌名称", f"{oem['brand_zh']} / {oem['brand_en']}"],
        ["<code>short_prefix</code>", "特约门店简称统一前缀", oem["short_prefix"]],
        ["<code>vin_wmi</code>", "合成车架号前 3 位世界制造商识别码（WMI）", oem["vin_wmi"]],
        ["<code>store_code_prefix</code>", "特约门店标准编码前缀", oem["store_code_prefix"]],
        ["<code>vehicle_series</code>", "全量在售与保有车系目录", " / ".join(oem["vehicle_series"])],
        ["<code>nss_eligible_series</code>", "纳入交付满 90 天满意度调研范围的车系清单", " / ".join(oem["nss_eligible_series"])],
        ["<code>wecom_default_keyword</code>", "企业微信客户服务群检索默认关键字", oem["wecom_default_keyword"]],
        ["<code>wecom_bot_name</code>", "企业微信服务群机器人显示名称", oem["wecom_bot_name"]],
    ]
    return f"""
<p><strong>兰芯智能保客 · 集团售后保客的 AI 运营中台</strong>在架构层将技术平台署名（兰芯云朵）与示范主机厂业务元数据（默认样板品牌为「云驰汽车」）彻底解耦。在企业售前方案验证或客户私有化交付实施时，仅需编辑 <code>config/oem_brand.json</code> 单一配置文件并执行品牌同步脚本，即可完成全平台 12 个业务控制台、合成样板数据集及 2 项空间地图的主机厂品牌切换。</p>
<h2>主机厂品牌配置项（<code>oem</code>）</h2>
{table(["配置项名称", "业务含义说明", "默认示范配置值"], fields)}
<p>同一配置文件中的 <code>vendor</code> 与 <code>suite</code> 节点分别定义技术平台署名与各子系统标准命名，<code>ports</code> 节点集中声明各子系统服务监听端口。</p>
<h2>品牌切换操作流程</h2>
{code('''# 1. 编辑 config/oem_brand.json 中的 oem 主机厂元数据节点
# 2. 将品牌配置同步至各子系统并重新构建合成样板数据
.venv/bin/python scripts/rebrand_sync.py
.venv/bin/python scripts/seed_oem_demo.py --seed 2026
# 3. 重启本地演示环境使配置全面生效
./stop_demo.sh && ./start_demo.sh''', 'Shell')}
<h2>多品牌白标配置交互预览</h2>
<p>选择下方预设主机厂方案，实时预览运营门户品牌呈现效果及对应的标准化配置结构。</p>
<div class="wl-grid">
  <div class="wl-card">
    <div class="wl-pills">
      <button type="button" class="wl-btn active" data-wl="yunchi" aria-pressed="true">云驰汽车（默认样板）</button>
      <button type="button" class="wl-btn" data-wl="xinglan" aria-pressed="false">星澜汽车</button>
      <button type="button" class="wl-btn" data-wl="jiyao" aria-pressed="false">极曜汽车</button>
    </div>
    <div class="wl-preview-bar">
      <div style="display:flex;align-items:center;gap:10px"><span class="brand-mark" style="width:48px;height:18px"><img class="mark-light" src="../assets/logo/lan-mark-bright.svg" alt="兰芯云朵" width="48" height="18"><img class="mark-dark" src="../assets/logo/lan-mark-black.svg" alt="兰芯云朵" width="48" height="18"></span><strong id="wlPreviewBrand">云驰汽车 · 售后保客运营门户</strong></div>
      <span class="tag tag-blue">兰芯云朵出品</span>
    </div>
    <div class="wl-kv"><span>标杆样板门店</span><strong id="wlPreviewStore">云驰上海浦东旗舰服务中心 (YC-SH01)</strong></div>
    <div class="wl-kv"><span>在售与保有车系</span><strong id="wlPreviewSeries">全新YC-7 / YC-9 / YC-9L / YC-X5</strong></div>
    <div class="wl-kv"><span>车架号 WMI / 门店编码前缀</span><strong id="wlPreviewPrefix">LYC / YC</strong></div>
    <div class="wl-kv"><span>企微客户群默认检索词</span><strong id="wlPreviewKeyword">YC-9-VIP</strong></div>
  </div>
  <pre class="wl-json" id="wlJsonCode"></pre>
</div>
<h2>视觉与品牌标识资产</h2>
<p>平台标准徽标与多尺寸图标资产统一维护于 <code>packages/design-system/brand/</code> 目录，由 <code>scripts/build_brand_assets.py</code> 构建生成并通过 <code>packages/design-system/sync.sh</code> 分发至各业务子系统。实施客户专属标识定制时，替换上述标准目录中的图像资源并重新执行同步脚本即可；自动化门禁脚本将严格校验各子系统副本的字节级一致性。</p>
<div class="callout"><b>开源许可署名规范：</b>依据 Apache License 2.0 第 4(d) 条款规定，在再分发本软件或发布衍生作品时，须完整保留代码仓库根目录 <code>NOTICE</code> 文件中的「兰芯云朵 · LAN Cloud AI」原始著作权与品牌署名声明。</div>
"""


def page_sample_data() -> str:
    inv = [
        ["组织架构与服务网点", "6 大业务区域 · 30 座核心城市 · 120 家在营一网门店（含 18 家直营旗舰店与 102 家授权特约店）、8 家退网归档门店及 90 家二网服务网点，共计 210 个地理空间点位", "<code>services/contacts/data</code>、<code>maps/*/data</code>"],
        ["人员与角色主数据", "24 位区域督导 · 268 位门店服务经理 · 5 个预设演示角色身份", "<code>services/contacts/data/contacts.sqlite3</code>"],
        ["保有车辆与车主档案", "18,000 辆合成样板车辆（车架号前缀 <code>LYC</code>）· 16,500 位车主档案", "<code>services/groups/data/groups.sqlite3</code>"],
        ["区域售后保客报表", "连续 30 天全国门店指标日报快照 · 86 条考核豁免申请与审批记录", "<code>services/dms-sync/data/reportdb.sqlite3</code>"],
        ["事故车超期提醒", "430 条事故维修工单（含 68 辆当前在修车辆）", "<code>apps/accident/data</code>"],
        ["VIP 客户保养闭环", "620 位 S / A / B 级高净值客户档案 · 185 条保养跟进任务", "<code>apps/vip/data</code>"],
        ["NSS 满意度前置提醒", "1,560 辆交付回访队列车辆 · 960 条售后 NPS 评分记录 · 4 期标准化周报", "<code>apps/nss/data</code>"],
        ["企业微信服务群管理", "4,260 个专属客户服务群 · 3,150 条服务响应超时记录", "<code>apps/wecom/timeout.db</code>、<code>data.json</code>"],
        ["LanClaw 通知中心", "5,280 余条飞书交互卡片通知与待办事项闭环审计日志", "<code>services/lanclaw/data/lanclaw.sqlite3</code>"],
        ["MCP 智能体调用审计", "320 条结构化工具调用与脱敏掩码审计记录", "<code>services/mcp/data/mcp_audit.jsonl</code>"],
    ]
    return f"""
<p>全平台演示环境所使用的样板数据均由 <code>scripts/seed_oem_demo.py</code> 基于固定随机种子（Deterministic Seed）确定性构建生成，全量初始化耗时约 2 秒。各子系统间的核心业务主键（特约门店编码、车架号 VIN、管辖大区及区域督导）保持严格参照完整性。全部记录均为程序合成数据，不包含任何真实自然人个人信息或车企商业经营数据。</p>
<h2>合成样板数据集清册</h2>
{table(["业务数据域", "数据规模与覆盖维度", "本地存储路径"], inv)}
<h2>数据初始化与全量重建</h2>
{code('''# 仅在本地数据缺失时执行初始化（start_demo.sh 默认调用方式）
.venv/bin/python scripts/seed_oem_demo.py --if-missing

# 指定固定随机种子强制执行全量重建（相同种子生成结果完全一致）
.venv/bin/python scripts/seed_oem_demo.py --seed 2026''', 'Shell')}
<div class="callout"><b>版本库体积控制说明：</b>两个体积超过 10 MB 的本地合成数据库文件（<code>groups.sqlite3</code> 与 <code>reportdb.sqlite3</code>）不纳入 Git 版本库追踪，克隆代码仓库后首次执行启动脚本时将在本地自动构建生成。</div>
<h2>主键编码与时间基准规范</h2>
<ul>
  <li><strong>门店编码规范</strong>：统一采用 <code>前缀-城市拼音缩写与两位序号</code> 格式（如 <code>YC-SH01</code>），其中编码前缀读取自 <code>oem_brand.json</code> 中的 <code>store_code_prefix</code> 配置项。</li>
  <li><strong>车架号（VIN）构造规范</strong>：统一以 <code>vin_wmi</code> 配置值作为前 3 位世界制造商识别码（默认 <code>LYC</code>），第 4 位字符标识具体车系代号。</li>
  <li><strong>备件编码归一化规则</strong>：区域售后报表在核算常备件备库率时自动剔除备件编码中的连字符（例如将 <code>YC-SP-1001</code> 归一化为 <code>YCSP1001</code> 后执行精确匹配）。</li>
  <li><strong>演示业务时间基准</strong>：全套样板数据的业务基准日期锚定于 <code>2026-12-31</code>，连续 30 天日报历史快照自该基准日向前逐日推算生成。</li>
</ul>
"""


def page_deployment() -> str:
    return f"""
<p>本地演示模式适用于产品功能评估与售前方案验证。在面向生产环境实施企业级私有化部署时，须对接企业统一身份认证服务、飞书企业自建应用与真实主机厂 DMS 数据源，并严格关闭全部演示与沙盒开关。</p>
<h2>1. 统一身份认证与权限配置</h2>
{table(["环境变量", "参数配置说明"], [
    ["<code>LANXIN_AUTH</code>", "鉴权运行模式：<code>on</code>（生产环境强制登录鉴权）、<code>audit</code>（仅审计记录）、<code>off</code>（关闭）或 <code>demo</code>（本地演示角色切换，生产环境严禁启用）"],
    ["<code>LANXIN_AUTH_LOGIN_MODE</code>", "登录认证方式：<code>casdoor</code>（标准 OIDC 协议）或 <code>feishu_otp</code>（飞书动态验证码认证）"],
    ["<code>LANXIN_AUTH_ISSUER</code> / <code>LANXIN_AUTH_CLIENT_ID</code> / <code>LANXIN_AUTH_CLIENT_SECRET</code>", "OIDC 身份提供商颁发者地址与客户端应用凭据"],
    ["<code>LANXIN_AUTH_BASE_URL</code>", "各业务子系统对外公网或内网标准访问地址，用于构造认证回调链接"],
    ["<code>LANXIN_AUTH_SESSION_SECRET</code> / <code>LANXIN_AUTH_SSO_SECRET</code>", "会话签名与跨子系统单点登录签名密钥（生产环境须配置不少于 32 字节的高熵随机密钥）"],
    ["<code>LANXIN_AUTH_COOKIE_DOMAIN</code>", "跨子域共享登录会话状态的父级 Cookie 域名"],
    ["<code>LANXIN_AUTH_POLICY_FILE</code>", "集中式权限策略文件路径，默认读取 <code>config/permissions-policy.json</code>"],
    ["<code>LANXIN_AUTH_SERVICE_TOKENS</code>", "内部子系统间调用认证令牌列表，格式为 <code>name:role:token</code>（令牌长度不少于 20 个字符）"],
])}
<h2>2. 消息与待办网关配置（飞书）</h2>
{table(["环境变量", "参数配置说明"], [
    ["<code>LANCLAW_SANDBOX</code>", "生产环境须设为 <code>0</code> 以启用真实飞书消息下发（本地演示模式默认为 <code>1</code>，由内置沙盒模拟消息发送与交互回调）"],
    ["<code>LANCLAW_FEISHU_APP_ID</code> / <code>LANCLAW_FEISHU_APP_SECRET</code>", "飞书开放平台企业自建应用凭据（需开通即时消息、交互卡片及飞书待办任务相关权限）"],
    ["<code>FEISHU_TODO_ENABLED</code>", "下发预警交互卡片时是否同步为责任人创建飞书待办事项"],
    ["<code>LANXIN_LANCLAW_TOKEN</code>", "各保客业务子系统调用 LanClaw 云爪通知中心的服务间认证令牌"],
])}
<h2>3. 主机厂 DMS 数据源对接</h2>
<p>DMS 数据同步中台通过标准化连接器（Connector）抽象层对接主机厂售后管理系统。演示环境内置本地合成样板数据同步流水线；生产环境可根据客户 IT 架构选用 REST API 接口同步、数据仓库只读视图抽取或受控自动化报表导出任一接入方式，仅需将标准化数据集输出至 <code>LANXIN_DMS_DATA_DIR</code> 指定目录，下游区域售后报表与各超期提醒子系统即可无需代码改造直接投入运行。</p>
<h2>4. 智能体服务端配置（MCP）</h2>
{table(["环境变量", "参数配置说明"], [
    ["<code>LANXIN_MCP_DEMO_TOKENS</code>", "生产环境必须显式设为 <code>0</code>，严禁开启免密演示令牌签发端点"],
    ["<code>LANXIN_MCP_ISSUER</code>", "OAuth 2.0 统一身份授权服务器颁发者地址"],
    ["<code>LANXIN_MCP_RESOURCE_URL</code>", "兰芯保客 MCP 受保护资源对外标准 HTTPS 访问地址"],
    ["<code>LANXIN_MCP_ROLE_PREFIX</code>", "统一身份令牌中的业务角色命名前缀，默认值为 <code>lanxin-</code>"],
    ["<code>LANXIN_MCP_AUDIT_LOG</code>", "MCP 结构化调用审计日志落盘路径（服务启动时自动以 <code>0600</code> 最小权限创建）"],
])}
<h2>5. 单容器构建与 Cloudflare Containers 部署</h2>
<p>代码仓库根目录提供标准化 <code>Dockerfile</code>（将全套 11 个 Python 服务进程、2 项静态空间地图与 Nginx 反向代理封装至单一容器镜像，并在镜像构建阶段预生成合成样板数据），<code>deploy/cloudflare/</code> 目录包含配套的 Cloudflare Worker 与 Durable Object Container 边缘路由配置：</p>
{code('''# 本地构建单容器演示镜像（容器内监听 8080 端口，依据 X-Lanxin-Host 或 Host 请求头路由至对应子系统）
docker build --platform linux/amd64 -t lanxin-retention-demo .

# 发布至 Cloudflare Containers（默认配置空闲 5 分钟后自动休眠以控制运行成本）
cd deploy/cloudflare && wrangler deploy''', 'Shell')}
<h2>6. 生产环境上线安全核查清单</h2>
<ul>
  <li><strong>关闭全部演示与沙盒开关</strong>：核验生产环境变量已明确配置为 <code>LANXIN_AUTH=on</code>、<code>LANCLAW_SANDBOX=0</code> 及 <code>LANXIN_MCP_DEMO_TOKENS=0</code>。</li>
  <li><strong>轮换全量会话与服务间密钥</strong>：严禁在生产环境沿用 <code>start_demo.sh</code> 中的本地默认密钥，所有签名密钥与服务令牌均须替换为高熵随机机密值并纳入企业密钥管理系统。</li>
  <li><strong>落实传输层加密与网络边界收敛</strong>：将全套后端子系统部署于受控 HTTPS 反向代理内网侧，仅按最小暴露原则对外开放运营门户、必要业务应用及受保护的 MCP 服务端点。</li>
  <li><strong>配置持久化数据备份与访问控制</strong>：为各子系统 SQLite 数据存储目录及 MCP 审计日志文件建立定时离线备份策略与操作系统级最小权限访问控制。</li>
  <li><strong>执行发布前自动化质量门禁</strong>：正式上线前须完整执行 <code>scripts/verify_desensitization.py --strict</code> 零泄漏扫描及 <code>scripts/smoke_test_suite.py</code> 全链路冒烟测试并确认全部通过。</li>
  <li><strong>建立周期性账号权限复核机制</strong>：定期审计 <code>config/permissions-policy.json</code> 中的授权人员名单、系统角色等级及门店行级绑定范围。</li>
</ul>
<h2>开源许可与商业支持</h2>
<p>本项目基于 <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention/blob/main/LICENSE" target="_blank" rel="noopener">Apache License 2.0</a> 开源许可协议发布，再分发或发布衍生版本须严格保留 <code>NOTICE</code> 文件中的著作权署名。如需企业级私有化部署实施、主机厂业务定制开发或售后保客运营咨询服务，敬请致信 <a href="mailto:lance@lancloudtech.com">lance@lancloudtech.com</a>。</p>
"""


BUILDERS = {
    "index": page_index,
    "architecture": page_architecture,
    "services": page_services,
    "roles": page_roles,
    "ai-assistant": page_ai,
    "white-label": page_white_label,
    "sample-data": page_sample_data,
    "deployment": page_deployment,
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for slug, title, lead in PAGES:
        body = BUILDERS[slug]()
        (OUT / f"{slug}.html").write_text(layout(slug, title, lead, body), encoding="utf-8")
        print(f"wrote website/docs/{slug}.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
