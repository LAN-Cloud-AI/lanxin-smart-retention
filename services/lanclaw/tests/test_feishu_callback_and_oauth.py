"""LanClaw 飞书事件回调（url_verification / AES-256-CBC / 验签）、智能链接预览（url.preview.get）、
机器人菜单（application.bot.menu_v6）、WebSocket 长连接分发器及 open_id 三级反查单测。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lanxin_auth import store_groups
from lanclaw import db, directory, feishu_callback, feishu_provider, web, ws_runner


class _FakeProvider(feishu_provider.FeishuProvider):
    def __init__(self, *, phone_to_oid: dict[str, str] | None = None, icon_key: str = "img_v3_lanxin_brand"):
        super().__init__(app_id="cli_test_app", app_secret="sec_test_secret")
        self.phone_to_oid = dict(phone_to_oid or {})
        self.icon_key = icon_key
        self.upload_calls = 0
        self.sent_messages: list[dict[str, Any]] = []
        self.batch_calls: list[list[str]] = []

    def upload_image(self, image_bytes: bytes, *, filename: str = "icon-180.png", image_type: str = "message") -> str:
        self.upload_calls += 1
        if not self.icon_key:
            raise feishu_provider.FeishuProviderError("upload disabled in test")
        assert len(image_bytes) > 0
        assert image_type == "message"
        return self.icon_key

    def send_im_message(
        self,
        receive_id: str,
        *,
        receive_id_type: str = "open_id",
        msg_type: str = "text",
        content_obj: dict[str, Any],
    ) -> dict[str, Any]:
        self.sent_messages.append(
            {
                "receive_id": receive_id,
                "receive_id_type": receive_id_type,
                "msg_type": msg_type,
                "content_obj": content_obj,
            }
        )
        return {"message_id": f"om_menu_{len(self.sent_messages)}"}

    def batch_get_open_ids_by_phones(self, phones):
        plist = list(phones)
        self.batch_calls.append(plist)
        return {p: self.phone_to_oid[p] for p in plist if p in self.phone_to_oid}


def _setup_fake_hub_db(tmp_path: Path) -> Path:
    hub_db = tmp_path / "hub.sqlite3"
    conn = sqlite3.connect(str(hub_db))
    conn.executescript(
        """
        CREATE TABLE announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            content_html TEXT NOT NULL DEFAULT '',
            target_type TEXT NOT NULL DEFAULT 'all',
            target_values_json TEXT NOT NULL DEFAULT '[]',
            is_pinned INTEGER NOT NULL DEFAULT 0,
            require_popup INTEGER NOT NULL DEFAULT 0,
            push_feishu INTEGER NOT NULL DEFAULT 0,
            attachments_json TEXT NOT NULL DEFAULT '[]',
            author_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'published',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    rows = [
        (1, "五一假期服务排班公告", "<p>全员通知</p>", "all", "[]", "云朵企微管家", "published", "2026-04-28 10:00:00", "2026-04-28 10:05:00"),
        (2, "内部督导专项考核机密方案", "<p>仅督导可见</p>", "roles", '["supervisor"]', "云朵企微管家", "published", "2026-04-28 11:00:00", "2026-04-28 11:00:00"),
        (3, "定向个人薪酬与绩效沟通", "<p>仅单人可见</p>", "users", '["13800138001"]', "云朵企微管家", "published", "2026-04-28 12:00:00", "2026-04-28 12:00:00"),
        (4, "未发布全员草稿通知", "<p>草稿</p>", "all", "[]", "云朵企微管家", "draft", "2026-04-28 13:00:00", "2026-04-28 13:00:00"),
    ]
    conn.executemany(
        "INSERT INTO announcements(id, title, content_html, target_type, target_values_json, author_name, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return hub_db


def _setup_fake_store_groups(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    export_p = tmp_path / "store_groups.json"
    export_p.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "MSWH001",
                        "name": "武汉直营体验中心",
                        "full_name": "武汉云驰汽车直营服务有限公司",
                        "region": "华中区",
                        "status": "active",
                        "supervisor_name": "张督导",
                        "email": "secret-store@example.com",
                        "note": "负责人电话 13812345678",
                    }
                ],
                "segments": [],
                "store_mappings": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_GROUPS_EXPORT_PATH", str(export_p))
    monkeypatch.delenv("LANXIN_GROUPS_DISABLE", raising=False)
    store_groups.reset_cache()
    return export_p


