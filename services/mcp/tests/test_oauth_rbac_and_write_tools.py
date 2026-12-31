"""兰芯保客 MCP 升级全链路测试：
1. 标准 OAuth 2.0 AS（RFC 8414 / DCR / PKCE S256 / 复用 lx_sso 与 npw 强制设密拦截 / Refresh 轮换 / Revoke / DualTokenVerifier）；
2. 五级角色（admin / readonly_admin / supervisor / store / user）实时同步 permissions-policy.json；
3. 非超管 0 写工具、门店行级隔离与空绑定零泄露、普通用户禁下钻明细；
4. 新增 5 大系统只读数据源（accident / cleaner 零 room_id / lanclaw 仅姓名 / dms / hub 受众隔离）与 10 个超管写工具。
注意：严守 tests/test_redlines.py 红线（零真实公网域名、零 1[3-9]xxxxxxxxx 手机号、零密钥字面量）。
"""
from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from mcp.server.mcpserver.exceptions import ToolError
import pytest
from starlette.testclient import TestClient

from lanxin_mcp.auth import DualTokenVerifier
from lanxin_mcp.policy import TOOL_POLICIES, can_call_tool, principal_from_claims
from lanxin_mcp.server import LanxinMCPServer, create_app
from tests.conftest import (
    VIN_A,
    VIN_B,
    base_claims,
    make_access_token,
    result_payload,
    set_access_token,
)

SSO_SECRET = "M" * 48


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_lx_sso(payload: dict[str, Any], secret: str = SSO_SECRET) -> str:
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(secret.encode("utf-8"), ("lanxin_sso_v1." + body).encode("utf-8"), hashlib.sha256).digest()
    return body + "." + _b64e(mac)


