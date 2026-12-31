"""飞书多维表格变更 Webhook 鉴权、防抖合并与并发补跑测试。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from lanxin_contacts import web


def test_bitable_webhook_auth_and_coalescing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")

    calls: list[dict] = []

    def fake_runner(db_file: Path, export_file: Path, meta: dict):
        calls.append({"db": str(db_file), "export": str(export_file), "meta": dict(meta)})
        return {"source_count": 110, "added_count": 1, "updated_count": 0, "retired_count": 0}

    # 未配置秘钥时 fail-closed 返回 503
    monkeypatch.delenv("CONTACTS_BITABLE_WEBHOOK_TOKEN", raising=False)
    app_disabled = web.create_app(
        db_file=tmp_path / "c1.sqlite3",
        export_file=tmp_path / "dir1.json",
        webhook_debounce=0.05,
        webhook_sync_runner=fake_runner,
    )
    tc_dis = app_disabled.test_client()
    assert tc_dis.post("/api/v1/webhooks/bitable-sync", json={"event": "store_added"}).status_code == 503

    # 配置秘钥后严格校验 X-Webhook-Token 与 Bearer
    secret = "test-webhook-secret-token-123456"
    app = web.create_app(
        db_file=tmp_path / "c2.sqlite3",
        export_file=tmp_path / "dir2.json",
        webhook_token=secret,
        webhook_debounce=0.08,
        webhook_sync_runner=fake_runner,
    )
    tc = app.test_client()
    assert tc.post("/api/v1/webhooks/bitable-sync", json={"event": "store_added"}).status_code == 401
    assert tc.post(
        "/api/v1/webhooks/bitable-sync",
        headers={"X-Webhook-Token": "wrong-token"},
        json={"event": "store_added"},
    ).status_code == 401

    # 连续触发 3 次推送 -> 在防抖窗口内合并为 1 次同步
    for i in range(3):
        hdr = {"X-Webhook-Token": secret} if i < 2 else {"Authorization": f"Bearer {secret}"}
        r = tc.post(
            "/api/v1/webhooks/bitable-sync",
            headers=hdr,
            json={"event": "store_updated", "table": "开业门店清单", "store_code": f"MSC00{i}"},
        )
        assert r.status_code == 202
        body = r.get_json()
        assert body["ok"] is True
        assert body["status"] == "scheduled"

    sched = app.extensions["bitable_webhook_scheduler"]
    assert sched.wait_idle(timeout=3.0) is True
    assert len(calls) == 1
    assert calls[0]["meta"]["store_code"] == "MSC002"

    st = tc.get("/api/v1/webhooks/bitable-sync/status").get_json()
    assert st["ok"] is True
    assert st["enabled"] is True
    assert st["total_received"] == 3
    assert st["total_runs"] == 1
    assert st["last_result"]["added_count"] == 1


def test_bitable_webhook_reruns_when_event_arrives_mid_sync(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def blocking_runner(db_file: Path, export_file: Path, meta: dict):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            started.set()
            release.wait(timeout=3.0)
        return {"source_count": 110}

    secret = "mid-sync-secret-123456"
    app = web.create_app(
        db_file=tmp_path / "c3.sqlite3",
        export_file=tmp_path / "dir3.json",
        webhook_token=secret,
        webhook_debounce=0.03,
        webhook_sync_runner=blocking_runner,
    )
    tc = app.test_client()
    assert tc.post(
        "/api/v1/webhooks/bitable-sync",
        headers={"X-Webhook-Token": secret},
        json={"event": "store_added", "store_code": "A"},
    ).status_code == 202

    assert started.wait(timeout=2.0) is True
    # 同步执行期间再收到一次推送 -> queued_rerun，结束后自动补跑一次
    r2 = tc.post(
        "/api/v1/webhooks/bitable-sync",
        headers={"X-Webhook-Token": secret},
        json={"event": "store_updated", "store_code": "B"},
    )
    assert r2.status_code == 202
    assert r2.get_json()["status"] == "queued_rerun"
    release.set()

    sched = app.extensions["bitable_webhook_scheduler"]
    assert sched.wait_idle(timeout=3.0) is True
    assert len(calls) == 2


def test_bitable_webhook_public_under_lanxin_auth(tmp_path: Path, monkeypatch):
    """确保开启 Casdoor SSO 时 Webhook 路径位于 public_paths，仅由秘钥鉴权而非跳转登录。"""
    import sys

    auth_root = str(Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth")
    if auth_root not in sys.path:
        sys.path.insert(0, auth_root)

    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "on")
    secret = "public-webhook-secret-999"
    app = web.create_app(
        db_file=tmp_path / "c4.sqlite3",
        export_file=tmp_path / "dir4.json",
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://portal.example.invalid/contacts",
            "session_secret": "x" * 40,
        },
        webhook_token=secret,
        webhook_debounce=0.02,
        webhook_sync_runner=lambda db_f, exp_f, meta: {"source_count": 110},
    )
    tc = app.test_client()
    # 未携带 SSO cookie 但携带合法 Webhook 秘钥 -> 直接 202，不被 302 登录拦截
    r = tc.post(
        "/api/v1/webhooks/bitable-sync",
        headers={"X-Webhook-Token": secret},
        json={"event": "store_added"},
    )
    assert r.status_code == 202
    assert app.extensions["bitable_webhook_scheduler"].wait_idle(timeout=2.0) is True

    # 错误秘钥 -> 401（同样不跳转登录）
    r_bad = tc.post("/api/v1/webhooks/bitable-sync", headers={"X-Webhook-Token": "nope"})
    assert r_bad.status_code == 401
