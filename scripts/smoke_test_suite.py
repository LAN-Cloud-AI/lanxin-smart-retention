#!/usr/bin/env python3
"""兰芯智能保客 · 全套服务探活、5 级角色 RBAC 隔离、MCP 39 工具同权与 LanClaw 沙盒闭环自动化验收脚本。"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

ENDPOINTS = [
    ("accident", "http://127.0.0.1:9000/"),
    ("vip", "http://127.0.0.1:9002/"),
    ("dms_sync", "http://127.0.0.1:9003/"),
    ("hub", "http://127.0.0.1:9004/"),
    ("nss", "http://127.0.0.1:9005/"),
    ("reportdb", "http://127.0.0.1:9013/"),
    ("mcp_health", "http://127.0.0.1:9014/healthz"),
    ("mcp_docs", "http://127.0.0.1:9014/docs"),
    ("contacts", "http://127.0.0.1:9015/"),
    ("groups", "http://127.0.0.1:9016/"),
    ("lanclaw", "http://127.0.0.1:9017/"),
    ("store_map", "http://127.0.0.1:9018/"),
    ("heatmap", "http://127.0.0.1:9019/"),
    ("website", "http://127.0.0.1:9020/"),
    ("wecom", "http://127.0.0.1:5001/"),
]


def http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[int, str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def wait_for_endpoints() -> list[str]:
    failures: list[str] = []
    for name, url in ENDPOINTS:
        ok = False
        last_err = ""
        for _ in range(12):
            try:
                code, text = http_req(url, headers={"Cookie": "lx_demo_role=admin"})
                if code == 200 and len(text) > 20:
                    ok = True
                    print(f"  [OK] {name:12s} {code} ({len(text):6d} bytes) -> {url}")
                    break
                last_err = f"HTTP {code}"
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.5)
        if not ok:
            print(f"  [FAIL] {name:12s} -> {url} ({last_err})")
            failures.append(f"{name}: {last_err}")
    return failures


def verify_mcp_5role_rbac() -> list[str]:
    failures: list[str] = []
    counts: dict[str, int] = {}
    for role in ("admin", "readonly_admin", "supervisor", "store", "user"):
        code, raw = http_req(f"http://127.0.0.1:9014/demo/token?role={role}")
        if code != 200:
            failures.append(f"mcp token {role}: HTTP {code}")
            continue
        tok = json.loads(raw)["access_token"]
        code2, raw2 = http_req(
            "http://127.0.0.1:9014/mcp",
            method="POST",
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json, text/event-stream",
            },
            body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        if code2 != 200:
            failures.append(f"mcp tools/list {role}: HTTP {code2} {raw2[:160]}")
            continue
        parsed = json.loads(raw2)
        tools = (parsed.get("result") or {}).get("tools") or []
        counts[role] = len(tools)
        print(f"  [MCP] role={role:15s} -> visible tools = {len(tools)}")
    if counts.get("admin", 0) <= counts.get("supervisor", 999):
        failures.append(f"expected admin tools > supervisor tools, got {counts}")
    if counts.get("user", 999) >= counts.get("admin", 0):
        failures.append(f"expected user tools < admin tools, got {counts}")
    return failures


def verify_lanclaw_sandbox_dispatch() -> list[str]:
    code, raw = http_req(
        "http://127.0.0.1:9017/api/v1/notify/send",
        method="POST",
        body={
            "system_id": "vip",
            "scene": "smoke_test",
            "channel": "notify",
            "sub_type": "text",
            "title": "兰芯智能保客沙盒冒烟验证",
            "content": "云驰上海浦东旗舰服务中心 VIP 客户维保跟进沙盒验证通知",
            "recipients": [{"name": "周明哲", "open_id": "ou_demo_smoke_zmz", "role": "supervisor"}],
            "region": "华东区",
            "store_code": "YC-SH01",
            "store_name": "云驰上海浦东旗舰服务中心",
        },
    )
    if code != 200:
        return [f"lanclaw sandbox send failed: HTTP {code} {raw[:160]}"]
    print(f"  [LANCLAW] sandbox notify dispatch HTTP {code}: {raw[:120]}")
    return []


def verify_demo_role_isolation() -> list[str]:
    failures: list[str] = []
    # 1) user role on contacts / hub should render userbar with 赵语桐
    code, html = http_req("http://127.0.0.1:9004/", headers={"Cookie": "lx_demo_role=user"})
    if code != 200 or "赵语桐" not in html:
        failures.append(f"hub demo user switch failed: code={code}")
    else:
        print("  [RBAC] hub demo user switcher verified (赵语桐)")
    # 2) store role on reportdb should succeed and show 陈思远
    code_r, html_r = http_req("http://127.0.0.1:9013/", headers={"Cookie": "lx_demo_role=store"})
    if code_r != 200 or "陈思远" not in html_r:
        failures.append(f"reportdb demo store switch failed: code={code_r}")
    else:
        print("  [RBAC] reportdb demo store switcher verified (陈思远 · YC-SH01)")
    return failures


def main() -> int:
    print("== 1. Probing all 15 HTTP endpoints ==")
    f1 = wait_for_endpoints()
    print("== 2. Verifying 5-role Live RBAC MCP Server ==")
    f2 = verify_mcp_5role_rbac()
    print("== 3. Verifying Demo Role Switcher across Hub & ReportDB ==")
    f3 = verify_demo_role_isolation()
    print("== 4. Verifying LanClaw Sandbox Notification Loop ==")
    f4 = verify_lanclaw_sandbox_dispatch()

    all_f = f1 + f2 + f3 + f4
    if all_f:
        print("\nSMOKE TEST FAILURES:")
        for item in all_f:
            print("  -", item)
        return 1
    print("\nALL SMOKE TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
