from __future__ import annotations

from dataclasses import replace
import json
import os

from starlette.testclient import TestClient

from lanxin_mcp.server import create_app
from tests.conftest import (
    ISSUER,
    RESOURCE_METADATA_URL,
    RESOURCE_URL,
    VIN_A,
    base_claims,
    sign_token,
)

EXPECTED_TOOLS = {
    "whoami", "list_stores", "get_store", "list_supervisors",
    "report_snapshots", "report_summary", "report_exemptions", "report_detail",
    "nss_status", "nss_sent_log", "nss_weekly_reports",
    "vip_customers", "vip_status", "vip_recipients",
    "get_store_profile", "get_vehicle_profile", "get_owner_profile", "list_user_cohorts",
}
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def auth_headers(token: str) -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def rpc(client: TestClient, token: str | None, method: str, params: dict | None = None, req_id: int = 1):
    headers = auth_headers(token) if token else MCP_HEADERS
    body: dict = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


def init_params() -> dict:
    return {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "1.0"},
    }


def test_prm_metadata_alias_and_healthz(settings, verifier):
    app = create_app(settings, token_verifier=verifier)
    with TestClient(app) as client:
        sdk_prm = client.get("/.well-known/oauth-protected-resource/mcp")
        alias_prm = client.get("/.well-known/oauth-protected-resource")
        assert sdk_prm.status_code == 200
        assert alias_prm.status_code == 200
        expected = {
            "resource": RESOURCE_URL,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["openid", "profile", "offline_access", "mcp:read"],
            "bearer_methods_supported": ["header"],
        }
        assert sdk_prm.json() == expected
        assert alias_prm.json() == expected
        assert alias_prm.headers.get("access-control-allow-origin") == "*"
        assert "Cache-Control" in alias_prm.headers

        preflight = client.options("/.well-known/oauth-protected-resource")
        assert preflight.status_code == 204
        assert preflight.headers.get("access-control-allow-origin") == "*"
        assert "GET" in preflight.headers.get("access-control-allow-methods", "")
        assert "OPTIONS" in preflight.headers.get("access-control-allow-methods", "")

        health = client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"ok": True, "service": "lanxin-mcp"}


def test_http_401_missing_and_invalid_tokens(settings, verifier, rsa_pem):
    app = create_app(settings, token_verifier=verifier)
    with TestClient(app) as client:
        no_token = rpc(client, None, "initialize", init_params())
        assert no_token.status_code == 401
        challenge = no_token.headers.get("www-authenticate", "")
        assert challenge.startswith("Bearer ")
        assert f'resource_metadata="{RESOURCE_METADATA_URL}"' in challenge

        malformed = rpc(client, "not-a-jwt", "initialize", init_params())
        assert malformed.status_code == 401
        assert "invalid_token" in malformed.headers.get("www-authenticate", "")
        assert f'resource_metadata="{RESOURCE_METADATA_URL}"' in malformed.headers.get("www-authenticate", "")

        # 网页登录的普通 lanxin-sso token（aud 不是资源地址）必须拒绝
        wrong_aud = sign_token(rsa_pem, base_claims(aud="lanxin-sso"))
        r = rpc(client, wrong_aud, "initialize", init_params())
        assert r.status_code == 401
        assert f'resource_metadata="{RESOURCE_METADATA_URL}"' in r.headers.get("www-authenticate", "")

        id_token = sign_token(rsa_pem, base_claims(tokenType="id-token"))
        assert rpc(client, id_token, "initialize", init_params()).status_code == 401

        expired = sign_token(rsa_pem, base_claims(exp=1))
        assert rpc(client, expired, "initialize", init_params()).status_code == 401

        wrong_iss = sign_token(rsa_pem, base_claims(iss="https://sso.example.invalid/other"))
        assert rpc(client, wrong_iss, "initialize", init_params()).status_code == 401