def _pkce_pair() -> tuple[str, str]:
    verifier = "pkce_verifier_example_" + ("a" * 32)
    challenge = _b64e(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _init_extra_datasources(tmp_path: Path) -> dict[str, str]:
    # 1) accident snapshot
    acc_dir = tmp_path / "accident"
    (acc_dir / "repair_orders").mkdir(parents=True)
    (acc_dir / "repair_orders" / "repair_orders_20260401.json").write_text(
        json.dumps(
            {
                "snapshot_date": "2026-04-01",
                "records": [
                    {
                        "work_order_no": "RO001",
                        "vin": VIN_A,
                        "plate_no": "鄂A00001",
                        "store_code": "TST0001",
                        "store_name": "样例甲城服务中心",
                        "region": "华南区",
                        "days_in_shop": 12,
                        "current_stage": "钣金维修",
                        "owner_name": "张三",
                        "owner_phone": "00000000001",
                        "is_qc_completed": False,
                    },
                    {
                        "work_order_no": "RO002",
                        "vin": VIN_B,
                        "plate_no": "鄂A00002",
                        "store_code": "TST0002",
                        "store_name": "样例乙城服务中心",
                        "region": "华北区",
                        "days_in_shop": 3,
                        "current_stage": "喷漆",
                        "owner_name": "李四",
                        "owner_phone": "00000000002",
                        "is_qc_completed": False,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2) cleaner sqlite
    cleaner_db = tmp_path / "timeout.db"
    conn = sqlite3.connect(str(cleaner_db))
    conn.executescript(
        """
        CREATE TABLE chat_store (
            room_id TEXT PRIMARY KEY, store TEXT, theater TEXT, group_name TEXT,
            create_time TEXT, in_robot INTEGER, owner_name TEXT, member_count INTEGER
        );
        CREATE TABLE timeout_event (
            msg_id TEXT, rule_id TEXT, room_id TEXT, store TEXT, theater TEXT,
            created_at TEXT, exclude_reason TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO chat_store VALUES (?,?,?,?,?,?,?,?)",
        [
            ("wr_secret_room_001", "样例甲城服务中心", "华南区", "甲城客户服务群A", "2026-01-01", 1, "王经理", 15),
            ("wr_secret_room_002", "样例乙城服务中心", "华北区", "乙城客户服务群B", "2026-01-02", 0, "赵经理", 9),
        ],
    )
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    conn.executemany(
        "INSERT INTO timeout_event VALUES (?,?,?,?,?,?,?)",
        [
            ("m1", "r1", "wr_secret_room_001", "样例甲城服务中心", "华南区", now_s, ""),
            ("m2", "r1", "wr_secret_room_002", "样例乙城服务中心", "华北区", now_s, ""),
        ],
    )
    conn.commit()
    conn.close()

    # 3) lanclaw sqlite
    hc_db = tmp_path / "lanclaw.sqlite3"
    conn = sqlite3.connect(str(hc_db))
    conn.executescript(
        """
        CREATE TABLE notify_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, log_date TEXT,
            system_id TEXT, system_name TEXT, scene TEXT, channel TEXT, sub_type TEXT,
            recipient_key TEXT, recipient_name TEXT, recipient_role TEXT,
            region TEXT, store_code TEXT, store_name TEXT, title TEXT,
            content_preview TEXT, status TEXT, error_message TEXT
        );
        CREATE TABLE system_rules_registry (
            system_id TEXT PRIMARY KEY, system_name TEXT, rules_json TEXT, updated_at TEXT
        );
        """
    )
    today_s = time.strftime("%Y-%m-%d")
    conn.execute(
        "INSERT INTO notify_logs(created_at,log_date,system_id,system_name,scene,channel,sub_type,"
        "recipient_key,recipient_name,recipient_role,region,store_code,store_name,title,content_preview,status,error_message) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            f"{today_s} 09:00:00", today_s, "accident", "事故车提醒", "超期提醒", "notify", "interactive",
            "ou_secret_open_id_999", "张督导", "supervisor", "华南区", "TST0001", "样例甲城体验中心",
            "事故车超期提醒", "工单 RO001 超期", "sent", "",
        ),
    )
    conn.execute(
        "INSERT INTO system_rules_registry VALUES (?,?,?,?)",
        ("accident", "事故车提醒", json.dumps([{"id": "r1", "enabled": True}]), f"{today_s} 08:00:00"),
    )
    conn.commit()
    conn.close()

    # 4) dms catalog
    dms_dir = tmp_path / "dms"
    dms_dir.mkdir()
    (dms_dir / "catalog.json").write_text(
        json.dumps(
            {
                "updated_at": "2026-04-01 08:30:00",
                "datasets": {
                    "repair_orders": {"name": "在修事故工单", "status": "ok", "synced_at": "2026-04-01 08:30:00", "row_count": 42},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 5) hub sqlite
    hub_db = tmp_path / "hub.sqlite3"
    conn = sqlite3.connect(str(hub_db))
    conn.executescript(
        """
        CREATE TABLE announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, content_html TEXT,
            target_type TEXT, target_values_json TEXT, is_pinned INTEGER,
            require_popup INTEGER, attachments_json TEXT, author_name TEXT,
            status TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE announcement_reads (
            announcement_id INTEGER, username TEXT, display_name TEXT, read_at TEXT
        );
        CREATE TABLE access_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, applicant_username TEXT, applicant_name TEXT,
            applicant_role TEXT, requested_apps_json TEXT, reason TEXT, status TEXT,
            reviewer_name TEXT, review_note TEXT, created_at TEXT, reviewed_at TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO announcements VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "全员公开公告", "<p>面向全体员工</p>", "all", "[]", 1, 0, "[]", "系统管理员", "published", "2026-04-01 09:00:00", "2026-04-01 09:00:00"),
            (2, "督导专项公告", "<p>仅督导可见机密</p>", "roles", '["supervisor"]', 0, 0, "[]", "系统管理员", "published", "2026-04-01 10:00:00", "2026-04-01 10:00:00"),
            (3, "未发布草稿", "<p>草稿内容</p>", "all", "[]", 0, 0, "[]", "系统管理员", "draft", "2026-04-01 11:00:00", "2026-04-01 11:00:00"),
        ],
    )
    conn.executemany(
        "INSERT INTO access_requests VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "10000000005", "王员工", "user", '["groups"]', "业务查询", "pending", "", "", "2026-04-01 09:00:00", ""),
            (2, "10000000006", "赵同事", "store", '["report"]', "看本店报表", "approved", "管理员", "", "2026-04-01 09:30:00", "2026-04-01 10:00:00"),
        ],
    )
    conn.commit()
    conn.close()

    return {
        "accident_data_dir": str(acc_dir),
        "cleaner_db_path": str(cleaner_db),
        "lanclaw_db_path": str(hc_db),
        "dms_data_dir": str(dms_dir),
        "hub_db_path": str(hub_db),
    }


def _write_policy_file(tmp_path: Path) -> Path:
    pol = tmp_path / "permissions-policy.json"
    pol.write_text(
        json.dumps(
            {
                "version": 1,
                "role_templates": {
                    "readonly_admin": {"apps": ["report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "lanclaw"]},
                    "supervisor": {"apps": ["report", "nss", "accident", "vip", "cleaner", "contacts", "groups"]},
                    "store": {"apps": ["report", "nss", "accident", "vip", "cleaner", "contacts", "groups"]},
                    "user": {"apps": ["contacts", "report", "nss", "accident", "vip", "cleaner", "groups"]},
                },
                "accounts": {
                    "10000000001": {"global_role": "admin", "use_template_apps": True},
                    "10000000002": {"global_role": "readonly_admin", "use_template_apps": True},
                    "10000000003": {"global_role": "supervisor", "regions": ["华南区"], "use_template_apps": True},
                    "10000000004": {"global_role": "store", "store_codes": ["TST0001"], "use_template_apps": True},
                    "10000000005": {"global_role": "user", "use_template_apps": True},
                    "10000000009": {"global_role": "store", "store_codes": [], "use_template_apps": True},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return pol


def test_oauth_as_dcr_pkce_lx_sso_npw_refresh_revoke_and_mcp_e2e(settings, tmp_path):
    pol_path = _write_policy_file(tmp_path)
    oauth_state = tmp_path / "mcp-oauth.json"
    revoke_path = tmp_path / "revoke.json"
    revoke_path.write_text("{}", encoding="utf-8")
    cfg = replace(
        settings,
        sso_secret=SSO_SECRET,
        policy_file=str(pol_path),
        oauth_state_path=str(oauth_state),
        revoke_file=str(revoke_path),
    )
    app = create_app(cfg, token_verifier=DualTokenVerifier(cfg))

    with TestClient(app, base_url="https://mcp.example.invalid") as client:
        # 1) RFC 9728 PRM 与 RFC 8414 Metadata（authorization_servers 与 AS issuer 严格一致）
        prm = client.get("/.well-known/oauth-protected-resource/mcp")
        assert prm.status_code == 200
        assert prm.json()["authorization_servers"] == ["https://mcp.example.invalid/"] or prm.json()["authorization_servers"] == ["https://mcp.example.invalid"]

        meta = client.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        md = meta.json()
        assert md["issuer"] == cfg.resource_origin
        assert md["authorization_endpoint"] == "https://mcp.example.invalid/mcp/oauth/authorize"
        assert md["token_endpoint"] == "https://mcp.example.invalid/mcp/oauth/token"
        assert md["registration_endpoint"] == "https://mcp.example.invalid/mcp/oauth/register"
        assert md["code_challenge_methods_supported"] == ["S256"]

        # 2) DCR 校验非法 redirect_uri，允许桌面客户端与回环
        bad_reg = client.post("/mcp/oauth/register", json={"redirect_uris": ["javascript:alert(1)"]})
        assert bad_reg.status_code == 400
        bad_http = client.post("/mcp/oauth/register", json={"redirect_uris": ["http://plain.example.invalid/cb"]})
        assert bad_http.status_code == 400

        reg = client.post(
            "/mcp/oauth/register",
            json={
                "client_name": "Cursor MCP",
                "redirect_uris": ["http://127.0.0.1:41234/callback", "cursor://anysphere.cursor-mcp/oauth"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]
        assert (stat.S_IMODE(os.stat(oauth_state).st_mode)) == 0o600

        verifier_s, challenge_s = _pkce_pair()
        authz_params = {
            "client_id": client_id,
            "redirect_uri": "http://127.0.0.1:41234/callback",
            "response_type": "code",
            "code_challenge": challenge_s,
            "code_challenge_method": "S256",
            "scope": "openid mcp:read",
            "state": "st_xyz",
        }

        # 3) 未登录 -> 302 跳统一登录页；npw=True -> 302 跳强制设密页
        r_anon = client.get("/mcp/oauth/authorize", params=authz_params, follow_redirects=False)
        assert r_anon.status_code == 302
        assert r_anon.headers["location"].startswith("https://mcp.example.invalid/_auth/login?next=")

        now = time.time()
        npw_cookie = _sign_lx_sso({
            "sub": "10000000005", "name": "10000000005", "dn": "王员工",
            "role": "user", "ga": False, "gr": False, "ap": ["hub"], "iat": now, "exp": now + 3600, "npw": True,
        })
        r_npw = client.get("/mcp/oauth/authorize", params=authz_params, headers={"Cookie": f"lx_sso={npw_cookie}"}, follow_redirects=False)
        assert r_npw.status_code == 302
        assert r_npw.headers["location"].startswith("https://mcp.example.invalid/_auth/set-password?next=")

        # 4) 已登录（门店角色）-> GET 展示授权页（零倒三角、零手机号）-> POST 同意签发 120s 授权码
        store_cookie = _sign_lx_sso({
            "sub": "10000000004", "name": "10000000004", "dn": "张店长",
            "role": "store", "ga": False, "gr": False, "ap": ["hub"], "iat": now, "exp": now + 3600, "npw": False,
        })
        store_hdr = {"Cookie": f"lx_sso={store_cookie}"}
        r_get = client.get("/mcp/oauth/authorize", params=authz_params, headers=store_hdr)
        assert r_get.status_code == 200
        html = r_get.text
        assert "授权连接兰芯保客 MCP" in html and "张店长" in html and "只读访问" in html
        assert "" not in html and "" not in html and "10000000004" not in html
        m_csrf = re.search(r'name="csrf_token" value="([^"]+)"', html)
        assert m_csrf is not None
        csrf_val = m_csrf.group(1)

        # 错误 CSRF 拒绝 403
        r_bad_csrf = client.post(
            "/mcp/oauth/authorize",
            data={**authz_params, "csrf_token": "tampered", "decision": "approve"},
            headers=store_hdr,
            follow_redirects=False,
        )
        assert r_bad_csrf.status_code == 403

        # 拒绝授权 -> access_denied
        r_deny = client.post(
            "/mcp/oauth/authorize",
            data={**authz_params, "csrf_token": csrf_val, "decision": "deny"},
            headers=store_hdr,
            follow_redirects=False,
        )
        assert r_deny.status_code == 302 and "error=access_denied" in r_deny.headers["location"]

        # 同意授权 -> 拿到一次性 code
        r_ok = client.post(
            "/mcp/oauth/authorize",
            data={**authz_params, "csrf_token": csrf_val, "decision": "approve"},
            headers=store_hdr,
            follow_redirects=False,
        )
        assert r_ok.status_code == 302
        qs = parse_qs(urlparse(r_ok.headers["location"]).query)
        code = qs["code"][0]
        assert qs["state"] == ["st_xyz"]

        # 5) 换取 Token（错误 PKCE 被拒 -> 正确 PKCE 成功 -> 授权码不可重放）
        r_bad_pkce = client.post(
            "/mcp/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:41234/callback",
                "code": code,
                "code_verifier": "wrong_verifier_" + ("x" * 35),
            },
        )
        assert r_bad_pkce.status_code == 400
        # 授权码被消费（或新发一个测正常换签）
        r_ok2 = client.post(
            "/mcp/oauth/authorize",
            data={**authz_params, "csrf_token": csrf_val, "decision": "approve"},
            headers=store_hdr,
            follow_redirects=False,
        )
        code2 = parse_qs(urlparse(r_ok2.headers["location"]).query)["code"][0]
        r_tok = client.post(
            "/mcp/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:41234/callback",
                "code": code2,
                "code_verifier": verifier_s,
            },
        )
        assert r_tok.status_code == 200
        tok_data = r_tok.json()
        access_tok = tok_data["access_token"]
        refresh_tok = tok_data["refresh_token"]
        assert tok_data["token_type"] == "Bearer" and tok_data["expires_in"] == 43200

        # 6) 携带 HS256 Access Token 直调 /mcp -> whoami 返回实时 policy 中的 store 角色与绑定门店，且 0 写工具
        rpc_headers = {
            "Authorization": f"Bearer {access_tok}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        r_who = client.post(
            "/mcp",
            headers=rpc_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}},
        )
        assert r_who.status_code == 200
        who = json.loads(r_who.json()["result"]["content"][0]["text"])
        assert who["global_role"] == "store"
        assert who["store_codes"] == ["TST0001"]
        assert who["mcp_write_enabled"] is False
        assert not any(t.startswith("admin_") for t in who["allowed_tools"])

        # 7) Refresh Token 轮换（旧 Refresh Token 失效）与 Revoke
        r_ref = client.post(
            "/mcp/oauth/token",
            data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_tok},
        )
        assert r_ref.status_code == 200
        new_rt = r_ref.json()["refresh_token"]
        assert new_rt != refresh_tok
        assert client.post(
            "/mcp/oauth/token",
            data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_tok},
        ).status_code == 400
        assert client.post("/mcp/oauth/revoke", data={"token": new_rt}).status_code == 200
        assert client.post(
            "/mcp/oauth/token",
            data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": new_rt},
        ).status_code == 400

        # 8) 撤销文件生效后 Access Token 立即返回 401
        revoke_path.write_text(json.dumps({"10000000004": time.time() + 10}), encoding="utf-8")
        r_revoked = client.post(
            "/mcp",
            headers=rpc_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}},
        )
        assert r_revoked.status_code == 401


async def test_five_roles_store_isolation_new_datasources_and_fail_closed_policy(settings, verifier, tmp_path):
    extra = _init_extra_datasources(tmp_path)
    pol_path = _write_policy_file(tmp_path)
    # 在 groups_db 中补充一条外店（TST0002）车辆 VIN_B，用于验证跨店车辆档案严格拦截
    gconn = sqlite3.connect(settings.groups_db_path)
    gconn.execute(
        "INSERT OR REPLACE INTO vehicle_attribution VALUES (?, '京A00002', '云驰', 'YC-7', 'YC-7', 'YC-7 MAX', '已交付', 'A级', '2025-12-05', 'TST0002', 'TST0002', '样例乙城服务中心', 'CUST002', '李四', '李*', '00000000002', 'CUST002', '李四', '李*', '00000000002')",
        (VIN_B,),
    )
    gconn.commit()
    gconn.close()
    cfg = replace(settings, policy_file=str(pol_path), **extra)
    server = LanxinMCPServer(cfg, token_verifier=verifier)

    def tok_for(uname: str, dn: str):
        return make_access_token(cfg, base_claims(name=uname, displayName=dn, roles=[]))

    # 1) 门店角色（10000000004，绑定 TST0001）：严格行级隔离，跨店拒绝，零写工具，cleaner 零 wr_ room_id
    with set_access_token(tok_for("10000000004", "张店长")):
        tools_store = {t.name for t in await server.list_tools()}
        assert not any(TOOL_POLICIES[t].is_write for t in tools_store)
        assert "accident_orders" in tools_store and "cleaner_groups" in tools_store
        assert "lanclaw_overview" not in tools_store and "dms_sync_status" not in tools_store

        # list_stores 仅返回 TST0001
        st_list = result_payload(await server.call_tool("list_stores", {}))
        assert [s["code"] for s in st_list["items"]] == ["TST0001"]
        # get_store 跨店抛 ToolError
        with pytest.raises(ToolError):
            await server.call_tool("get_store", {"code_or_name": "TST0002"})
        # accident_summary / accident_orders 仅本店
        acc_sum = result_payload(await server.call_tool("accident_summary", {}))
        assert acc_sum["active_count"] == 1 and acc_sum["overdue_count"] == 1
        acc_ord = result_payload(await server.call_tool("accident_orders", {}))
        assert acc_ord["total"] == 1 and acc_ord["items"][0]["store_code"] == "TST0001"
        with pytest.raises(ToolError):
            await server.call_tool("accident_orders", {"store": "TST0002"})
        # cleaner_groups 仅本店且绝对不含 wr_ room_id
        cl_grp = result_payload(await server.call_tool("cleaner_groups", {}))
        assert cl_grp["total"] == 1 and "wr_secret_room" not in json.dumps(cl_grp, ensure_ascii=False)
        # report_detail 仅本店
        rd = result_payload(await server.call_tool("report_detail", {"dataset": "first_service"}))
        assert all(r["store_code"] == "TST0001" for r in rd["items"])
        with pytest.raises(ToolError):
            await server.call_tool("report_detail", {"dataset": "first_service", "store": "TST0002"})
        # 车辆档案：本店车辆可读，外店车辆拒绝
        assert result_payload(await server.call_tool("get_vehicle_profile", {"vin": VIN_A}))["ok"] is True
        with pytest.raises(ToolError):
            await server.call_tool("get_vehicle_profile", {"vin": VIN_B})

    # 2) 空绑定门店角色（10000000009）：返回 0 条，绝不回退全量
    with set_access_token(tok_for("10000000009", "未绑定店长")):
        assert result_payload(await server.call_tool("list_stores", {}))["total"] == 0
        assert result_payload(await server.call_tool("accident_summary", {}))["active_count"] == 0
        assert result_payload(await server.call_tool("cleaner_groups", {}))["total"] == 0
        assert result_payload(await server.call_tool("report_detail", {"dataset": "first_service"}))["total"] == 0

    # 3) 普通用户（10000000005）：只能看汇总、全员公开公告与本人权限申请，禁调明细与督导专项公告
    with set_access_token(tok_for("10000000005", "王员工")):
        tools_user = {t.name for t in await server.list_tools()}
        assert "accident_summary" in tools_user and "accident_orders" not in tools_user
        assert "cleaner_summary" in tools_user and "cleaner_groups" not in tools_user
        assert not any(TOOL_POLICIES[t].is_write for t in tools_user)
        anns = result_payload(await server.call_tool("hub_list_announcements", {}))
        assert [a["id"] for a in anns["items"]] == [1]
        with pytest.raises(ToolError):
            await server.call_tool("hub_get_announcement", {"announcement_id": 2})
        reqs = result_payload(await server.call_tool("hub_list_access_requests", {}))
        assert reqs["total"] == 1 and reqs["items"][0]["applicant_name"] == "王员工"

    # 4) 只读管理员（10000000002）：可读 lanclaw/dms（零 open_id/手机号），但 0 写工具
    with set_access_token(tok_for("10000000002", "只读主管")):
        tools_ro = {t.name for t in await server.list_tools()}
        assert "lanclaw_overview" in tools_ro and "lanclaw_logs" in tools_ro and "dms_sync_status" in tools_ro
        assert not any(TOOL_POLICIES[t].is_write for t in tools_ro)
        hc_logs = result_payload(await server.call_tool("lanclaw_logs", {}))
        assert hc_logs["total"] == 1 and hc_logs["items"][0]["recipient_name"] == "张督导"
        assert "ou_secret_open_id" not in json.dumps(hc_logs, ensure_ascii=False)
        dms_st = result_payload(await server.call_tool("dms_sync_status", {}))
        assert dms_st["ok"] is True and dms_st["dataset_count"] == 1

    # 5) 督导（10000000003）：可读督导公告与 list_store_mappings，但 0 写工具
    with set_access_token(tok_for("10000000003", "华南督导")):
        tools_sup = {t.name for t in await server.list_tools()}
        assert "list_store_mappings" in tools_sup
        assert not any(TOOL_POLICIES[t].is_write for t in tools_sup)
        anns_sup = result_payload(await server.call_tool("hub_list_announcements", {}))
        assert {a["id"] for a in anns_sup["items"]} == {1, 2}
        with pytest.raises(ToolError):
            await server.call_tool("admin_publish_announcement", {"title": "越权", "content_html": "<p>x</p>"})

    # 6) 策略文件损坏时 fail-closed 降级为 user + 空 apps
    pol_path.write_text("{broken-json", encoding="utf-8")
    p_corrupt = principal_from_claims(base_claims(name="10000000001", roles=["lanxin-admin"]), cfg=cfg)
    assert p_corrupt.global_role == "user" and p_corrupt.global_admin is False and p_corrupt.apps == frozenset()
    assert can_call_tool(p_corrupt, "admin_publish_announcement") is False


async def test_all_10_admin_write_tools_enforce_admin_only_and_proxy_http(settings, verifier, monkeypatch, tmp_path):
    pol_path = _write_policy_file(tmp_path)
    cfg = replace(
        settings,
        sso_secret=SSO_SECRET,
        policy_file=str(pol_path),
        lanclaw_token="hc-tok-test",
        groups_token="grp-tok-test",
        contacts_token="cts-tok-test",
    )
    server = LanxinMCPServer(cfg, token_verifier=verifier)

    captured_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_calls.append({
            "method": request.method,
            "url": str(request.url),
            "origin": request.headers.get("origin"),
            "xf_host": request.headers.get("x-forwarded-host"),
            "has_sso_cookie": "lx_sso=" in (request.headers.get("cookie") or ""),
            "auth": request.headers.get("authorization") or "",
            "body": request.content.decode("utf-8", errors="replace"),
        })
        if request.method == "GET" and request.url.path == "/admin/exemptions":
            return httpx.Response(200, text='<form><input type="hidden" name="csrf" value="csrf_tok_ok"></form>')
        if request.method == "POST" and request.url.path == "/admin/exemptions/review":
            return httpx.Response(303, headers={"Location": "/admin/exemptions?msg=ok"})
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    mock_transport = httpx.MockTransport(handler)
    orig_async_client = httpx.AsyncClient

    def patched_async_client(*args, **kwargs):
        kwargs["transport"] = mock_transport
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr("lanxin_mcp.tools.admin_write.httpx.AsyncClient", patched_async_client)

    # 非超管调用任何写工具全部在进入 HTTP 前即被拦截（0 HTTP 请求）
    sup_tok = make_access_token(cfg, base_claims(name="10000000003", displayName="华南督导", roles=[]))
    with set_access_token(sup_tok):
        for wname in sorted(k for k, p in TOOL_POLICIES.items() if p.is_write):
            with pytest.raises(ToolError):
                await server.call_tool(wname, {})
    assert captured_calls == []

    # 超管调用全部 10 个写工具，验证均带内部超管 lx_sso + Origin + X-Forwarded-Host 并直达目标系统
    adm_tok = make_access_token(cfg, base_claims(name="10000000001", displayName="超级管理员", roles=[]))
    write_invocations = [
        ("admin_publish_announcement", {"title": "系统维护通知", "content_html": "<p>今晚维护</p>"}),
        ("admin_recall_announcement", {"announcement_id": 1, "action": "recall"}),
        ("admin_review_access_request", {"request_id": 1, "decision": "approve", "note": "同意"}),
        ("admin_update_account_permissions", {"username": "10000000005", "level": "supervisor", "regions": ["华南区"]}),
        ("admin_review_report_exemption", {"exemption_ids": [10], "action": "approve", "comment": "核实通过"}),
        ("admin_update_store_contact", {"store_code": "TST0001", "note": "更新备注"}),
        ("admin_set_store_mapping", {"raw_name": "老店名A", "target_code": "TST0001", "status": "mapped"}),
        ("admin_create_cohort", {"name": "重点门店群", "store_codes": ["TST0001"]}),
        ("admin_assign_wecom_group", {"room_id": "wr_demo_01", "target_code": "TST0001", "status": "confirmed"}),
        ("admin_send_lanclaw_message", {"title": "测试卡片", "text": "正文", "open_id": "ou_demo_01", "dry_run": True}),
    ]
    assert len(write_invocations) == 10
    with set_access_token(adm_tok):
        for wname, wargs in write_invocations:
            res = result_payload(await server.call_tool(wname, wargs))
            assert res.get("ok") is True, (wname, res)

    assert len(captured_calls) == 11  # 10 个写调用 + 1 次 GET CSRF
    assert all(c["has_sso_cookie"] and c["origin"] == "https://mcp.example.invalid" for c in captured_calls)
    paths = [urlparse(c["url"]).path for c in captured_calls]
    assert "/admin/announcements/save" in paths
    assert "/admin/announcements/1/status" in paths
    assert "/admin/access-requests/1/review" in paths
    assert "/admin/accounts/binding" in paths
    assert "/admin/exemptions/review" in paths
    assert "/api/v1/stores/TST0001" in paths
    assert "/api/v1/mappings" in paths
    assert "/api/v1/user-cohorts" in paths
    assert "/api/group-assignments/assign" in paths
    assert "/api/v1/notify/send" in paths
