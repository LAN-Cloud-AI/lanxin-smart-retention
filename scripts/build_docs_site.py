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
    ("index", "快速开始", "5 分钟在本机跑起完整演示环境"),
    ("architecture", "产品架构", "四层架构与模块间数据流"),
    ("services", "子系统与端口", "12 个子系统、2 张地图与共享包"),
    ("roles", "角色与权限", "五级角色与 39 项 AI 工具授权矩阵"),
    ("ai-assistant", "AI 助理接入与沙盒", "兰芯保客 MCP 接入方式与权限模拟器"),
    ("white-label", "品牌白标", "单文件切换主机厂品牌"),
    ("sample-data", "样板数据", "云驰汽车样板数据集说明与重建"),
    ("deployment", "生产部署与安全", "统一登录、飞书、DMS 对接与安全清单"),
]

ROLE_LABEL = {
    "user": "普通用户",
    "store": "门店",
    "supervisor": "区域督导",
    "readonly_admin": "只读管理员",
    "admin": "超级管理员",
}

TOOL_DESC = {
    "whoami": "返回当前调用者身份、角色与可访问系统",
    "list_stores": "门店清单（门店角色仅返回本店）",
    "get_store": "单店详情与联系人",
    "list_supervisors": "区域督导清单",
    "hub_list_announcements": "门户公告列表",
    "hub_get_announcement": "公告详情",
    "hub_list_access_requests": "权限申请列表（按角色过滤）",
    "report_snapshots": "区域报表历史快照",
    "report_summary": "全国 / 大区 / 门店指标汇总",
    "report_exemptions": "考核豁免申请与审批记录",
    "report_detail": "指标明细（单车 / 单客）",
    "nss_status": "交付问卷提醒运行状态与命中统计",
    "nss_sent_log": "问卷提醒发送日志",
    "nss_weekly_reports": "满意度周报列表",
    "vip_customers": "VIP 客户与保养任务明细",
    "vip_status": "VIP 提醒运行状态与汇总",
    "vip_recipients": "VIP 提醒接收人配置",
    "get_store_profile": "门店画像（车辆、车主与服务群规模）",
    "get_vehicle_profile": "单车档案",
    "get_owner_profile": "车主档案",
    "list_user_cohorts": "用户分群列表",
    "list_store_mappings": "门店映射关系",
    "accident_summary": "事故车超期汇总与完工率",
    "accident_orders": "事故车在修工单明细",
    "cleaner_summary": "企业微信服务群覆盖与超时汇总",
    "cleaner_groups": "服务群明细",
    "lanclaw_overview": "通知中心触达统计",
    "lanclaw_logs": "通知与待办发送日志",
    "dms_sync_status": "DMS 数据同步状态",
    "admin_publish_announcement": "发布门户公告",
    "admin_recall_announcement": "撤回门户公告",
    "admin_review_access_request": "审批权限申请",
    "admin_update_account_permissions": "调整账号权限",
    "admin_review_report_exemption": "审批考核豁免",
    "admin_update_store_contact": "更新门店联系人",
    "admin_set_store_mapping": "设置门店映射",
    "admin_create_cohort": "创建用户分群",
    "admin_assign_wecom_group": "指定服务群归属门店",
    "admin_send_lanclaw_message": "通过通知中心发送消息",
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
          <button type="button" data-theme-option="light" aria-pressed="false" title="白天" aria-label="白天"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="3"/><path d="M8 1v1M8 14v1M1 8h1M14 8h1M3 3l.75.75M12.25 12.25 13 13M13 3l-.75.75M3.75 12.25 3 13"/></svg></button>
          <button type="button" data-theme-option="dark" aria-pressed="false" title="黑夜" aria-label="黑夜"><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13.5 9.5A5.75 5.75 0 0 1 6.5 2.5a5.75 5.75 0 1 0 7 7Z"/></svg></button>
        </div>"""


def code(text: str, lang: str = "") -> str:
    return f'<pre><code>{html.escape(text.strip())}</code></pre>'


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
        prev_html = f'<a class="prev" href="{href}"><small>上一篇</small>{t}</a>'
    if idx < len(PAGES) - 1:
        s, t, _ = PAGES[idx + 1]
        next_html = f'<a class="next" href="./{s}.html"><small>下一篇</small>{t}</a>'
    page_title = f"{title} · 兰芯智能保客文档中心" if slug != "index" else "兰芯智能保客文档中心 · 快速开始"
    return f"""<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{page_title} | 兰芯云朵</title>
  <meta name="description" content="兰芯智能保客技术文档：{html.escape(lead)}">
  <link rel="icon" href="../assets/logo/lan-mark-bright.svg" type="image/svg+xml">
  <link rel="apple-touch-icon" href="../assets/logo/icon-180.png">
  <script src="../theme.js"></script>
  <link rel="stylesheet" href="../styles.css">
  <link rel="stylesheet" href="./docs.css">
</head>
<body>
  <a class="skip-link" href="#doc">跳到正文</a>
  <header class="site-header">
    <div class="container header-inner" style="max-width:1280px">
      <a class="brand" href="../" aria-label="兰芯智能保客 · 兰芯云朵">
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
        <button type="button" class="menu-toggle" id="menuToggle" aria-controls="primaryNav" aria-expanded="false" aria-label="菜单"><span></span><span></span></button>
      </div>
    </div>
  </header>

  <div class="docs-shell">
    <aside class="docs-side" aria-label="文档目录">
      <p class="side-title">文档目录</p>
      <nav>
        {"".join(side)}
      </nav>
      <div class="side-foot">
        <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention" target="_blank" rel="noopener">GitHub 仓库</a>
        <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention/issues" target="_blank" rel="noopener">问题反馈</a>
        <a href="mailto:lance@lancloudtech.com">lance@lancloudtech.com</a>
      </div>
    </aside>
    <main class="docs-main" id="doc">
      <article class="doc">
        <div class="crumb">文档中心 / {title}</div>
        <h1>{title}</h1>
        <p class="lead">{lead}</p>
        {body}
        <nav class="pager" aria-label="翻页">{prev_html}{next_html}</nav>
      </article>
    </main>
  </div>

  <footer class="site-footer">
    <div class="container" style="max-width:1280px">
      <div class="footer-legal" style="padding-top:0">
        <div><p>四川兰芯云朵智能科技有限公司 · Apache-2.0 开源协议</p></div>
        <div class="footer-reg"><a href="https://beian.miit.gov.cn/" target="_blank" rel="noopener">蜀ICP备2026002396号</a><a href="https://lancloudtech.com" target="_blank" rel="noopener">兰芯云朵官网</a><span>© 2026 LAN Cloud AI</span></div>
      </div>
    </div>
  </footer>
  <script src="./docs.js"></script>
</body>
</html>
"""


# ---------------------------------------------------------------- pages
def page_index() -> str:
    entries = [
        ["运营门户（含五级角色切换）", f"<code>http://127.0.0.1:{PORTS['hub']}</code>", "统一入口、健康探活、公告与权限中心"],
        ["项目官网本地预览", f"<code>http://127.0.0.1:{PORTS['website']}</code>", "商务官网与本文档中心"],
        ["兰芯保客 MCP 接入指南", f"<code>http://127.0.0.1:{PORTS['mcp']}/docs</code>", "39 项工具目录与演示令牌签发"],
        ["区域报表与豁免审批", f"<code>http://127.0.0.1:{PORTS['report']}</code>", "30 天指标快照、明细与豁免审批"],
        ["兰芯联络人", f"<code>http://127.0.0.1:{PORTS['contacts']}</code>", "门店、督导与经理主数据"],
        ["门店与用户分群", f"<code>http://127.0.0.1:{PORTS['groups']}</code>", "车辆、车主档案与服务群归属"],
        ["LanClaw 云爪通知中心", f"<code>http://127.0.0.1:{PORTS['lanclaw']}</code>", "交互卡片、待办闭环与触达统计"],
        ["DMS 数据同步中台", f"<code>http://127.0.0.1:{PORTS['dms_sync']}</code>", "标准化数据集目录与同步控制台"],
        ["事故车超期提醒", f"<code>http://127.0.0.1:{PORTS['accident']}</code>", "7 / 10 / 14 天超期预警"],
        ["VIP 保养提醒", f"<code>http://127.0.0.1:{PORTS['vip']}</code>", "VIP 保养任务与督导卡片闭环"],
        ["NSS 问卷提醒", f"<code>http://127.0.0.1:{PORTS['nss']}</code>", "交付第 89 天提醒与周报"],
        ["企业微信管理与超时评分", f"<code>http://127.0.0.1:{PORTS['wecom']}</code>", "服务群覆盖与门店响应评分"],
        ["全国一二网网点地图", f"<code>http://127.0.0.1:{PORTS['store_map']}</code>", "210 个服务网点分布"],
        ["TOP 30 城客户热力图", f"<code>http://127.0.0.1:{PORTS['heatmap']}</code>", "重点城市区县级客户热力"],
    ]
    personas = [
        ["超级管理员", "<code>admin</code>", "林致远", "全平台读写、审批与权限管理；AI 工具 39 / 39"],
        ["只读管理员", "<code>readonly_admin</code>", "苏清河", "全平台全国明细只读；AI 工具 29 / 39"],
        ["区域督导", "<code>supervisor</code>", "周明哲", "华东区业务协同；AI 侧只读；AI 工具 26 / 39"],
        ["门店", "<code>store</code>", "陈思远", "仅本店 <code>YC-SH01</code>；AI 工具 21 / 39"],
        ["普通用户", "<code>user</code>", "赵语桐", "汇总看板与通讯录，明细自动隐藏；AI 工具 15 / 39"],
    ]
    return f"""
<div class="callout"><b>在线体验（无需安装）：</b>可直接访问云端演示门户 <a href="https://demo-retention.lancloudtech.com/" target="_blank" rel="noopener">demo-retention.lancloudtech.com</a>（部署在 Cloudflare Containers，闲置 5 分钟自动休眠，首次唤醒约 30 秒，右上角支持 5 级角色一键切换并跨子域同步）。</div>
<div class="callout"><b>本地演示模式零外部依赖：</b>无需统一登录服务、飞书应用或 DMS 账号，全部数据为确定性合成的「云驰汽车」样板数据。</div>
<h2>环境要求</h2>
<ul>
  <li>macOS / Linux，Python 3.10 及以上（推荐 3.12）</li>
  <li>约 300 MB 磁盘空间（虚拟环境与样板数据）</li>
  <li>本机 {len(entries)} 个端口可用：{", ".join(f"<code>{p}</code>" for p in sorted(set(PORTS.values())))}</li>
</ul>
<h2>三步启动</h2>
{code('''git clone https://github.com/LAN-Cloud-AI/lanxin-smart-retention.git
cd lanxin-smart-retention
./start_demo.sh''')}
<p>首次启动会自动创建 <code>.venv</code>、安装依赖，并在约 2 秒内生成全部样板数据（<code>scripts/seed_oem_demo.py --if-missing</code>）。运行日志位于 <code>.runtime/logs/</code>。</p>
<h2>访问入口</h2>
{table(["模块", "本地地址", "说明"], entries)}
<h2>五个演示身份</h2>
<p>在任意控制台右上角的身份菜单中可免密切换，切换同时作用于网页端与 AI 助理演示令牌（<code>/demo/token</code>）。</p>
{table(["角色", "标识", "演示姓名", "权限范围"], personas)}
<h2>停止与重置</h2>
{code('''# 停止全部演示服务
./stop_demo.sh

# 强制重新生成全部样板数据（固定随机种子，结果可复现）
.venv/bin/python scripts/seed_oem_demo.py --seed 2026''')}
<h2>质量门禁与测试</h2>
{code('''# 品牌残留、密钥与界面规范门禁
.venv/bin/python scripts/verify_desensitization.py --strict

# 官网商务口径门禁（官网不得出现技术术语）
.venv/bin/python scripts/verify_website_copy.py

# 单元测试
.venv/bin/pytest -q packages/lanxin-auth/tests services/mcp/tests

# 启动后执行全量冒烟：端点探活 + 五级 AI 权限 + 通知闭环
./start_demo.sh && .venv/bin/python scripts/smoke_test_suite.py''')}
<h2>继续阅读</h2>
<div class="card-grid">
  <a href="./architecture.html"><b>产品架构</b><span>四层架构交互蓝图与数据流</span></a>
  <a href="./ai-assistant.html"><b>AI 助理接入与沙盒</b><span>在 Claude / Cursor 中接入兰芯保客 MCP</span></a>
  <a href="./white-label.html"><b>品牌白标</b><span>一个配置文件切换主机厂品牌</span></a>
  <a href="./deployment.html"><b>生产部署与安全</b><span>统一登录、飞书与 DMS 对接</span></a>
</div>
"""


def page_architecture() -> str:
    return """
<p>兰芯智能保客由四层组成：底座层提供统一身份与品牌配置；中台层沉淀主数据、分群、DMS 数据与统一通知；应用层承载五大保客场景与两张空间地图；入口层面向人（运营门户）与 AI（兰芯保客 MCP）。所有子系统共享同一份主数据、同一套权限策略与同一个通知网关。</p>
<h2>交互式架构蓝图</h2>
<p>点击任意模块，查看职责、端口与上下游联动（绿色高亮）。</p>
<div class="arch-layout">
  <div class="arch-layers">
    <div class="arch-layer">
      <div class="layer-label"><span>第 4 层 · 统一入口与 AI 助理</span><span>Portal / MCP</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="hub"><strong>运营门户</strong><span>:9004 · Hub</span></button>
        <button type="button" class="arch-node" data-node="mcp"><strong>兰芯保客 MCP</strong><span>:9014 · 39 Tools</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 3 层 · 五大保客场景与空间地图</span><span>Apps &amp; Maps</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="report"><strong>区域报表与豁免</strong><span>:9013</span></button>
        <button type="button" class="arch-node" data-node="accident"><strong>事故车超期预警</strong><span>:9000 · 7/10/14d</span></button>
        <button type="button" class="arch-node" data-node="vip"><strong>VIP 保养闭环</strong><span>:9002</span></button>
        <button type="button" class="arch-node" data-node="nss"><strong>NSS 90 天满意度</strong><span>:9005 · Day-89</span></button>
        <button type="button" class="arch-node" data-node="wecom"><strong>企微群与超时评分</strong><span>:5001</span></button>
        <button type="button" class="arch-node" data-node="maps"><strong>网点地图与热力图</strong><span>:9018 / :9019</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 2 层 · 主数据、分群与协同中台</span><span>Core Platform</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="contacts"><strong>兰芯联络人</strong><span>:9015 · Master Data</span></button>
        <button type="button" class="arch-node" data-node="groups"><strong>门店与用户分群</strong><span>:9016</span></button>
        <button type="button" class="arch-node" data-node="dms"><strong>DMS 数据同步中台</strong><span>:9003 · Connector</span></button>
        <button type="button" class="arch-node" data-node="lanclaw"><strong>LanClaw 云爪通知中心</strong><span>:9017 · IM Gateway</span></button>
      </div>
    </div>
    <div class="arch-layer">
      <div class="layer-label"><span>第 1 层 · 统一身份与品牌底座</span><span>Foundation</span></div>
      <div class="node-row">
        <button type="button" class="arch-node" data-node="auth"><strong>lanxin-auth 五级权限</strong><span>OIDC + Demo Switcher</span></button>
        <button type="button" class="arch-node" data-node="brand"><strong>oem_brand.json 白标</strong><span>BoardUI Design System</span></button>
      </div>
    </div>
  </div>
  <aside class="arch-detail" aria-live="polite">
    <div class="arch-detail-head"><h3 id="archDetailTitle">兰芯保客 MCP</h3><span class="port-pill" id="archDetailPort">:9014</span></div>
    <p class="detail-desc" id="archDetailDesc"></p>
    <ul class="detail-list" id="archDetailBullets"></ul>
    <div class="detail-sub">上下游联动模块</div>
    <div class="pipe-tags" id="archDetailLinks"></div>
  </aside>
</div>
<h2>核心数据流</h2>
<ol>
  <li><strong>主数据下发</strong>：兰芯联络人与门店分群在每次写操作后原子导出 <code>store_directory.json</code> / <code>store_groups.json</code>，各业务系统按需读取，保证全系统口径一致。</li>
  <li><strong>业务数据采集</strong>：DMS 数据同步中台通过可插拔 Connector 拉取工单、保养任务与报表源表，标准化后写入 <code>reportdb.sqlite3</code> 与 <code>data/dms_hub/</code>。</li>
  <li><strong>规则触发</strong>：事故车、VIP、NSS、企微等应用按定时策略计算命中名单，并调用 LanClaw 发送交互卡片与待办。</li>
  <li><strong>闭环回写</strong>：一线在卡片上确认后，LanClaw 回调业务系统更新状态，并汇总每日触达与闭环统计。</li>
  <li><strong>AI 查询</strong>：兰芯保客 MCP 以调用者本人身份读取上述数据源，按五级角色过滤结果并写入审计日志。</li>
</ol>
<h2>目录结构</h2>
""" + code("""
lanxin-smart-retention/
├── config/                 # oem_brand.json 品牌白标、permissions-policy.json 权限策略
├── packages/
│   ├── lanxin-auth/        # 统一身份与五级权限（含演示身份切换）
│   ├── lanxin-brand/       # 品牌配置读取
│   └── design-system/      # BoardUI 设计系统与品牌资源（sync.sh 同步到各子系统）
├── services/               # 中台：hub / contacts / groups / lanclaw / dms-sync / mcp
├── apps/                   # 保客场景：accident / vip / nss / wecom
├── maps/                   # 空间地图：store-map / top30-heatmap
├── scripts/                # 样板数据、白标同步、门禁与冒烟测试、文档生成
└── website/                # 商务官网与文档中心（GitHub Pages）
""")


def page_services() -> str:
    rows = [
        ["运营门户", "<code>services/hub</code>", PORTS["hub"], "Flask", "统一入口、公告、权限申请与审批、端口健康探活"],
        ["兰芯联络人", "<code>services/contacts</code>", PORTS["contacts"], "Flask", "门店、督导、经理主数据；退网交接；变更审计"],
        ["门店与用户分群", "<code>services/groups</code>", PORTS["groups"], "Flask", "车辆 / 车主档案、服务群归属、自定义分群"],
        ["LanClaw 云爪通知中心", "<code>services/lanclaw</code>", PORTS["lanclaw"], "Flask", "飞书卡片、群通知、待办统一网关与触达统计"],
        ["DMS 数据同步中台", "<code>services/dms-sync</code>", PORTS["dms_sync"], "Flask", "DMS 数据采集、标准化与目录发布"],
        ["区域报表与豁免", "<code>services/dms-sync/reportdb</code>", PORTS["report"], "Flask", "11 张源表联动计算、豁免提报与审批"],
        ["兰芯保客 MCP", "<code>services/mcp</code>", PORTS["mcp"], "Starlette / MCP", "39 项工具、OAuth 2.0 资源服务器、审计"],
        ["事故车超期提醒", "<code>apps/accident</code>", PORTS["accident"], "Flask", "7 / 10 / 14 天分级预警与完工率"],
        ["VIP 保养提醒", "<code>apps/vip</code>", PORTS["vip"], "Flask", "VIP 名单匹配、督导卡片、闭环回写"],
        ["NSS 问卷提醒", "<code>apps/nss</code>", PORTS["nss"], "Flask", "交付第 89 天提醒、NPS 追踪、周报"],
        ["企业微信管理", "<code>apps/wecom</code>", PORTS["wecom"], "Flask", "服务群覆盖、超时提醒、门店评分"],
        ["一二网网点地图", "<code>maps/store-map</code>", PORTS["store_map"], "静态站点", "210 个服务网点空间分布"],
        ["TOP 30 城热力图", "<code>maps/top30-heatmap</code>", PORTS["heatmap"], "静态站点", "区县级客户热力"],
        ["官网与文档", "<code>website</code>", PORTS["website"], "静态站点", "商务官网与文档中心"],
    ]
    rows = [[r[0], r[1], f"<code>{r[2]}</code>", r[3], r[4]] for r in rows]
    return f"""
<p>端口统一定义在 <code>config/oem_brand.json</code> 的 <code>ports</code> 字段，由 <code>start_demo.sh</code> 读取并启动。</p>
<h2>子系统一览</h2>
{table(["子系统", "目录", "端口", "技术栈", "职责"], rows)}
<h2>共享包</h2>
{table(["包", "目录", "说明"], [
    ["lanxin-auth", "<code>packages/lanxin-auth</code>", "统一登录（Casdoor OIDC / 飞书验证码）、五级角色、演示身份切换、服务令牌"],
    ["lanxin-brand", "<code>packages/lanxin-brand</code>", "读取 <code>oem_brand.json</code>，向模板注入平台与主机厂品牌"],
    ["design-system", "<code>packages/design-system</code>", "BoardUI 样式、图标与品牌资源；<code>sync.sh</code> 同步到全部子系统"],
])}
<h2>健康检查</h2>
{code('''# 所有 Flask 子系统均响应根路径；MCP 提供独立健康检查
curl -s http://127.0.0.1:9014/healthz
.venv/bin/python scripts/smoke_test_suite.py''')}
<div class="callout"><b>设计系统同步：</b>修改 <code>packages/design-system</code> 后执行 <code>bash packages/design-system/sync.sh</code>，脚本会同步样式、图标与品牌资源到所有子系统；<code>verify_desensitization.py</code> 会校验所有品牌图片与标准资源逐字节一致。</div>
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
<p>网页端与 AI 助理共用同一套角色体系与权限策略（<code>config/permissions-policy.json</code>）：<strong>你在网页上是什么角色，AI 助理就是什么权限</strong>。权限变更无需重新登录，跨系统即时生效。</p>
<h2>五级角色</h2>
{table(["角色", "标识", "网页端范围", "AI 助理", "可见工具（演示身份）"], [
    ["超级管理员", "<code>admin</code>", "全部系统读写、审批、权限管理", "唯一可调用写工具的角色", "<b>39</b> / 39"],
    ["只读管理员", "<code>readonly_admin</code>", "全部系统全国明细只读", "全局只读", "<b>29</b> / 39"],
    ["区域督导", "<code>supervisor</code>", "授权系统的全国明细只读，辖区协同", "只读", "<b>26</b> / 39"],
    ["门店", "<code>store</code>", "仅绑定门店（<code>store_codes</code> 行级锁定）", "只读，结果自动过滤为本店", "<b>21</b> / 39"],
    ["普通用户", "<code>user</code>", "汇总看板与通讯录，单车单客信息隐藏", "仅汇总类工具", "<b>15</b> / 39"],
])}
<h2>授权规则</h2>
<ul>
  <li><strong>写操作铁律</strong>：{n_write} 个写工具仅对全局超级管理员可见且可调用，其余角色在工具发现阶段即不可见，调用一律拒绝。</li>
  <li><strong>系统授权</strong>：工具按所属系统校验调用者是否拥有该系统访问权，再比较该系统内的有效角色。</li>
  <li><strong>门店行级锁定</strong>：门店角色的查询结果按 <code>store_codes</code> 过滤，其他门店数据不可见。</li>
  <li><strong>信息隐藏</strong>：非完整明细角色返回的姓名、车架号等字段自动打码（<code>masking.py</code>）。</li>
  <li><strong>审计</strong>：每次调用写入 <code>services/mcp/data/mcp_audit.jsonl</code>（文件权限 0600），记录身份、工具、结果与行数。</li>
</ul>
<h2>工具目录（{len(TOOL_POLICIES)} 项）</h2>
<p>「最低角色」指在拥有对应系统访问权的前提下，可调用该工具所需的最低角色。</p>
{table(["工具", "所属系统", "最低角色", "类型", "说明"], rows)}
"""


def page_ai() -> str:
    mcp = f"http://127.0.0.1:{PORTS['mcp']}"
    claude_cfg = {
        "mcpServers": {
            "lanxin-retention": {
                "type": "http",
                "url": f"{mcp}/mcp",
                "headers": {"Authorization": "Bearer <从 /demo/token 获取的演示令牌>"},
            }
        }
    }
    return f"""
<p>兰芯保客 MCP 是一个符合 Model Context Protocol 的 Streamable HTTP 服务，同时作为 OAuth 2.0 受保护资源（RFC 9728）。AI 客户端以<strong>调用者本人身份</strong>访问业务数据，权限与网页端完全一致。</p>
<h2>端点</h2>
{table(["端点", "说明"], [
    [f"<code>{mcp}/mcp</code>", "MCP 主端点（Streamable HTTP）"],
    [f"<code>{mcp}/docs</code>", "交互式接入指南：工具目录、角色说明"],
    [f"<code>{mcp}/demo/token</code>", "演示模式下按五个演示身份签发令牌（<code>LANXIN_MCP_DEMO_TOKENS=1</code>）"],
    [f"<code>{mcp}/.well-known/oauth-protected-resource</code>", "受保护资源元数据，供客户端发现授权服务器"],
    [f"<code>{mcp}/healthz</code>", "健康检查"],
])}
<h2>接入步骤（演示模式）</h2>
<ol>
  <li>执行 <code>./start_demo.sh</code> 启动全部服务。</li>
  <li>打开 <code>{mcp}/docs</code>，选择一个演示身份并复制令牌。</li>
  <li>在 AI 客户端中添加如下配置（Claude Desktop / Claude Code / Cursor 等支持远程 MCP 的客户端）：</li>
</ol>
{code(json.dumps(claude_cfg, ensure_ascii=False, indent=2))}
<p>也可以使用命令行直接验证：</p>
{code(f'''TOKEN=$(curl -s "{mcp}/demo/token?role=store" | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s -X POST {mcp}/mcp \\
  -H "Authorization: Bearer $TOKEN" \\
  -H "Content-Type: application/json" \\
  -H "Accept: application/json, text/event-stream" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"initialize","params":{{"protocolVersion":"2025-06-18","capabilities":{{}},"clientInfo":{{"name":"curl","version":"1"}}}}}}\'''')}
<div class="callout warn"><b>生产环境：</b>关闭演示令牌（<code>LANXIN_MCP_DEMO_TOKENS=0</code>），由统一登录服务（如 Casdoor）签发 OAuth 2.0 访问令牌，并配置 <code>LANXIN_MCP_ISSUER</code> 与 <code>LANXIN_MCP_RESOURCE_URL</code>。详见 <a href="./deployment.html">生产部署与安全</a>。</div>
<h2>权限沙盒模拟器</h2>
<p>切换身份并选择一条指令，查看不同角色下 AI 助理可见的工具数、返回结果与审计记录。数据为云驰汽车样板数据。</p>
<div class="mcp-grid">
  <div class="mcp-controls">
    <div>
      <div class="ctrl-title">第 1 步 · 选择登录身份</div>
      <div class="persona-list">
        <button type="button" class="persona-btn active" data-persona="admin"><div><strong>林致远 · 超级管理员</strong><small>全平台读写，唯一可写角色</small></div><span class="tool-count-badge">39</span></button>
        <button type="button" class="persona-btn" data-persona="readonly_admin"><div><strong>苏清河 · 只读管理员</strong><small>全国明细只读</small></div><span class="tool-count-badge">29</span></button>
        <button type="button" class="persona-btn" data-persona="supervisor"><div><strong>周明哲 · 华东区督导</strong><small>授权系统明细只读</small></div><span class="tool-count-badge">26</span></button>
        <button type="button" class="persona-btn" data-persona="store"><div><strong>陈思远 · 上海浦东店经理</strong><small>行级锁定 YC-SH01</small></div><span class="tool-count-badge">21</span></button>
        <button type="button" class="persona-btn" data-persona="user"><div><strong>赵语桐 · 售后运营专员</strong><small>仅汇总，明细隐藏</small></div><span class="tool-count-badge">15</span></button>
      </div>
    </div>
    <div>
      <div class="ctrl-title">第 2 步 · 向 AI 助理下达指令</div>
      <div class="prompt-list">
        <button type="button" class="prompt-btn active" data-prompt="accident">“查询当前在修超期 10 天以上的事故车明细”</button>
        <button type="button" class="prompt-btn" data-prompt="vip">“查询上海浦东店待跟进的 S/A 级 VIP 保养客户”</button>
        <button type="button" class="prompt-btn" data-prompt="write">“向全员发布一条冬季保客公告”（写操作）</button>
      </div>
    </div>
  </div>
  <div class="mcp-output">
    <div class="mcp-out-bar"><strong id="mcpRoleLabel">林致远 · 超级管理员 · 可见工具 39 / 39</strong><div class="mcp-badges" id="mcpBadges"></div></div>
    <pre class="mcp-json" id="mcpJsonOut"></pre>
    <div class="mcp-audit" id="mcpAuditOut"></div>
  </div>
</div>
<h2>资源</h2>
<ul>
  <li><code>lanxin://stores</code>：门店目录（按角色过滤）</li>
  <li><code>lanxin://reports/latest-summary</code>：最新区域报表汇总</li>
</ul>
"""


def page_white_label() -> str:
    oem = BRAND["oem"]
    fields = [
        ["<code>brand_zh</code> / <code>brand_en</code>", "主机厂中英文名称", f"{oem['brand_zh']} / {oem['brand_en']}"],
        ["<code>short_prefix</code>", "门店名称前缀", oem["short_prefix"]],
        ["<code>vin_wmi</code>", "样板车架号前 3 位（世界制造商识别码）", oem["vin_wmi"]],
        ["<code>store_code_prefix</code>", "门店编码前缀", oem["store_code_prefix"]],
        ["<code>vehicle_series</code>", "车系清单", " / ".join(oem["vehicle_series"])],
        ["<code>nss_eligible_series</code>", "参与交付满意度调研的车系", " / ".join(oem["nss_eligible_series"])],
        ["<code>wecom_default_keyword</code>", "企业微信服务群默认关键字", oem["wecom_default_keyword"]],
        ["<code>wecom_bot_name</code>", "企业微信机器人名称", oem["wecom_bot_name"]],
    ]
    return f"""
<p>平台署名（兰芯云朵）与示范主机厂（默认「云驰汽车」）完全解耦。售前演示或客户落地时，只需修改 <code>config/oem_brand.json</code> 即可统一切换全部子系统与地图中的主机厂信息。</p>
<h2>配置字段（<code>oem</code>）</h2>
{table(["字段", "含义", "当前值"], fields)}
<p><code>vendor</code> 与 <code>suite</code> 字段分别定义平台署名与各子系统名称，<code>ports</code> 定义服务端口。</p>
<h2>切换步骤</h2>
{code('''# 1. 编辑 config/oem_brand.json 的 oem 字段
# 2. 同步品牌文案到各子系统并重新生成样板数据
.venv/bin/python scripts/rebrand_sync.py
.venv/bin/python scripts/seed_oem_demo.py --seed 2026
# 3. 重启演示环境
./stop_demo.sh && ./start_demo.sh''')}
<h2>预览</h2>
<p>选择一个预设，查看配置与门户呈现的变化。</p>
<div class="wl-grid">
  <div class="wl-card">
    <div class="wl-pills">
      <button type="button" class="wl-btn active" data-wl="yunchi">云驰汽车（默认样板）</button>
      <button type="button" class="wl-btn" data-wl="xinglan">星澜汽车</button>
      <button type="button" class="wl-btn" data-wl="jiyao">极曜汽车</button>
    </div>
    <div class="wl-preview-bar">
      <div style="display:flex;align-items:center;gap:10px"><span class="brand-mark" style="width:48px;height:18px"><img class="mark-light" src="../assets/logo/lan-mark-bright.svg" alt="兰芯云朵" width="48" height="18"><img class="mark-dark" src="../assets/logo/lan-mark-black.svg" alt="兰芯云朵" width="48" height="18"></span><strong id="wlPreviewBrand">云驰汽车 · 售后保客运营门户</strong></div>
      <span class="tag tag-blue">兰芯云朵出品</span>
    </div>
    <div class="wl-kv"><span>标杆样板门店</span><strong id="wlPreviewStore">云驰上海浦东旗舰服务中心 (YC-SH01)</strong></div>
    <div class="wl-kv"><span>车系</span><strong id="wlPreviewSeries">全新YC-7 / YC-9 / YC-9L / YC-X5</strong></div>
  </div>
  <pre class="wl-json" id="wlJsonCode"></pre>
</div>
<h2>品牌资源</h2>
<p>平台 logo 与图标位于 <code>packages/design-system/brand/</code>，由 <code>scripts/build_brand_assets.py</code> 生成，<code>sync.sh</code> 分发。如需替换为客户 logo，请替换该目录资源后重新同步；门禁脚本会校验所有副本一致。</p>
<div class="callout"><b>署名要求：</b>依据 Apache-2.0 第 4(d) 条，再分发或衍生版本须保留 <code>NOTICE</code> 文件中的「兰芯云朵 · LAN Cloud AI」署名。</div>
"""


def page_sample_data() -> str:
    inv = [
        ["组织与网点", "6 大区 · 30 城 · 120 家在营一网（18 直营旗舰 + 102 授权）+ 8 家退网 + 90 家二网，共 210 个地图点位", "<code>services/contacts/data</code>、<code>maps/*/data</code>"],
        ["人员", "24 位大区督导 · 268 位门店经理 · 5 个演示身份", "<code>services/contacts/data/contacts.sqlite3</code>"],
        ["车辆与车主", "18,000 辆样板车（车架号前缀 <code>LYC</code>）· 16,500 位车主", "<code>services/groups/data/groups.sqlite3</code>"],
        ["区域报表", "连续 30 天日报快照 · 86 条豁免申请与审批", "<code>services/dms-sync/data/reportdb.sqlite3</code>"],
        ["事故车", "430 条事故工单（含 68 台在修）", "<code>apps/accident/data</code>"],
        ["VIP", "620 位 VIP · 185 条保养任务", "<code>apps/vip/data</code>"],
        ["NSS", "1,560 台回访车辆 · 960 条 NPS 评分 · 4 期周报", "<code>apps/nss/data</code>"],
        ["企业微信", "4,260 个服务群 · 3,150 条超时事件", "<code>apps/wecom/timeout.db</code>、<code>data.json</code>"],
        ["通知中心", "5,280+ 条通知与待办日志", "<code>services/lanclaw/data/lanclaw.sqlite3</code>"],
        ["AI 审计", "320 条调用审计记录", "<code>services/mcp/data/mcp_audit.jsonl</code>"],
    ]
    return f"""
<p>所有样板数据由 <code>scripts/seed_oem_demo.py</code> 以固定随机种子确定性生成，约 2 秒完成，跨系统主键（门店编码、车架号、督导）严格对齐。数据为合成数据，不含任何真实个人信息或企业经营数据。</p>
<h2>数据清单</h2>
{table(["数据域", "规模", "位置"], inv)}
<h2>生成与重建</h2>
{code('''# 仅在缺失时生成（start_demo.sh 默认行为）
.venv/bin/python scripts/seed_oem_demo.py --if-missing

# 强制全量重建（相同种子结果完全一致）
.venv/bin/python scripts/seed_oem_demo.py --seed 2026''')}
<div class="callout"><b>仓库体积：</b>两个超过 10 MB 的数据库（<code>groups.sqlite3</code>、<code>reportdb.sqlite3</code>）不纳入版本库，克隆后首次启动自动生成。</div>
<h2>数据约定</h2>
<ul>
  <li>门店编码格式 <code>YC-城市缩写序号</code>，如 <code>YC-SH01</code>；前缀来自 <code>store_code_prefix</code>。</li>
  <li>车架号以 <code>vin_wmi</code> 开头（默认 <code>LYC</code>），第 4 位表示车系。</li>
  <li>报表备件编码在计算时去除连字符（<code>YC-SP-1001</code> 匹配为 <code>YCSP1001</code>）。</li>
  <li>演示日期锚定在 2026-12-31，30 天快照向前滚动。</li>
</ul>
"""


def page_deployment() -> str:
    return f"""
<p>演示模式适合售前与评估。正式落地时，需要接入企业统一登录、飞书应用与 DMS 数据源，并关闭全部演示开关。</p>
<h2>1. 统一登录与权限</h2>
{table(["变量", "说明"], [
    ["<code>LANXIN_AUTH</code>", "<code>on</code>（强制登录）/ <code>audit</code>（仅记录）/ <code>off</code> / <code>demo</code>（演示身份切换，生产禁用）"],
    ["<code>LANXIN_AUTH_LOGIN_MODE</code>", "<code>casdoor</code>（OIDC）或 <code>feishu_otp</code>（飞书验证码）"],
    ["<code>LANXIN_AUTH_ISSUER</code> / <code>LANXIN_AUTH_CLIENT_ID</code> / <code>LANXIN_AUTH_CLIENT_SECRET</code>", "OIDC 颁发者与客户端凭据"],
    ["<code>LANXIN_AUTH_BASE_URL</code>", "各子系统对外访问地址，用于回调"],
    ["<code>LANXIN_AUTH_SESSION_SECRET</code> / <code>LANXIN_AUTH_SSO_SECRET</code>", "会话与跨系统单点登录签名密钥（≥32 字节随机值）"],
    ["<code>LANXIN_AUTH_COOKIE_DOMAIN</code>", "跨子域共享登录态的 Cookie 域"],
    ["<code>LANXIN_AUTH_POLICY_FILE</code>", "权限策略文件，默认 <code>config/permissions-policy.json</code>"],
    ["<code>LANXIN_AUTH_SERVICE_TOKENS</code>", "系统间调用令牌，格式 <code>name:role:token</code>（token ≥20 字符）"],
])}
<h2>2. 通知中心（飞书）</h2>
{table(["变量", "说明"], [
    ["<code>LANCLAW_SANDBOX</code>", "设为 <code>0</code> 使用真实飞书发送（演示模式为 <code>1</code>，本地模拟发送与回调）"],
    ["<code>LANCLAW_FEISHU_APP_ID</code> / <code>LANCLAW_FEISHU_APP_SECRET</code>", "飞书自建应用凭据（需开通消息、卡片与任务权限）"],
    ["<code>FEISHU_TODO_ENABLED</code>", "是否同步创建飞书待办"],
    ["<code>LANXIN_LANCLAW_TOKEN</code>", "业务系统调用通知中心的服务令牌"],
])}
<h2>3. DMS 数据源</h2>
<p>DMS 数据同步中台通过 Connector 抽象接入主机厂 DMS。演示版内置本地样板同步流水线；生产环境可实现接口导出、数据库只读视图或浏览器自动导出三种方式之一，输出到 <code>LANXIN_DMS_DATA_DIR</code>，下游报表与提醒应用无需改动。</p>
<h2>4. AI 助理（MCP）</h2>
{table(["变量", "说明"], [
    ["<code>LANXIN_MCP_DEMO_TOKENS</code>", "生产必须为 <code>0</code>"],
    ["<code>LANXIN_MCP_ISSUER</code>", "OAuth 2.0 授权服务器地址"],
    ["<code>LANXIN_MCP_RESOURCE_URL</code>", "MCP 资源地址（对外 HTTPS）"],
    ["<code>LANXIN_MCP_ROLE_PREFIX</code>", "统一登录中的角色前缀，默认 <code>lanxin-</code>"],
    ["<code>LANXIN_MCP_AUDIT_LOG</code>", "审计日志路径（自动以 0600 权限创建）"],
])}
<h2>5. 单容器 / Cloudflare Containers 演示部署</h2>
<p>仓库根目录内置 <code>Dockerfile</code>（将全套 11 个 Python 服务、2 张静态地图与 nginx 反向代理打入单镜像并在构建期预灌样板数据），<code>deploy/cloudflare/</code> 包含 Cloudflare Worker + Durable Object Container 路由配置：</p>
{code('''# 本地验证单容器（监听 8080，通过 X-Lanxin-Host 或 Host 路由至各子系统）
docker build --platform linux/amd64 -t lanxin-retention-demo .

# 部署至 Cloudflare Containers（默认空闲 5 分钟自动休眠至 0 费用）
cd deploy/cloudflare && wrangler deploy''')}
<h2>6. 上线安全清单</h2>
<ul>
  <li>关闭 <code>LANXIN_AUTH=demo</code>、<code>LANCLAW_SANDBOX=1</code>、<code>LANXIN_MCP_DEMO_TOKENS=1</code>。</li>
  <li>替换全部演示密钥（<code>start_demo.sh</code> 中的默认 SSO 密钥仅供本地使用）。</li>
  <li>全部子系统置于 HTTPS 反向代理之后，仅暴露门户、必要业务入口与 MCP。</li>
  <li>为 SQLite 数据目录与审计日志配置备份与访问控制。</li>
  <li>执行 <code>scripts/verify_desensitization.py --strict</code> 与冒烟测试后再发布。</li>
  <li>定期复核 <code>permissions-policy.json</code> 中的账号与角色。</li>
</ul>
<h2>开源协议</h2>
<p>本项目采用 <a href="https://github.com/LAN-Cloud-AI/lanxin-smart-retention/blob/main/LICENSE" target="_blank" rel="noopener">Apache License 2.0</a>，再分发须保留 <code>NOTICE</code> 署名。企业私有化实施、定制开发与运营陪跑请联系 <a href="mailto:lance@lancloudtech.com">lance@lancloudtech.com</a>。</p>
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