def test_url_verification_aes_decryption_and_signature_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    feishu_provider.clear_brand_icon_cache()
    monkeypatch.setenv("LANCLAW_FEISHU_VERIFICATION_TOKEN", "vtok_secret_123")
    monkeypatch.setenv("LANCLAW_FEISHU_ENCRYPT_KEY", "ekey_secret_456")
    prov = _FakeProvider()
    app = web.create_app(
        tmp_path / "hc.sqlite3",
        provider=prov,
        auth_overrides={
            "default_mode": "on",
            "mode": "on",
            "login_mode": "feishu_otp",
            "sso_secret": "S" * 48,
        },
    )
    client = app.test_client()

    # 1) 配置了 Encrypt Key 时，明文请求直接拒绝 403
    r_plain = client.post(
        "/feishu/callback",
        data=json.dumps({"type": "url_verification", "token": "vtok_secret_123", "challenge": "abc"}),
        content_type="application/json",
    )
    assert r_plain.status_code == 403

    # 2) 合法 AES-256-CBC 加密 + 正确 X-Lark-Signature 握手成功返回 challenge（绕过 SSO Cookie 拦截）
    inner = {"type": "url_verification", "token": "vtok_secret_123", "challenge": "chal_xyz_999"}
    enc = feishu_callback.encrypt_event_payload(inner, "ekey_secret_456")
    raw_body = json.dumps({"encrypt": enc}).encode("utf-8")
    ts, nonce = "1760000100", "nonce_88"
    sig = feishu_callback.compute_lark_signature(ts, nonce, "ekey_secret_456", raw_body)

    r_ok = client.post(
        "/feishu/callback",
        data=raw_body,
        content_type="application/json",
        headers={
            "X-Lark-Request-Timestamp": ts,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": sig,
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json() == {"challenge": "chal_xyz_999"}

    # 3) 错误 X-Lark-Signature 拒绝 403
    r_bad_sig = client.post(
        "/feishu/callback",
        data=raw_body,
        content_type="application/json",
        headers={
            "X-Lark-Request-Timestamp": ts,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": "0" * 64,
        },
    )
    assert r_bad_sig.status_code == 403

    # 4) 错误 Verification Token 拒绝 403
    bad_tok_enc = feishu_callback.encrypt_event_payload(
        {"type": "url_verification", "token": "wrong_tok", "challenge": "c"},
        "ekey_secret_456",
    )
    raw_bad_tok = json.dumps({"encrypt": bad_tok_enc}).encode("utf-8")
    sig_bad_tok = feishu_callback.compute_lark_signature(ts, nonce, "ekey_secret_456", raw_bad_tok)
    r_bad_tok = client.post(
        "/feishu/callback",
        data=raw_bad_tok,
        content_type="application/json",
        headers={"X-Lark-Request-Timestamp": ts, "X-Lark-Request-Nonce": nonce, "X-Lark-Signature": sig_bad_tok},
    )
    assert r_bad_tok.status_code == 403


def test_brand_icon_upload_cache_and_url_preview_all_routes_zero_pii(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    feishu_provider.clear_brand_icon_cache()
    hub_db = _setup_fake_hub_db(tmp_path)
    _setup_fake_store_groups(monkeypatch, tmp_path)
    monkeypatch.delenv("LANCLAW_FEISHU_ENCRYPT_KEY", raising=False)
    monkeypatch.setenv("LANCLAW_FEISHU_VERIFICATION_TOKEN", "vtok_preview")

    prov = _FakeProvider(icon_key="img_v3_lanxin_blue_180")
    hc_db = tmp_path / "hc.sqlite3"
    app = web.create_app(hc_db, provider=prov)
    app.config["HUB_DB"] = str(hub_db)
    client = app.test_client()

    # 1) 门店详情预览（覆盖多系统前缀 + 蓝标缓存 + 绝不泄露手机号/邮箱）
    t0 = time.perf_counter()
    r_store = client.post(
        "/feishu/callback",
        json={
            "header": {"event_type": "url.preview.get", "token": "vtok_preview"},
            "event": {"context": {"url": "https://portal.example.invalid/segments/stores/MSWH001"}},
        },
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert r_store.status_code == 200
    assert elapsed_ms < 250.0  # 包含首次 Flask 请求与测试桩初始化
    body_store = r_store.get_json()
    assert body_store["inline"]["image_key"] == "img_v3_lanxin_blue_180"
    assert "武汉直营体验中心" in body_store["inline"]["i18n_title"]["zh_cn"]
    assert "门店与用户分群" in body_store["inline"]["i18n_title"]["zh_cn"]
    assert body_store["card"]["type"] == "raw"
    card_str = json.dumps(body_store["card"]["data"], ensure_ascii=False)
    assert "华中区" in card_str and "在网营业" in card_str and "张督导" in card_str
    assert "13812345678" not in card_str and "secret-store@example.com" not in card_str
    assert prov.upload_calls == 1

    # 清除进程内存缓存后再次调用，应直接命中 kv_cache 不再重复上传
    feishu_provider.clear_brand_icon_cache()
    r_store2 = client.post(
        "/feishu/callback",
        json={
            "header": {"event_type": "url.preview.get", "token": "vtok_preview"},
            "event": {"context": {"url": "https://store-timeout-cleaner.example.invalid/stores/MSWH001"}},
        },
    )
    assert r_store2.status_code == 200
    assert prov.upload_calls == 1
    assert "企业微信管理" in r_store2.get_json()["inline"]["title"]

    # 2) 车辆 / 车主路由：严格零 PII（不含 VIN、姓名、手机号）
    p_veh = feishu_callback.build_url_preview(
        "https://portal.example.invalid/segments/vehicles/LDP99999999999999",
        hub_db_path=str(hub_db),
    )
    assert p_veh["inline"]["title"] == "兰芯智能保客 · 车辆档案"
    assert "LDP99999999999999" not in p_veh["inline"]["title"]
    assert "LDP99999999999999" not in json.dumps(p_veh["card"]["data"]["elements"][0], ensure_ascii=False)

    p_own = feishu_callback.build_url_preview(
        "https://portal.example.invalid/segments/owners/OWN_SENSITIVE_13800138000",
        hub_db_path=str(hub_db),
    )
    assert p_own["inline"]["title"] == "兰芯智能保客 · 车主档案"
    assert "OWN_SENSITIVE" not in p_own["inline"]["title"]

    # 3) 公告安全隔离：仅 status='published' AND target_type='all' 返回真实标题，定向/草稿一律泛化回退
    p_pub = feishu_callback.build_url_preview(
        "https://portal.example.invalid/announcements/1",
        hub_db_path=str(hub_db),
    )
    assert "五一假期服务排班公告" in p_pub["inline"]["title"]
    assert "云朵企微管家" in json.dumps(p_pub["card"]["data"], ensure_ascii=False)

    for private_id, forbidden_kw in (
        (2, "内部督导专项考核机密方案"),
        (3, "定向个人薪酬与绩效沟通"),
        (4, "未发布全员草稿通知"),
        (999, "不存在"),
    ):
        p_priv = feishu_callback.build_url_preview(
            f"https://portal.example.invalid/announcements/{private_id}",
            hub_db_path=str(hub_db),
        )
        assert p_priv["inline"]["title"] == "兰芯智能保客 · 系统公告"
        assert forbidden_kw not in json.dumps(p_priv, ensure_ascii=False)

    # 4) 覆盖全部 10 大系统、权限申请审批与旧域名，并验证纯构建延迟 < 50ms
    cases = [
        ("https://portal.example.invalid/", "工作台首页"),
        ("http://127.0.0.1:9004/", "工作台首页"),
        ("https://portal.example.invalid/dms/", "DMS 数据同步控制台"),
        ("https://portal.example.invalid/contacts/", "兰芯联络人"),
        ("https://portal.example.invalid/segments/entities", "门店名录"),
        ("https://portal.example.invalid/segments/cohorts", "用户分群"),
        ("https://portal.example.invalid/segments/mappings", "门店关联"),
        ("https://portal.example.invalid/lanclaw/", "LanClaw 云爪通知中心"),
        ("https://portal.example.invalid/timeout/", "企业微信管理"),
        ("https://portal.example.invalid/report/", "区域报表"),
        ("https://portal.example.invalid/nss/", "NSS 问卷提醒"),
        ("https://portal.example.invalid/accident/", "事故车提醒"),
        ("https://portal.example.invalid/vip/", "VIP 保养提醒"),
        ("https://portal.example.invalid/announcements", "公告中心"),
        ("https://portal.example.invalid/admin/accounts", "权限与账号管理"),
        ("https://portal.example.invalid/access-requests", "权限申请"),
        ("https://portal.example.invalid/admin/access-requests/7/quick-action", "权限申请审批"),
        ("https://portal.example.invalid/report/admin/exemptions", "区域报表豁免审批"),
        ("https://lanxin-after-sales-report.example.invalid/admin/exclusions", "区域报表剔除审批"),
    ]
    t_start = time.perf_counter()
    for target_u, expect_kw in cases:
        res = feishu_callback.build_url_preview(target_u, hub_db_path=str(hub_db))
        assert expect_kw in res["inline"]["title"], (target_u, res["inline"]["title"])
        assert res["card"]["type"] == "raw"
    avg_ms = (time.perf_counter() - t_start) * 1000.0 / len(cases)
    assert avg_ms < 50.0


def test_bot_menu_callback_and_ws_runner_dispatcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("LANCLAW_FEISHU_ENCRYPT_KEY", raising=False)
    monkeypatch.setenv("LANCLAW_FEISHU_VERIFICATION_TOKEN", "vtok_menu")

    # 检查 BOT_MENU_SPEC 3 栏完整性（核心中台含第 5 项：兰芯保客 MCP）
    assert [c["name"] for c in feishu_callback.BOT_MENU_SPEC] == ["工作台首页", "业务应用", "核心中台"]
    platform_subs = feishu_callback.BOT_MENU_SPEC[2]["sub_menus"]
    assert len(platform_subs) == 5
    assert platform_subs[4]["key"] == "mid_mcp"
    assert platform_subs[4]["name"] == "兰芯保客 MCP"
    assert platform_subs[4]["url"] == "http://127.0.0.1:9014/docs"
    all_urls = {it["url"] for col in feishu_callback.BOT_MENU_SPEC for it in col["sub_menus"]}
    for must in ("/timeout/", "/report/", "/nss/", "/accident/", "/vip/", "/dms/", "/contacts/", "/segments/entities", "/lanclaw/", "DAQpdHOlooUWbCxVX5nc6BchnAe"):
        assert any(u.endswith(must) for u in all_urls)

    # 验证 LANXIN_MCP_DOC_URL 环境变量动态覆盖 mid_mcp 与 menu_platform 卡片按钮链接
    monkeypatch.setenv("LANXIN_MCP_DOC_URL", "https://feishu.example.invalid/docx/OverrideMcpDoc")
    assert "OverrideMcpDoc" in json.dumps(feishu_callback.build_bot_menu_card("mid_mcp"), ensure_ascii=False)
    assert "OverrideMcpDoc" in json.dumps(feishu_callback.build_bot_menu_card("menu_platform"), ensure_ascii=False)
    monkeypatch.delenv("LANXIN_MCP_DOC_URL", raising=False)
    assert "DAQpdHOlooUWbCxVX5nc6BchnAe" in json.dumps(feishu_callback.build_bot_menu_card("mid_mcp"), ensure_ascii=False)

    prov = _FakeProvider()
    app = web.create_app(tmp_path / "hc.sqlite3", provider=prov)
    client = app.test_client()

    # HTTP 回调触发 application.bot.menu_v6
    r = client.post(
        "/feishu/callback",
        json={
            "header": {"event_type": "application.bot.menu_v6", "token": "vtok_menu"},
            "event": {
                "event_key": "app_report",
                "operator": {"operator_id": {"open_id": "ou_staff_01"}},
            },
        },
    )
    assert r.status_code == 200
    assert r.get_json()["sent"] is True
    assert len(prov.sent_messages) == 1
    msg = prov.sent_messages[0]
    assert msg["receive_id"] == "ou_staff_01" and msg["msg_type"] == "interactive"
    card_json = json.dumps(msg["content_obj"], ensure_ascii=False)
    assert "区域报表" in card_json and "multi_url" in card_json and "/report/" in card_json

    # 验证 ws_runner.build_ws_event_handler 可注册并复用同一处理器
    registered: dict[str, Any] = {}

    class _FakeBuilder:
        def register_p2_url_preview_get(self, fn):
            registered["preview"] = fn
            return self

        def register_p2_application_bot_menu_v6(self, fn):
            registered["menu"] = fn
            return self

        def build(self):
            return registered

    fake_lark = SimpleNamespace(
        EventDispatcherHandler=SimpleNamespace(builder=lambda ek, vt: _FakeBuilder()),
    )
    built = ws_runner.build_ws_event_handler(
        lark_mod=fake_lark,
        provider=prov,
        db_file=str(tmp_path / "hc.sqlite3"),
    )
    assert "preview" in built and "menu" in built

    preview_res = built["preview"](SimpleNamespace(event=SimpleNamespace(context=SimpleNamespace(url="https://portal.example.invalid/contacts/"))))
    assert "兰芯联络人" in preview_res["inline"]["title"]

    built["menu"](
        SimpleNamespace(
            event=SimpleNamespace(
                event_key="mid_segments",
                operator=SimpleNamespace(operator_id=SimpleNamespace(open_id="ou_ws_user")),
            )
        )
    )
    assert len(prov.sent_messages) == 2
    assert prov.sent_messages[-1]["receive_id"] == "ou_ws_user"
    assert "/segments/entities" in json.dumps(prov.sent_messages[-1]["content_obj"], ensure_ascii=False)


def test_resolve_open_id_three_tiers_and_zero_false_positive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "svc-tok-secret")
    # 隔离目录来源到临时 store_directory.json
    dir_json = tmp_path / "store_directory.json"
    dir_json.write_text(
        json.dumps(
            {
                "supervisors": [
                    {"name": "赵督导", "phone": "13800138002", "open_id": "ou_tier2_dir", "region": "华东区"},
                ],
                "stores": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(dir_json))
    monkeypatch.setenv("LANXIN_CONTACTS_DB", str(tmp_path / "missing_contacts.sqlite3"))
    monkeypatch.setenv("LANXIN_CASDOOR_DB", str(tmp_path / "missing_casdoor.db"))
    monkeypatch.setenv("LANCLAW_RECIPIENT_FILES", str(tmp_path / "missing_recips.json"))

    prov = _FakeProvider(
        phone_to_oid={
            "13800138003": "ou_tier3_verified",
            "13800138004": "ou_someone_else",
        }
    )
    hc_db = tmp_path / "hc.sqlite3"
    conn = db.connect(hc_db)
    directory.upsert_phone_cache(conn, "13800138001", "ou_tier1_cache", "云朵企微管家")
    conn.close()

    app = web.create_app(
        hc_db,
        provider=prov,
        auth_overrides={
            "default_mode": "on",
            "mode": "on",
            "login_mode": "feishu_otp",
            "sso_secret": "S" * 48,
        },
    )
    client = app.test_client()
    auth_hdr = {"Authorization": "Bearer svc-tok-secret"}

    # 未携带服务令牌被拒 401
    r_unauth = client.post("/api/v1/auth/resolve-open-id", json={"open_id": "ou_tier1_cache"})
    assert r_unauth.status_code == 401

    # Tier 1: phone_cache 命中
    r1 = client.post("/api/v1/auth/resolve-open-id", json={"open_id": "ou_tier1_cache", "name": "云朵企微管家"}, headers=auth_hdr)
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["ok"] is True and d1["found"] is True and d1["phone"] == "13800138001" and d1["source"] == "phone_cache"

    # Tier 2: 新增至 store_directory.json（尚未写入 phone_cache）-> 统一目录实时命中并回填 phone_cache
    dir_json.write_text(
        json.dumps(
            {
                "supervisors": [
                    {"name": "赵督导", "phone": "13800138002", "open_id": "ou_tier2_dir", "region": "华东区"},
                    {"name": "孙督导", "phone": "13800138005", "open_id": "ou_tier2_fresh", "region": "西南区"},
                ],
                "stores": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    r2 = client.post("/api/v1/auth/resolve-open-id", json={"open_id": "ou_tier2_fresh", "name": "孙督导"}, headers=auth_hdr)
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["found"] is True and d2["phone"] == "13800138005" and d2["source"] == "directory"
    # 回填后二次查询直接命中 phone_cache
    r2_again = client.post("/api/v1/auth/resolve-open-id", json={"open_id": "ou_tier2_fresh"}, headers=auth_hdr)
    assert r2_again.get_json()["source"] == "phone_cache"

    # Tier 3: candidate_phones 经 batch_get_id 权威验真 returned_open_id == open_id
    r3 = client.post(
        "/api/v1/auth/resolve-open-id",
        json={"open_id": "ou_tier3_verified", "name": "陈同事", "candidate_phones": ["13800138004", "13800138003"]},
        headers=auth_hdr,
    )
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3["found"] is True and d3["phone"] == "13800138003" and d3["source"] == "feishu_batch_get_id"
    # 验真命中已写回 phone_cache，二次调用直接走 phone_cache
    r3_again = client.post("/api/v1/auth/resolve-open-id", json={"open_id": "ou_tier3_verified"}, headers=auth_hdr)
    assert r3_again.get_json()["source"] == "phone_cache"

    # 绝不假阳性：候选手机号返回不同 open_id 时返回 found=False, phone=""
    r4 = client.post(
        "/api/v1/auth/resolve-open-id",
        json={"open_id": "ou_brand_new_staff", "name": "重名新员工", "candidate_phones": ["13800138004"]},
        headers=auth_hdr,
    )
    assert r4.status_code == 200
    d4 = r4.get_json()
    assert d4["ok"] is True and d4["found"] is False and d4["phone"] == ""


def test_send_auth_otp_scene_whitelist_and_zero_notify_logs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from lanclaw import service

    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "svc-tok-otp")
    prov = _FakeProvider(phone_to_oid={"13800138001": "ou_staff_otp_01"})
    hc_db = tmp_path / "hc_otp.sqlite3"
    conn = db.connect(hc_db)
    directory.upsert_phone_cache(conn, "13800138001", "ou_staff_otp_01", "林测试")

    cases = [
        ("login", "登录验证码"),
        ("change_password", "修改密码验证码"),
        ("bind_phone", "更换绑定手机号验证码"),
        ("evil_injected_scene <script>", "登录验证码"),
        ("", "登录验证码"),
    ]
    for scene_in, expected_label in cases:
        st, body = service.send_auth_otp(
            conn,
            {"phone": "13800138001", "code": "654321", "ttl_minutes": 5, "scene": scene_in},
            provider=prov,
        )
        assert st == 200 and body["ok"] is True and body["open_id"] == "ou_staff_otp_01"
        card = prov.sent_messages[-1]["content_obj"]
        assert card["header"]["title"]["content"] == f"兰芯智能保客 · {expected_label}"
        body_md = card["elements"][0]["text"]["content"]
        assert f"您的{expected_label}为：" in body_md
        assert "evil_injected_scene" not in json.dumps(card, ensure_ascii=False)

    # 严格不写入 notify_logs，不泄露明文验证码
    log_cnt = conn.execute("SELECT COUNT(*) FROM notify_logs").fetchone()[0]
    assert log_cnt == 0
    conn.close()