def test_http_valid_token_initialize_tools_call_and_audit(settings, verifier, rsa_pem):
    app = create_app(settings, token_verifier=verifier)
    raw_token = sign_token(rsa_pem, base_claims(roles=["lanxin-admin"]))
    with TestClient(app) as client:
        init = rpc(client, raw_token, "initialize", init_params(), 1)
        assert init.status_code == 200
        init_json = init.json()
        assert init_json["result"]["serverInfo"]["name"] == "lanxin-mcp"
        assert init_json["result"]["protocolVersion"] == "2025-03-26"

        listed = rpc(client, raw_token, "tools/list", {}, 2)
        assert listed.status_code == 200
        names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert EXPECTED_TOOLS.issubset(names) and len(names) == 39

        call = rpc(client, raw_token, "tools/call", {"name": "whoami", "arguments": {}}, 3)
        assert call.status_code == 200
        result = call.json()["result"]
        assert result["isError"] is False
        payload = json.loads(result["content"][0]["text"])
        assert payload["username"] == "alice" and payload["global_role"] == "admin"
        assert result["structuredContent"]["username"] == "alice"
        assert raw_token not in call.text

        # 带 VIN 的查询参数在审计中必须脱敏
        call2 = rpc(client, raw_token, "tools/call",
                    {"name": "list_stores", "arguments": {"q": VIN_A}}, 4)
        assert call2.status_code == 200 and call2.json()["result"]["isError"] is False

        res_list = rpc(client, raw_token, "resources/list", {}, 5)
        assert res_list.status_code == 200
        assert {r["uri"] for r in res_list.json()["result"]["resources"]} == {
            "lanxin://stores", "lanxin://reports/latest-summary",
        }
        res_read = rpc(client, raw_token, "resources/read", {"uri": "lanxin://reports/latest-summary"}, 6)
        assert res_read.status_code == 200
        summary = json.loads(res_read.json()["result"]["contents"][0]["text"])
        assert summary["ok"] is True and summary["date"] == "2026-01-02"

    audit_path = settings.audit_log
    assert os.path.exists(audit_path)
    assert (os.stat(audit_path).st_mode & 0o777) == 0o600
    raw_audit = open(audit_path, encoding="utf-8").read()
    assert raw_token not in raw_audit
    assert VIN_A not in raw_audit
    entries = [json.loads(line) for line in raw_audit.splitlines()]
    assert len(entries) == 3
    who_entry, q_entry, res_entry = entries
    assert who_entry["actor"] == "alice"
    assert who_entry["global_role"] == "admin"
    assert who_entry["tool"] == "whoami"
    assert who_entry["args"] == {}
    assert who_entry["ok"] is True
    assert who_entry["protocol_ok"] is True and who_entry["business_ok"] is True
    assert "error" not in who_entry
    assert who_entry["ts"].endswith("+08:00")
    assert "duration_ms" in who_entry
    assert q_entry["tool"] == "list_stores"
    assert q_entry["args"]["q"] == {"present": True, "length": len(VIN_A)}
    assert q_entry["ok"] is True
    assert res_entry["kind"] == "resource"
    assert res_entry["resource"] == "lanxin://reports/latest-summary"
    assert res_entry["ok"] is True


def test_http_user_filtered_tools_and_denied_call_is_audited(settings, verifier, rsa_pem):
    app = create_app(settings, token_verifier=verifier)
    user_token = sign_token(rsa_pem, base_claims(roles=["lanxin-app-report"]))
    with TestClient(app) as client:
        listed = rpc(client, user_token, "tools/list", {}, 1)
        assert listed.status_code == 200
        names = {t["name"] for t in listed.json()["result"]["tools"]}
        assert "report_detail" not in names
        assert "report_snapshots" in names and "list_stores" in names
        assert "nss_status" not in names and "vip_customers" not in names

        denied = rpc(client, user_token, "tools/call",
                     {"name": "report_detail", "arguments": {"dataset": "task_items"}}, 2)
        assert denied.status_code == 200
        result = denied.json()["result"]
        assert result["isError"] is True
        assert "无权调用该工具" in result["content"][0]["text"]

        res_list = rpc(client, user_token, "resources/list", {}, 3)
        assert {r["uri"] for r in res_list.json()["result"]["resources"]} == {
            "lanxin://stores", "lanxin://reports/latest-summary",
        }

    raw_audit = open(settings.audit_log, encoding="utf-8").read()
    assert user_token not in raw_audit
    entries = [json.loads(line) for line in raw_audit.splitlines()]
    assert len(entries) == 1
    assert entries[0]["tool"] == "report_detail"
    assert entries[0]["ok"] is False
    assert entries[0]["actor"] == "alice" and entries[0]["global_role"] == "user"
    assert "无权调用该工具" in entries[0]["error"]


