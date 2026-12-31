"""兰芯保客 MCP 接入指南页（GET /docs）与本地 Demo 模式 5 级角色令牌签发端点（GET /demo/token）。"""
from __future__ import annotations

from html import escape
import os
from pathlib import Path
import time
from typing import Any

import jwt

from .config import Settings
from .oauth_provider import derive_oauth_jwt_key
from .policy import APP_LABELS, ROLE_LABELS, TOOL_POLICIES

DEMO_MCP_ROLES: dict[str, dict[str, Any]] = {
    "admin": {
        "name": "linzhiyuan",
        "display": "林致远",
        "role": "admin",
        "role_name": "lanxin-admin",
        "scope_desc": "全平台 10 系统读写治理（含 10 个超管写工具）",
        "apps": ["hub", "report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "lanclaw"],
    },
    "readonly_admin": {
        "name": "suqinghe",
        "display": "苏清河",
        "role": "readonly_admin",
        "role_name": "lanxin-readonly-admin",
        "scope_desc": "全平台 10 系统全国明细只读，零写入",
        "apps": ["hub", "report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "lanclaw"],
    },
    "supervisor": {
        "name": "zhoumingzhe",
        "display": "周明哲",
        "role": "supervisor",
        "role_name": "lanxin-supervisor",
        "scope_desc": "授权系统全国明细只读（AI 侧严格零写入）",
        "apps": ["hub", "report", "nss", "accident", "vip", "cleaner", "contacts", "groups"],
    },
    "store": {
        "name": "chensiyuan",
        "display": "陈思远",
        "role": "store",
        "role_name": "lanxin-store",
        "scope_desc": "仅云驰上海浦东旗舰服务中心（YC-SH01）行级锁定只读",
        "apps": ["hub", "report", "nss", "accident", "vip", "cleaner", "contacts", "groups"],
    },
    "user": {
        "name": "zhaoyutong",
        "display": "赵语桐",
        "role": "user",
        "role_name": "",
        "scope_desc": "仅查看汇总与基础目录，禁查单车/单客明细",
        "apps": ["hub", "contacts", "report", "nss", "accident", "vip", "cleaner"],
    },
}


def is_demo_tokens_enabled() -> bool:
    return (
        os.environ.get("LANXIN_MCP_DEMO_TOKENS", "").strip().lower() in ("1", "true", "yes", "on")
        or os.environ.get("LANXIN_AUTH", "").strip().lower() == "demo"
    )


def mint_demo_token(cfg: Settings, role_key: str) -> dict[str, Any]:
    rk = (role_key or "admin").strip().lower()
    if rk not in DEMO_MCP_ROLES:
        rk = "admin"
    persona = DEMO_MCP_ROLES[rk]
    if not (cfg.sso_secret or "").strip():
        raise ValueError("LANXIN_AUTH_SSO_SECRET is not configured")
    now = int(time.time())
    roles: list[str] = []
    if persona["role_name"]:
        roles.append(persona["role_name"])
    for app_id in persona["apps"]:
        roles.append(f"{cfg.role_prefix}app-{app_id}")
    claims = {
        "iss": cfg.resource_origin,
        "sub": f"demo:{persona['name']}",
        "aud": [cfg.resource_url],
        "owner": cfg.org,
        "tokenType": "access-token",
        "name": persona["name"],
        "displayName": persona["display"],
        "email": f"{persona['name']}@demo.lancloudtech.com",
        "roles": roles,
        "scope": "openid profile mcp:read mcp:write" if rk == "admin" else "openid profile mcp:read",
        "iat": now,
        "nbf": now - 5,
        "exp": now + 12 * 3600,
    }
    token = jwt.encode(claims, derive_oauth_jwt_key(cfg.sso_secret), algorithm="HS256")
    return {
        "role": rk,
        "role_label": ROLE_LABELS.get(rk, rk),
        "user": persona["display"],
        "username": persona["name"],
        "scope_desc": persona["scope_desc"],
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 12 * 3600,
        "mcp_endpoint": cfg.resource_url,
    }


def render_docs_html(cfg: Settings) -> str:
    read_tools = []
    write_tools = []
    for name, spec in sorted(TOOL_POLICIES.items()):
        sys_key = str(spec.system or "authenticated")
        sys_label = APP_LABELS.get(sys_key, "全平台" if sys_key in ("any", "authenticated") else sys_key)
        row = (
            str(name),
            str(sys_label),
            str(ROLE_LABELS.get(spec.min_role, spec.min_role or "user")),
            "只读" if not spec.is_write else "管理员写操作",
        )
        if spec.is_write:
            write_tools.append(row)
        else:
            read_tools.append(row)

    def _rows_html(rows: list[tuple[str, str, str, str]]) -> str:
        out = []
        for tname, sys_lab, min_r, kind in rows:
            badge_cls = "badge-write" if "写" in kind else "badge-read"
            out.append(
                f"<tr><td><code>{escape(tname)}</code></td>"
                f"<td>{escape(sys_lab)}</td>"
                f"<td>{escape(min_r)}</td>"
                f"<td><span class='badge {badge_cls}'>{escape(kind)}</span></td></tr>"
            )
        return "".join(out)

    demo_enabled = is_demo_tokens_enabled() and bool((cfg.sso_secret or "").strip())
    demo_panel = ""
    if demo_enabled:
        btns = "".join(
            f"<button type='button' class='role-btn' data-role='{escape(k)}'>"
            f"<strong>{escape(v['display'])}</strong><span>{escape(ROLE_LABELS.get(k, k))}</span></button>"
            for k, v in DEMO_MCP_ROLES.items()
        )
        demo_panel = f"""
        <section class="card">
          <div class="card-hd"><h2>演示令牌实时签发与联调</h2><span class="pill">个人同权验证</span></div>
          <div class="role-grid" id="demoRoles">{btns}</div>
          <div class="token-box" id="tokenOut" hidden>
            <div class="token-meta" id="tokenMeta"></div>
            <pre><code id="curlCmd"></code></pre>
            <button type="button" class="btn-primary" id="copyCurl">复制验证命令</button>
          </div>
        </section>
        """

    hub_url = os.environ.get("LANXIN_HUB_URL", "http://127.0.0.1:9004")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>兰芯保客 MCP · 接入指南</title>
  <link rel="icon" href="/ds/brand/favicon.ico">
  <style>
    :root {{
      --bg:#f8fafc; --surface:#ffffff; --text:#0f172a; --muted:#475569;
      --border:#e2e8f0; --primary:#1447e6; --primary-bg:#dbeafe;
      --green:#15803d; --green-bg:#dcfce7; --orange:#c2410c; --orange-bg:#ffedd5;
    }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; font:14px/1.6 Inter,-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); }}
    :focus-visible {{ outline:2px solid var(--primary); outline-offset:2px; }}
    .topbar {{ background:var(--surface); border-bottom:1px solid var(--border); height:56px; display:flex; align-items:center; justify-content:space-between; padding:0 24px; position:sticky; top:0; z-index:10; }}
    .brand {{ display:flex; align-items:center; gap:12px; font-weight:600; font-size:15px; }}
    .brand img {{ height:28px; display:block; }}
    .topbar a {{ color:var(--primary); text-decoration:none; font-weight:500; }}
    .topbar a:hover {{ text-decoration:underline; }}
    .wrap {{ max-width:1120px; margin:24px auto 56px; padding:0 24px; display:flex; flex-direction:column; gap:20px; }}
    .hero {{ background:var(--surface); border:1px solid var(--border); border-radius:16px; padding:24px; display:flex; flex-wrap:wrap; justify-content:space-between; gap:16px; align-items:center; }}
    .hero h1 {{ margin:0; font-size:22px; line-height:1.35; }}
    .meta-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; width:100%; margin-top:4px; }}
    .meta-item {{ background:var(--bg); border:1px solid var(--border); border-radius:12px; padding:12px 14px; font-variant-numeric:tabular-nums; }}
    .meta-item span {{ display:block; font-size:12px; color:var(--muted); margin-bottom:4px; }}
    .meta-item code {{ font-size:13px; color:var(--primary); word-break:break-all; }}
    .card {{ background:var(--surface); border:1px solid var(--border); border-radius:16px; padding:20px 24px; }}
    .card-hd {{ display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:14px; }}
    .card-hd h2 {{ margin:0; font-size:16px; }}
    .pill {{ display:inline-flex; align-items:center; height:24px; background:var(--primary-bg); color:var(--primary); font-size:12px; font-weight:600; line-height:1; padding:0 10px; border-radius:999px; font-variant-numeric:tabular-nums; }}
    .table-wrap {{ width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; }}
    table {{ width:100%; border-collapse:collapse; font-size:13.5px; font-variant-numeric:tabular-nums; }}
    th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid var(--border); vertical-align:middle; }}
    th {{ background:var(--bg); color:var(--muted); font-weight:600; white-space:nowrap; }}
    code {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; background:#f1f5f9; padding:2px 6px; border-radius:6px; font-size:12.5px; }}
    pre {{ background:#0f172a; color:#e2e8f0; padding:14px 16px; border-radius:12px; overflow:auto; margin:10px 0; }}
    pre code {{ background:transparent; color:inherit; padding:0; }}
    .badge {{ display:inline-flex; align-items:center; height:22px; padding:0 8px; border-radius:999px; font-size:12px; font-weight:500; line-height:1; white-space:nowrap; }}
    .badge-read {{ background:var(--green-bg); color:var(--green); }}
    .badge-write {{ background:var(--orange-bg); color:var(--orange); }}
    .role-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:10px; }}
    .role-btn {{ text-align:left; background:var(--bg); border:1px solid var(--border); border-radius:12px; padding:12px 14px; cursor:pointer; display:flex; flex-direction:column; gap:3px; transition:border-color .15s, background-color .15s; font:inherit; }}
    .role-btn:hover, .role-btn.active {{ border-color:var(--primary); background:var(--primary-bg); }}
    .role-btn strong {{ font-size:14px; color:var(--text); }}
    .role-btn span {{ font-size:12px; color:var(--muted); }}
    .token-box {{ margin-top:16px; padding-top:14px; border-top:1px solid var(--border); }}
    .token-meta {{ font-size:13px; color:var(--muted); margin-bottom:8px; }}
    .btn-primary {{ display:inline-flex; align-items:center; justify-content:center; height:36px; background:var(--primary); color:#fff; border:0; border-radius:10px; padding:0 16px; font:inherit; font-weight:500; cursor:pointer; }}
    footer {{ text-align:center; color:var(--muted); font-size:12.5px; margin-top:8px; }}
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <img src="/ds/brand/logo-blue.png" srcset="/ds/brand/logo-blue@2x.png 2x" alt="兰芯云朵" height="28">
      <span>兰芯保客 MCP · AI 智能体接入指南</span>
    </div>
    <a href="{escape(hub_url, quote=True)}">返回运营门户</a>
  </header>
  <main class="wrap">
    <section class="hero">
      <div>
        <h1>兰芯保客 MCP 服务</h1>
      </div>
      <div class="meta-grid">
        <div class="meta-item"><span>MCP Streamable HTTP 端点</span><code>{escape(cfg.resource_url)}</code></div>
        <div class="meta-item"><span>OAuth 2.0 保护资源元数据</span><code>{escape(cfg.resource_origin)}/.well-known/oauth-protected-resource/mcp</code></div>
        <div class="meta-item"><span>已注册业务工具规模</span><code>{len(read_tools)} 只读 + {len(write_tools)} 管理写 = {len(TOOL_POLICIES)} 工具</code></div>
        <div class="meta-item"><span>鉴权与权限策略</span><code>OAuth 2.0 · 5 级实时个人同权</code></div>
      </div>
    </section>

    {demo_panel}

    <section class="card">
      <div class="card-hd"><h2>五级角色权限矩阵</h2><span class="pill">网页端与 AI 端严格一致</span></div>
      <div class="table-wrap"><table>
        <thead><tr><th>角色</th><th>样例账号</th><th>可见范围与写入约束</th></tr></thead>
        <tbody>
          {"".join(f"<tr><td><strong>{escape(ROLE_LABELS.get(k, k))}</strong></td><td>{escape(v['display'])}</td><td>{escape(v['scope_desc'])}</td></tr>" for k, v in DEMO_MCP_ROLES.items())}
        </tbody>
      </table></div>
    </section>

    <section class="card">
      <div class="card-hd"><h2>只读业务洞察工具（{len(read_tools)} 项）</h2><span class="pill">按角色与绑定门店自动过滤</span></div>
      <div class="table-wrap"><table>
        <thead><tr><th>工具名称</th><th>所属模块</th><th>最低角色</th><th>类型</th></tr></thead>
        <tbody>{_rows_html(read_tools)}</tbody>
      </table></div>
    </section>

    <section class="card">
      <div class="card-hd"><h2>超级管理员治理工具（{len(write_tools)} 项）</h2><span class="pill">非超管强制拦截</span></div>
      <div class="table-wrap"><table>
        <thead><tr><th>工具名称</th><th>所属模块</th><th>最低角色</th><th>类型</th></tr></thead>
        <tbody>{_rows_html(write_tools)}</tbody>
      </table></div>
    </section>

    <footer>兰芯智能保客 · 集团售后保客的 AI 运营中台 · 兰芯云朵（LAN Cloud AI）开源出品</footer>
  </main>
  <script>
    (function(){{
      const btns = document.querySelectorAll('.role-btn');
      const box = document.getElementById('tokenOut');
      const meta = document.getElementById('tokenMeta');
      const cmd = document.getElementById('curlCmd');
      const copyBtn = document.getElementById('copyCurl');
      btns.forEach(btn => btn.addEventListener('click', async () => {{
        btns.forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        const r = await fetch('/demo/token?role=' + encodeURIComponent(btn.dataset.role));
        const d = await r.json();
        box.hidden = false;
        meta.textContent = '当前签发身份：' + d.user + '（' + d.role_label + '） · ' + d.scope_desc;
        cmd.textContent = `curl -s -X POST ${{d.mcp_endpoint}} \\
  -H "Authorization: Bearer ${{d.access_token}}" \\
  -H "Content-Type: application/json" \\
  -H "Accept: application/json, text/event-stream" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{{}}}}'`;
      }}));
      if (copyBtn) copyBtn.addEventListener('click', async () => {{
        await navigator.clipboard.writeText(cmd.textContent);
        copyBtn.textContent = '已复制';
        setTimeout(() => copyBtn.textContent = '复制验证命令', 1500);
      }});
    }})();
  </script>
</body>
</html>"""