def test_http_resource_denied_for_wrong_system(settings, verifier, rsa_pem):
    app = create_app(settings, token_verifier=verifier)
    nss_token = sign_token(rsa_pem, base_claims(roles=["lanxin-app-nss"]))
    with TestClient(app) as client:
        res_list = rpc(client, nss_token, "resources/list", {}, 1)
        assert {r["uri"] for r in res_list.json()["result"]["resources"]} == {"lanxin://stores"}
        denied = rpc(client, nss_token, "resources/read",
                     {"uri": "lanxin://reports/latest-summary"}, 2)
        assert denied.status_code == 200
        body = denied.json()
        assert "error" in body
        assert "无权读取该资源" in body["error"]["message"]


def test_http_cors_preflight_and_401_expose_headers(settings, verifier):
    app = create_app(settings, token_verifier=verifier)
    origin = "https://mcp.example.invalid"
    with TestClient(app) as client:
        preflight = client.options(
            "/mcp",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version",
            },
        )
        assert preflight.status_code == 204
        assert preflight.headers.get("access-control-allow-origin") == origin
        assert "POST" in preflight.headers.get("access-control-allow-methods", "")
        allow_headers = preflight.headers.get("access-control-allow-headers", "").lower()
        for header in ("authorization", "content-type", "mcp-protocol-version"):
            assert header in allow_headers
        assert "www-authenticate" in preflight.headers.get("access-control-expose-headers", "").lower()

        denied_preflight = client.options(
            "/mcp",
            headers={
                "Origin": "https://evil.example.invalid",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert denied_preflight.status_code in (400, 403)
        assert "access-control-allow-origin" not in denied_preflight.headers

        # 401 响应也要带 CORS 头并暴露 WWW-Authenticate，便于浏览器读取挑战
        unauthenticated = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init_params()},
            headers={**MCP_HEADERS, "Origin": origin},
        )
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers.get("access-control-allow-origin") == origin
        assert "www-authenticate" in unauthenticated.headers.get("access-control-expose-headers", "").lower()
        assert unauthenticated.headers.get("www-authenticate", "").startswith("Bearer ")

        # 非浏览器客户端（无 Origin）不受影响
        plain = rpc(client, None, "initialize", init_params())
        assert plain.status_code == 401


def test_http_required_scopes_enforced(settings, verifier, rsa_pem):
    cfg = replace(settings, required_scopes=["mcp:read"])
    app = create_app(cfg, token_verifier=verifier)
    claims = base_claims()
    claims.pop("scope")
    no_scope = sign_token(rsa_pem, claims)
    with_scope = sign_token(rsa_pem, base_claims(scope="openid mcp:read"))
    with TestClient(app) as client:
        refused = rpc(client, no_scope, "initialize", init_params())
        assert refused.status_code == 403
        assert "insufficient_scope" in refused.headers.get("www-authenticate", "")
        allowed = rpc(client, with_scope, "initialize", init_params())
        assert allowed.status_code == 200


def test_http_resource_denied_is_audited(settings, verifier, rsa_pem):
    app = create_app(settings, token_verifier=verifier)
    token = sign_token(rsa_pem, base_claims(roles=["lanxin-app-nss"]))
    with TestClient(app) as client:
        res = rpc(client, token, "resources/read", {"uri": "lanxin://reports/latest-summary"}, 1)
        assert res.status_code == 200
        assert "无权读取该资源" in res.json()["error"]["message"]
    entries = [json.loads(line) for line in open(settings.audit_log, encoding="utf-8").read().splitlines()]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["kind"] == "resource"
    assert entry["resource"] == "lanxin://reports/latest-summary"
    assert entry["ok"] is False and entry["protocol_ok"] is False
    assert entry["error_code"] == "forbidden_resource"
    assert token not in open(settings.audit_log, encoding="utf-8").read()
