"""LanClaw 云爪通知中心端到端单元测试：统一发送接口、每日×各系统人数统计、日志筛选、Excel 导出、历史回填与 AGENTS.md 校验。"""

from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import openpyxl
import pytest

from lanxin_auth import userbar
from lanxin_auth.feishu_todo import FeishuTodoResult
from lanclaw import backfill, db, service
from lanclaw.feishu_provider import FeishuProvider
from lanclaw.web import create_app


class FakeFeishuProvider(FeishuProvider):
    def __init__(self) -> None:
        super().__init__("cli_fake_id", "fake_secret")
        self.sent_im: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.webhooks: list[dict[str, Any]] = []
        self.patched_cards: list[dict[str, Any]] = []
        self.todos: list[dict[str, Any]] = []
        self.phone_map = {
            "13800138001": "ou_person_1",
            "13800138002": "ou_person_2",
            "13800138003": "ou_person_3",
        }
        self.profile_names = {
            "ou_person_1": "张飞书",
            "ou_person_2": "李飞书",
            "ou_person_3": "王飞书",
        }
        self._seq = 0

    def get_user_profile(self, open_id: str, *, conn=None, phone: str = "") -> dict[str, Any]:
        nm = self.profile_names.get(open_id, "")
        if conn is not None and phone and nm:
            from lanclaw import config as _cfg
            with conn:
                conn.execute(
                    "INSERT INTO phone_cache(phone, open_id, name, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(phone) DO UPDATE SET open_id=excluded.open_id, name=excluded.name, updated_at=excluded.updated_at",
                    (phone, open_id, nm, _cfg.beijing_now_str()),
                )
        return {"open_id": open_id, "name": nm, "user": {"name": nm}}

    def resolve_phones(self, conn, phones: Sequence[str], *, use_cache: bool = True) -> dict[str, str]:
        out = {}
        for p in phones:
            digits = "".join(c for c in str(p) if c.isdigit())[-11:]
            if digits in self.phone_map:
                out[digits] = self.phone_map[digits]
        return out

    def send_im_message(self, receive_id: str, *, receive_id_type: str = "open_id", msg_type: str = "text", content_obj: dict[str, Any]) -> dict[str, Any]:
        if receive_id == "ou_fail":
            raise RuntimeError("模拟飞书发送拒绝")
        self._seq += 1
        rec = {"receive_id": receive_id, "receive_id_type": receive_id_type, "msg_type": msg_type, "content": content_obj}
        self.sent_im.append(rec)
        return {"message_id": f"om_msg_{self._seq}"}

    def upload_and_send_file(self, receive_id: str, *, file_name: str, file_bytes: bytes, receive_id_type: str = "open_id") -> dict[str, Any]:
        self._seq += 1
        self.sent_files.append({"receive_id": receive_id, "file_name": file_name, "size": len(file_bytes)})
        return {"message_id": f"om_file_{self._seq}"}

    def patch_card(self, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
        self.patched_cards.append({"message_id": message_id, "card": card})
        return {"message_id": message_id}

    def post_webhook(self, webhook_url: str, card_or_payload: dict[str, Any]) -> dict[str, Any]:
        self.webhooks.append({"url": webhook_url, "payload": card_or_payload})
        return {"code": 0}

    def execute_todo(self, todo_spec: dict[str, Any], *, dry_run: bool = False) -> FeishuTodoResult:
        if dry_run:
            return FeishuTodoResult(ok=True, action="dry_run")
        self._seq += 1
        self.todos.append(todo_spec)
        act = str(todo_spec.get("action") or "create")
        if act == "complete":
            return FeishuTodoResult(ok=True, task_guid=str(todo_spec.get("task_guid") or ""), action="completed")
        guid = str(todo_spec.get("existing_task_guid") or f"guid_todo_{self._seq}")
        return FeishuTodoResult(ok=True, task_guid=guid, action="updated" if todo_spec.get("existing_task_guid") else "created")


@pytest.fixture
def env_app(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "test-lanclaw-token-00001")
    prov = FakeFeishuProvider()
    db_file = tmp_path / "lanclaw_test.sqlite3"
    app = create_app(db_file, provider=prov)
    app.config["TESTING"] = True
    return app, prov, db_file


def _auth_hdr() -> dict[str, str]:
    return {"Authorization": "Bearer test-lanclaw-token-00001"}


def test_unified_api_auth_and_all_channels(env_app):
    app, prov, _ = env_app
    c = app.test_client()

    # 未携带服务令牌通过代理访问时必须拒绝 401
    r_unauth = c.post(
        "/api/v1/notify/send",
        json={"system_id": "vip", "text": "hello"},
        headers={"X-Forwarded-For": "203.0.113.9"},
    )
    assert r_unauth.status_code == 401

    # 1) both 模式（手机号自动解析 + 交互卡片 + 飞书待办）
    r_both = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "vip",
            "channel": "both",
            "scene": "VIP 客户保养提醒",
            "phone": "13800138001",
            "recipient_name": "张督导",
            "recipient_role": "supervisor",
            "region": "华中区",
            "store_name": "武汉光谷用户中心",
            "biz_key": "TK001",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": "VIP 保养招揽提醒"}},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "**客户**：王先生"}}],
            },
            "todo": {"action": "upsert", "summary": "跟进王先生首保", "due_at": "2026-12-29 18:00:00"},
        },
    )
    assert r_both.status_code == 200
    b_data = r_both.get_json()
    assert b_data["ok"] is True
    assert b_data["notify_ok"] is True and b_data["todo_ok"] is True
    assert b_data["open_id"] == "ou_person_1"
    assert b_data["task_guid"].startswith("guid_todo_")

    # 2) 同日同系统给同一人张督导再发 1 条文本通知（去重人数仍应为 1，条数为 2）
    r_dup = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "vip",
            "channel": "notify",
            "sub_type": "text",
            "scene": "VIP 二次提醒",
            "open_id": "ou_person_1",
            "recipient_name": "张督导",
            "recipient_role": "supervisor",
            "text": "二次跟进提醒",
        },
    )
    assert r_dup.status_code == 200

    # 3) 给第 2 个人发文件附件（accident 系统）
    r_file = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "accident-vehicle-reminder",
            "channel": "notify",
            "sub_type": "file",
            "open_id": "ou_person_2",
            "recipient_name": "李经理",
            "recipient_role": "store",
            "file_name": "daily.xlsx",
            "file_b64": base64.b64encode(b"fake-xlsx-bytes").decode("ascii"),
        },
    )
    assert r_file.status_code == 200
    assert len(prov.sent_files) == 1

    # 4) 待办自动闭环完成（不应虚增新发待办人数，应计入待办闭环数）
    r_comp = c.post(
        "/api/v1/notify/todo/complete",
        headers=_auth_hdr(),
        json={"system_id": "vip", "task_guid": b_data["task_guid"], "biz_key": "TK001"},
    )
    assert r_comp.status_code == 200

    # 5) dry_run 演练记录（应写入日志但不计入正式统计人数）
    r_dry = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "vip",
            "channel": "both",
            "dry_run": True,
            "phone": "13800138003",
            "recipient_name": "演练用户",
            "title": "演练通知",
            "text": "不计入正式统计",
        },
    )
    assert r_dry.status_code == 200

    # 6) 校验每日 × 各系统统计精度
    stats = c.get("/api/v1/stats").get_json()
    vip_row = next(r for r in stats["daily_system_rows"] if r["system_id"] == "vip")
    assert vip_row["notify_people"] == 1
    assert vip_row["notify_count"] == 2
    assert vip_row["todo_people"] == 1
    assert vip_row["todo_count"] == 1
    assert vip_row["todo_completed"] == 1

    acc_row = next(r for r in stats["daily_system_rows"] if r["system_id"] == "accident")
    assert acc_row["notify_people"] == 1
    assert acc_row["notify_count"] == 1
    assert acc_row["todo_people"] == 0

    # 7) 多维筛选验证
    logs_todo = c.get("/api/v1/logs?system=vip&channel=todo").get_json()
    assert logs_todo["total"] == 3  # create + complete + dry_run
    logs_dry = c.get("/api/v1/logs?status=dry_run").get_json()
    assert logs_dry["total"] == 2
    logs_kw = c.get("/api/v1/logs?q=武汉光谷").get_json()
    assert logs_kw["total"] == 3  # notify + todo_create + 关联门店的 todo_complete

    # 8) Excel 导出校验
    xlsx_resp = c.get("/export/stats.xlsx")
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.data))
    assert "每日各系统统计" in wb.sheetnames
    assert "按系统汇总" in wb.sheetnames

    logs_xlsx = c.get("/export/logs.xlsx")
    assert logs_xlsx.status_code == 200
    wb2 = openpyxl.load_workbook(io.BytesIO(logs_xlsx.data))
    assert wb2.active.max_row >= 6


def test_backfill_is_strictly_idempotent(tmp_path: Path):
    ws = tmp_path / "ws"
    nss_data = ws / "NSS_Questionnaire_Reminder" / "data"
    nss_data.mkdir(parents=True)
    (nss_data / "sent_log.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "key": "VIN001:2026-12-28",
                        "vin": "LDP91700000000001",
                        "sent_at": "2026-12-28T09:00:05+08:00",
                        "store": "北京中心店",
                        "region": "华北区",
                        "recipients": [{"name": "赵经理", "open_id": "ou_zhao", "role": "manager", "task_guid": "g1"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    conn = db.connect(tmp_path / "bf.sqlite3")
    first = backfill.run_backfill(conn, workspace_root=ws)
    assert first["nss"] == 2  # 1 notify + 1 todo
    second = backfill.run_backfill(conn, workspace_root=ws)
    assert second["nss"] == 0  # 重复执行幂等零新增
    assert conn.execute("SELECT COUNT(*) FROM notify_logs").fetchone()[0] == 2
    conn.close()


def test_all_console_pages_follow_agents_md_and_dock_userbar(env_app):
    app, _, _ = env_app
    c = app.test_client()

    sess = SimpleNamespace(display="测试管理员", name="admin", role="admin", ga=True, via="session")
    cfg = SimpleNamespace(account_url="/account")
    bar = userbar.userbar_html(sess, cfg, mode="on", accounts_url="/admin/accounts")

    for path in ("/", "/logs", "/systems"):
        resp = c.get(path)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "" not in html and "" not in html
        assert "position: sticky; top: 0;" in html
        assert "padding: 24px;" in html
        assert "padding: 7px 38px 7px 12px; line-height: 20px;" in html

        # 校验 userbar 服务端内嵌于顶栏 .ant-header 内部而非悬浮
        injected = userbar.inject(html, bar)
        h_start = injected.find('<header class="ant-header">')
        h_end = injected.find("</header>", h_start)
        ub_pos = injected.find('id="lanxin-userbar" class="ub-docked"')
        assert h_start != -1 and h_start < ub_pos < h_end, f"{path} userbar not docked inside header"

        # 校验可见文案遵守 AGENTS.md 四不写
        visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
        visible = re.sub(r"<[^>]+>", " ", visible)
        for forbidden in (
            "slug",
            "QT_USERID",
            "room_id",
            "chat_id",
            "external_userid",
            "open_id",
            "full_sync",
            "CSRF",
            "SQLite",
            "JSON",
            "Playwright",
            "Chromium",
            "爬虫",
            "爬取",
            "已脱敏",
            "系统自动同步",
        ):
            assert forbidden not in visible, f"{path} leaked forbidden term: {forbidden}"


def test_lanclaw_api_error_paths_and_boundary_filters(env_app):
    app, _, _ = env_app
    c = app.test_client()

    # 1) 缺少有效接收标识（空手机号 / 未命中飞书通讯录手机号）
    r_missing = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={"system_id": "nss", "channel": "notify", "phone": "19999999999", "text": "未绑定"},
    )
    assert r_missing.status_code in (200, 400, 502)
    assert r_missing.get_json()["ok"] is False

    # 2) 下游飞书拒绝发送时，记录 failed 日志且不计入成功触达人数
    r_fail = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={"system_id": "nss", "channel": "notify", "open_id": "ou_fail", "recipient_name": "异常用户", "text": "触发异常"},
    )
    assert r_fail.get_json()["ok"] is False
    failed_logs = c.get("/api/v1/logs?system=nss&status=failed").get_json()
    assert failed_logs["total"] >= 1
    stats = c.get("/api/v1/stats?system=nss").get_json()
    assert all(r["notify_people"] == 0 for r in stats["daily_system_rows"])

    # 3) 边界日期筛选（未来区间返回 0 条且不报错）
    empty_logs = c.get("/api/v1/logs?date_from=2099-01-01&date_to=2099-01-02").get_json()
    assert empty_logs["total"] == 0 and empty_logs["logs"] == []

    # 4) 子系统规则同步注册接口与 /systems 页面展示联动（且自动过滤已下线的客户群归属规则）
    r_reg = c.put(
        "/api/v1/systems/groups/rules",
        headers=_auth_hdr(),
        json={
            "system_id": "groups",
            "system_name": "门店与用户分群",
            "manage_path": "/notifications",
            "rules": [
                {"id": "groups_unassigned_alert", "name": "未归属门店客户群认领提醒", "trigger_type": "unassigned_group_detected", "enabled": True, "delivery_mode": "both"},
                {"id": "r1", "name": "待关联门店名称提醒", "trigger_type": "unmapped_store_detected", "enabled": True, "delivery_mode": "both"},
                {"id": "r2", "name": "停用规则", "trigger_type": "segment_updated", "enabled": False, "delivery_mode": "notify"},
            ],
        },
    )
    assert r_reg.status_code == 200 and r_reg.get_json()["ok"] is True
    assert [r["id"] for r in r_reg.get_json()["rules"]] == ["r1", "r2"]
    sys_html = c.get("/systems").get_data(as_text=True)
    assert "门店与用户分群" in sys_html
    assert "未归属门店客户群认领提醒" not in sys_html


def test_sso_on_mode_service_token_and_browser_admin_auth(tmp_path: Path, monkeypatch):
    import time

    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "prod-lanclaw-service-token-999")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW", "on")
    monkeypatch.setenv("LANXIN_AUTH_ISSUER", "https://sso.example.invalid")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_ID", "cid-test")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_SECRET", "csec-test")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW_BASE_URL", "https://portal.example.invalid/lanclaw")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW_SESSION_SECRET", "s" * 48)

    prov = FakeFeishuProvider()
    app = create_app(tmp_path / "lanclaw_sso_on.sqlite3", provider=prov)
    app.config["TESTING"] = True
    c = app.test_client()
    auth_ext = app.extensions["lanxin_auth"]

    # 1) 匿名外部请求访问 /api/v1/logs, /api/v1/stats, /api/v1/notify/send 均返回 401
    ext_hdr = {"X-Forwarded-For": "203.0.113.10"}
    assert c.get("/api/v1/logs", headers=ext_hdr).status_code == 401
    assert c.get("/api/v1/stats", headers=ext_hdr).status_code == 401
    assert c.post("/api/v1/notify/send", json={"system_id": "vip", "text": "x"}, headers=ext_hdr).status_code == 401

    # 2) 子系统携带 LANXIN_LANCLAW_TOKEN 访问 /api/v1/notify/send 与 /api/v1/logs 必须 200
    svc_hdr = {"Authorization": "Bearer prod-lanclaw-service-token-999"}
    r_send = c.post(
        "/api/v1/notify/send",
        headers=svc_hdr,
        json={
            "system_id": "vip",
            "channel": "both",
            "phone": "13800138001",
            "recipient_name": "张督导",
            "recipient_role": "supervisor",
            "store_name": "武汉光谷店",
            "biz_key": "TK-SSO-1",
            "title": "保养提醒",
            "text": "请跟进",
            "todo": {"action": "create", "summary": "跟进王先生"},
        },
    )
    assert r_send.status_code == 200
    sent_data = r_send.get_json()
    msg_id = sent_data["message_id"]
    t_guid = sent_data["task_guid"]

    r_logs = c.get("/api/v1/logs?system=vip&limit=12", headers=svc_hdr)
    assert r_logs.status_code == 200
    logs_json = r_logs.get_json()
    assert logs_json["total"] == 2
    assert logs_json["summary"]["people_7d"] == 1
    assert logs_json["summary"]["notify_people_7d"] == 1
    assert logs_json["summary"]["todo_people_7d"] == 1

    # 3) 卡片 patch 与不传 system_id 的 todo complete 自动反查继承原系统与门店信息，且 card_patch 不虚增通知条数
    r_patch = c.post("/api/v1/notify/card/patch", headers=svc_hdr, json={"message_id": msg_id, "card": {"header": {"title": {"content": "已确认"}}}})
    assert r_patch.status_code == 200
    r_comp_no_sys = c.post("/api/v1/notify/todo/complete", headers=svc_hdr, json={"task_guid": t_guid})
    assert r_comp_no_sys.status_code == 200
    r_comp_dry = c.post("/api/v1/notify/todo/complete", headers=svc_hdr, json={"task_guid": t_guid, "dry_run": True})
    assert r_comp_dry.status_code == 200

    stats_vip = c.get("/api/v1/stats?system=vip", headers=svc_hdr).get_json()
    assert stats_vip["range"]["notify_count"] == 1
    assert stats_vip["range"]["todo_completed"] == 1  # dry_run 不计入 todo_completed
    logs_vip = c.get("/api/v1/logs?system=vip", headers=svc_hdr).get_json()
    assert logs_vip["summary"]["notify_count"] == 1  # card_patch 不计入 notify_count
    patch_row = next(x for x in logs_vip["logs"] if x["sub_type"] == "card_patch")
    assert patch_row["recipient_name"] == "张督导" and patch_row["store_name"] == "武汉光谷店"

    # 4) 浏览器已登录超级管理员（仅凭会话 Cookie，不带 Bearer Token）在 /systems 执行统一接口测试发送必须 200
    now = time.time()
    admin_ck = auth_ext._sign({
        "app": "lanclaw", "sub": "u1", "name": "admin", "dn": "超级管理员", "em": "",
        "role": "admin", "exp": now + 3600, "rv": now + 3600, "ap": ["lanclaw"], "ga": True, "gr": False, "iat": now,
    })
    c.set_cookie(auth_ext.cfg.cookie_name, admin_ck)
    r_browser_admin = c.post(
        "/api/v1/notify/send",
        headers={"Origin": "https://portal.example.invalid"},
        json={"system_id": "nss", "channel": "notify", "dry_run": True, "title": "浏览器演练", "text": "ok"},
    )
    assert r_browser_admin.status_code == 200 and r_browser_admin.get_json()["ok"] is True

    # 5) 浏览器普通只读用户（role=user）可查日志，但禁止调用 /api/v1/notify/send（已认证越权返回 403）
    user_ck = auth_ext._sign({
        "app": "lanclaw", "sub": "u2", "name": "viewer1", "dn": "普通用户", "em": "",
        "role": "user", "exp": now + 3600, "rv": now + 3600, "ap": ["lanclaw"], "ga": False, "gr": False, "iat": now,
    })
    c.set_cookie(auth_ext.cfg.cookie_name, user_ck)
    assert c.get("/api/v1/logs").status_code == 200
    assert c.post(
        "/api/v1/notify/send",
        headers={"Origin": "https://portal.example.invalid"},
        json={"system_id": "nss", "channel": "notify", "dry_run": True, "text": "forbidden"},
    ).status_code == 403
    # 普通只读用户可 GET 中心化配置与审计，但不可 PUT 修改
    assert c.get("/api/v1/configs/nss").status_code == 200
    assert c.get("/api/v1/audit").status_code == 200
    assert c.put(
        "/api/v1/configs/nss",
        headers={"Origin": "https://portal.example.invalid"},
        json={"rules": []},
    ).status_code == 403


def test_central_configs_api_audit_and_recipient_filter(env_app):
    app, _, _ = env_app
    c = app.test_client()

    # 1) PUT /api/v1/configs/<system_id> 同步自定义多条件规则 + 变更审计留痕
    r_put = c.put(
        "/api/v1/configs/nss",
        headers=_auth_hdr(),
        json={
            "system_id": "nss",
            "manage_path": "/notifications",
            "actor": "张督导",
            "change_summary": "合并提醒规则与周报通知配置",
            "audit_entry": {
                "actor": "张督导",
                "action": "update",
                "rule_id": "nss_90d_custom",
                "rule_name": "YC-7 90天回访（VIP分群）",
                "summary": "更新目标分群与待办模板",
            },
            "rules": [
                {
                    "id": "nss_90d_custom",
                    "name": "YC-7 90天回访（VIP分群）",
                    "enabled": True,
                    "delivery_mode": "both",
                    "cohort_id": "builtin-vip-owners",
                    "conditions_summary": "分群：VIP车主 · 交付后 89 天",
                },
                {
                    "id": "nss_paused",
                    "name": "临时专项回访",
                    "enabled": False,
                    "delivery_mode": "notify",
                },
            ],
        },
    )
    assert r_put.status_code == 200
    put_body = r_put.get_json()
    assert put_body["ok"] is True
    assert put_body["summary"]["total_rules"] == 2
    assert put_body["summary"]["enabled_rules"] == 1
    assert put_body["summary"]["notify_rules"] == 1
    assert put_body["summary"]["todo_rules"] == 1

    # 2) GET /api/v1/configs/nss 与 GET /api/v1/configs 与 GET /api/v1/audit 均完整回显
    r_get = c.get("/api/v1/configs/nss", headers=_auth_hdr())
    assert r_get.status_code == 200
    cfg = r_get.get_json()
    assert cfg["source"] == "registry"
    assert cfg["updated_by"] == "张督导"
    assert cfg["rules"][0]["cohort_id"] == "builtin-vip-owners"

    r_all = c.get("/api/v1/configs", headers=_auth_hdr())
    assert r_all.status_code == 200 and r_all.get_json()["count"] >= 8

    r_aud = c.get("/api/v1/audit?system=nss", headers=_auth_hdr())
    assert r_aud.status_code == 200
    aud_items = r_aud.get_json()["audit"]
    assert len(aud_items) >= 1 and aud_items[0]["actor"] == "张督导"

    # 3) /systems 页面准确展示全量规则启用态、条件摘要、发送方式与全系统变更记录
    sys_html = c.get("/systems").get_data(as_text=True)
    assert "YC-7 90天回访（VIP分群）" in sys_html
    assert "分群：VIP车主 · 交付后 89 天" in sys_html
    assert "临时专项回访" in sys_html
    assert "全系统通知规则变更记录" in sys_html
    assert "更新目标分群与待办模板" in sys_html

    # 4) /logs 与 /api/v1/logs 按接收人精确筛选
    c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={"system_id": "vip", "channel": "notify", "open_id": "ou_a", "recipient_name": "刘专员", "text": "A"},
    )
    c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={"system_id": "vip", "channel": "notify", "open_id": "ou_b", "recipient_name": "陈经理", "text": "B"},
    )
    r_rec = c.get("/api/v1/logs?recipient=刘专员", headers=_auth_hdr()).get_json()
    assert r_rec["total"] == 1 and r_rec["logs"][0]["recipient_name"] == "刘专员"
    logs_html = c.get("/logs?recipient=刘专员").get_data(as_text=True)
    assert "刘专员" in logs_html and "陈经理" not in logs_html


def test_staff_directory_aggregation_backfill_and_zero_phone_api(tmp_path: Path, monkeypatch):
    import sqlite3
    from lanclaw import directory

    # 1) 构造多源测试数据：store_directory.json + contacts.sqlite3 + phone_open_ids.json + casdoor.db
    contacts_dir = tmp_path / "contacts"
    contacts_dir.mkdir()
    export_json = contacts_dir / "store_directory.json"
    export_json.write_text(
        json.dumps(
            {
                "supervisors": [{"name": "张明督导", "phone": "13800138011", "open_id": "ou_sup_11", "region": "华东区"}],
                "stores": [
                    {
                        "store_code": "SH001",
                        "store_name": "上海用户中心",
                        "region": "华东区",
                        "managers": [{"name": "王服务经理", "phone": "13800138022", "open_id": "ou_mgr_22", "role": "store"}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # phone_open_ids.json 只有 phone -> open_id，casdoor.db 只有 phone -> display_name，二者应自动融合出完整姓名+open_id
    phone_oids = tmp_path / "phone_open_ids.json"
    phone_oids.write_text(json.dumps({"13900139033": "ou_admin_33"}, ensure_ascii=False), encoding="utf-8")

    casdoor_db = tmp_path / "casdoor.db"
    c_conn = sqlite3.connect(str(casdoor_db))
    c_conn.execute('CREATE TABLE "user" (name TEXT, display_name TEXT, phone TEXT, is_deleted INTEGER DEFAULT 0)')
    c_conn.execute('INSERT INTO "user"(name, display_name, phone, is_deleted) VALUES (?, ?, ?, 0)', ("13900139033", "刘超管", "13900139033"))
    c_conn.commit()
    c_conn.close()

    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(export_json))
    monkeypatch.setenv("LANXIN_CASDOOR_DB", str(casdoor_db))
    monkeypatch.setenv("LANCLAW_RECIPIENT_FILES", str(phone_oids))
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "dir-test-tok")

    # 2) 预先写入历史脏数据（空姓名、占位词、尾号、脱敏号、群消息占位、手机号操作人）
    db_file = tmp_path / "hc_dir.sqlite3"
    conn = db.connect(db_file)
    service.insert_log(conn, system_id="vip", channel="notify", sub_type="text", recipient_key="ou_sup_11", recipient_name="指定接收人", status="sent")
    service.insert_log(conn, system_id="vip", channel="todo", sub_type="todo_complete", recipient_key="ou_mgr_22", recipient_name="原待办接收人", status="completed")
    service.insert_log(conn, system_id="nss", channel="notify", sub_type="text", recipient_key="13900139033", recipient_name="139****9033", status="sent")
    service.insert_log(conn, system_id="cleaner", channel="notify", sub_type="chat_text", recipient_key="oc_grp_01", recipient_name="指定接收人", status="sent")
    service.insert_log(conn, system_id="accident", channel="notify", sub_type="text", recipient_key="19900001111", recipient_name="控制台测试接收人", status="sent")
    conn.execute(
        "INSERT INTO rule_audit_logs (created_at, system_id, system_name, actor, action, summary) VALUES (?, ?, ?, ?, ?, ?)",
        ("2026-12-28 10:00:00", "vip", "VIP 保养提醒", "13900139033", "update", "修改规则"),
    )
    conn.commit()
    conn.close()

    # 3) 启动 create_app 自动回填 phone_cache 与全部历史日志/审计姓名
    prov = FakeFeishuProvider()
    app = create_app(db_file, provider=prov)
    c = app.test_client()

    verify_conn = db.connect(db_file)
    pc = {r["phone"]: (r["open_id"], r["name"]) for r in verify_conn.execute("SELECT phone, open_id, name FROM phone_cache").fetchall()}
    assert pc["13800138011"] == ("ou_sup_11", "张明督导")
    assert pc["13900139033"] == ("ou_admin_33", "刘超管")

    names = [r["recipient_name"] for r in verify_conn.execute("SELECT recipient_name FROM notify_logs ORDER BY id ASC").fetchall()]
    assert names == ["张明督导", "王服务经理", "刘超管", "飞书群组", "外部测试账号"]
    aud_actor = verify_conn.execute("SELECT actor FROM rule_audit_logs LIMIT 1").fetchone()["actor"]
    assert aud_actor == "刘超管"
    verify_conn.close()

    # 4) GET /api/v1/recipients/directory 返回去重姓名目录且零手机号字段
    r_dir = c.get("/api/v1/recipients/directory", headers={"Authorization": "Bearer dir-test-tok"})
    assert r_dir.status_code == 200
    dir_body = r_dir.get_json()
    assert dir_body["ok"] is True and dir_body["count"] == 3
    raw_dir_txt = r_dir.get_data(as_text=True)
    for secret_phone in ("13800138011", "13800138022", "13900139033", "139****9033"):
        assert secret_phone not in raw_dir_txt
    assert {it["name"] for it in dir_body["items"]} == {"张明督导", "王服务经理", "刘超管"}

    # 5) Excel 导出同样全部为真实姓名，无占位词或脱敏号
    logs_xlsx = c.get("/export/logs.xlsx")
    wb = openpyxl.load_workbook(io.BytesIO(logs_xlsx.data))
    exported_names = [wb.active.cell(row=r, column=6).value for r in range(2, wb.active.max_row + 1)]
    assert "张明督导" in exported_names and "刘超管" in exported_names
    assert all("****" not in str(n) and "控制台测试接收人" not in str(n) for n in exported_names)

    # 6) 校验 3 个页面零副标题、零 sys.description、零统计口径，/systems 使用姓名选择器与 same-origin
    for path in ("/", "/logs", "/systems"):
        html = c.get(path).get_data(as_text=True)
        body_html = html.split("<body>", 1)[1]
        assert "ant-page-header-sub" not in body_html
        assert "统计口径：" not in body_html
    sys_html = c.get("/systems").get_data(as_text=True)
    assert 'id="dm-staff-search"' in sys_html
    assert 'id="dm-staff-select"' in sys_html
    assert 'id="dm-ext-fold"' in sys_html
    assert "credentials: 'same-origin'" in sys_html
    assert "ds-modal-open" in sys_html


def test_feishu_provider_resolve_phones_directory_first_and_plus86_fallback(tmp_path: Path, monkeypatch):
    contacts_json = tmp_path / "store_directory.json"
    contacts_json.write_text(
        json.dumps({"supervisors": [{"name": "周督导", "phone": "13800138088", "open_id": "ou_dir_88"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(contacts_json))
    monkeypatch.setenv("LANXIN_CASDOOR_DB", str(tmp_path / "missing_casdoor.db"))
    monkeypatch.setenv("LANCLAW_RECIPIENT_FILES", str(tmp_path / "missing.json"))

    conn = db.connect(tmp_path / "resolve_test.sqlite3")
    prov = FeishuProvider("cli_test", "sec_test")
    api_calls: list[list[str]] = []

    def fake_authed(method: str, path: str, *, params=None, payload=None, timeout=None):
        mobiles = list((payload or {}).get("mobiles") or [])
        api_calls.append(mobiles)
        # 11 位裸号不返回，+86 前缀命中
        if "+8613700137099" in mobiles:
            return {"code": 0, "data": {"user_list": [{"mobile": "+8613700137099", "user_id": "ou_plus86_99"}]}}
        return {"code": 0, "data": {"user_list": []}}

    monkeypatch.setattr(prov, "_authed_req", fake_authed)

    # 1) 目录已有号码零网络调用直接命中并写入 phone_cache
    res1 = prov.resolve_phones(conn, ["13800138088"])
    assert res1 == {"13800138088": "ou_dir_88"}
    assert api_calls == []

    # 2) 目录缺失号码：先查 11 位裸号，未命中自动重试 +86 前缀并写入 phone_cache
    res2 = prov.resolve_phones(conn, ["13700137099"])
    assert res2 == {"13700137099": "ou_plus86_99"}
    assert api_calls == [["13700137099"], ["+8613700137099"]]

    cached = conn.execute("SELECT open_id FROM phone_cache WHERE phone='13700137099'").fetchone()
    assert cached is not None and cached["open_id"] == "ou_plus86_99"
    conn.close()


def test_lanclaw_self_system_name_displays_chinese_and_backfills_legacy(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "hc-self-name-tok")
    db_file = tmp_path / "hc_self.sqlite3"
    conn = db.connect(db_file)
    # 模拟已落库的历史英文 system_name='lanclaw'
    conn.execute(
        """
        INSERT INTO notify_logs (
            created_at, log_date, system_id, system_name, scene, channel, sub_type,
            recipient_key, recipient_name, status
        ) VALUES ('2026-12-29 19:00:00', '2026-12-29', 'lanclaw', 'lanclaw', '控制台测试', 'notify', 'text', 'ou_x', '云朵企微管家', 'sent')
        """
    )
    conn.commit()
    conn.close()

    prov = FakeFeishuProvider()
    app = create_app(db_file, provider=prov)
    c = app.test_client()

    # 新写入 system_id='lanclaw' 也必须自动映射为中文「LanClaw 云爪通知中心」
    r_send = c.post(
        "/api/v1/notify/send",
        headers={"Authorization": "Bearer hc-self-name-tok"},
        json={"system_id": "lanclaw", "channel": "notify", "dry_run": True, "open_id": "ou_x", "recipient_name": "云朵企微管家", "text": "ok"},
    )
    assert r_send.status_code == 200
    logs = c.get("/api/v1/logs", headers={"Authorization": "Bearer hc-self-name-tok"}).get_json()["logs"]
    assert len(logs) == 2
    assert all(it["system_name"] == "LanClaw 云爪通知中心" for it in logs)
    logs_html = c.get("/logs").get_data(as_text=True)
    assert "LanClaw 云爪通知中心" in logs_html
    assert "<strong>lanclaw</strong>" not in logs_html


def test_directory_never_leaks_event_region_to_global_roles_and_supports_export_schema(tmp_path: Path, monkeypatch):
    # 1) store_directory.json 使用实际生产 schema：regions(列表) / code / name / service_managers
    contacts_json = tmp_path / "store_directory.json"
    contacts_json.write_text(
        json.dumps(
            {
                "supervisors": [
                    {"name": "张督导", "phone": "13800138051", "open_id": "ou_sup_51", "regions": ["华中1区", "华中2区"]},
                ],
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "武汉光谷用户中心",
                        "region": "华中1区",
                        "status": "active",
                        "service_managers": [
                            {"name": "李服务经理", "phone": "13800138052", "open_id": "ou_mgr_52"},
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2) 全国收件人来自 national_recipients.json；系统管理员来自 Casdoor lanxin-admin 角色（均无区域归属）
    import sqlite3

    casdoor_db = tmp_path / "casdoor_iso.db"
    c_conn = sqlite3.connect(str(casdoor_db))
    c_conn.execute('CREATE TABLE "user" (name TEXT, display_name TEXT, phone TEXT, is_deleted INTEGER DEFAULT 0)')
    c_conn.execute('CREATE TABLE "role" (name TEXT, users TEXT)')
    c_conn.execute('INSERT INTO "user"(name, display_name, phone, is_deleted) VALUES (?, ?, ?, 0)', ("13900139053", "云朵企微管家", "13900139053"))
    c_conn.execute('INSERT INTO "role"(name, users) VALUES (?, ?)', ("lanxin-admin", json.dumps(["lanxin/13900139053"])))
    c_conn.commit()
    c_conn.close()

    nat_json = tmp_path / "national_recipients.json"
    nat_json.write_text(
        json.dumps(
            {
                "recipients": [
                    {"name": "云朵企微管家", "phone": "13900139053", "open_id": "ou_adm_53"},
                    {"name": "林致远", "phone": "13900139054", "open_id": "ou_nat_54", "region": "全国"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(contacts_json))
    monkeypatch.setenv("LANXIN_CASDOOR_DB", str(casdoor_db))
    monkeypatch.setenv("LANCLAW_RECIPIENT_FILES", str(nat_json))
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "dir-iso-tok")

    # 3) 模拟历史 notify_logs 中给管理员/全国收件人发过带有「西北」区域与门店字段的业务通知
    db_file = tmp_path / "hc_iso.sqlite3"
    conn = db.connect(db_file)
    service.insert_log(
        conn,
        system_id="accident",
        channel="notify",
        sub_type="interactive",
        recipient_key="ou_adm_53",
        recipient_name="云朵企微管家",
        recipient_role="supervisor",
        region="西北",
        store_code="MSC001",
        store_name="西安用户中心",
        status="sent",
    )
    service.insert_log(
        conn,
        system_id="accident",
        channel="notify",
        sub_type="interactive",
        recipient_key="ou_nat_54",
        recipient_name="林致远",
        recipient_role="national",
        region="西北",
        store_code="MSC001",
        store_name="西安用户中心",
        status="sent",
    )
    conn.commit()
    conn.close()

    app = create_app(db_file, provider=FakeFeishuProvider())
    c = app.test_client()
    r = c.get("/api/v1/recipients/directory", headers={"Authorization": "Bearer dir-iso-tok"})
    assert r.status_code == 200
    by_name = {it["name"]: it for it in r.get_json()["items"]}

    # 管理员与全国收件人严格不得挂载任何单条日志里的区域或门店
    assert by_name["云朵企微管家"]["role_label"] == "系统管理员"
    assert by_name["云朵企微管家"]["region"] == ""
    assert by_name["云朵企微管家"]["store_name"] == ""
    assert by_name["林致远"]["role_label"] == "全国收件人"
    assert by_name["林致远"]["region"] == ""
    assert by_name["林致远"]["store_name"] == ""

    # 真正的区域督导与门店负责人准确展示其负责区域与门店
    assert by_name["张督导"]["role_label"] == "区域服务督导"
    assert by_name["张督导"]["region"] == "华中1区、华中2区"
    assert by_name["李服务经理"]["role_label"] == "门店售后负责人"
    assert by_name["李服务经理"]["store_name"] == "武汉光谷用户中心"
    assert by_name["李服务经理"]["region"] == "华中1区"


def test_cleaner_system_renamed_to_wecom_management_in_logs_and_ui(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "hc-cleaner-name-tok")
    db_file = tmp_path / "hc_cleaner_rename.sqlite3"
    conn = db.connect(db_file)
    conn.execute(
        """
        INSERT INTO notify_logs (
            created_at, log_date, system_id, system_name, scene, channel, sub_type,
            recipient_key, recipient_name, status
        ) VALUES ('2026-12-29 19:00:00', '2026-12-29', 'cleaner', '超时机器人统计', '周报推送', 'notify', 'interactive', 'ou_x', '云朵企微管家', 'sent')
        """
    )
    conn.commit()
    conn.close()

    app = create_app(db_file, provider=FakeFeishuProvider())
    c = app.test_client()

    logs = c.get("/api/v1/logs?system=cleaner", headers={"Authorization": "Bearer hc-cleaner-name-tok"}).get_json()["logs"]
    assert len(logs) == 1
    assert logs[0]["system_name"] == "企业微信管理"

    for path in ("/", "/logs", "/systems"):
        html = c.get(path).get_data(as_text=True)
        assert "企业微信管理" in html
        assert "超时机器人统计" not in html


def test_dispatch_unified_auto_injects_action_links_and_preserves_custom_buttons(env_app, monkeypatch):
    monkeypatch.setenv("LANXIN_PUBLIC_BASE_URL", "https://portal.example.invalid")
    app, prov, _ = env_app
    c = app.test_client()

    # 1) 交互卡片无按钮时自动追加默认路由按钮 + Todo 自动写 origin_url/origin_title/description 链接
    r1 = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "groups",
            "event_type": "pending_store_mappings",
            "channel": "both",
            "open_id": "ou_person_1",
            "recipient_name": "张督导",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": "待关联门店提醒"}},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "有 2 条待关联门店"}}],
            },
            "todo": {"action": "create", "summary": "确认待关联门店", "description": "请核对标准门店"},
        },
    )
    assert r1.status_code == 200
    sent_card = prov.sent_im[-1]["content"]
    btn = sent_card["elements"][-1]["actions"][0]
    assert btn["url"] == "https://portal.example.invalid/segments/mappings?status=pending"
    assert btn["text"]["content"] == "前往处理门店关联"

    sent_todo = prov.todos[-1]
    assert sent_todo["origin_url"] == "https://portal.example.invalid/segments/mappings?status=pending"
    assert sent_todo["origin_title"] == "前往处理门店关联"
    assert "前往处理门店关联：https://portal.example.invalid/segments/mappings?status=pending" in sent_todo["description"]

    # 2) 已有自定义按钮的卡片严禁覆写
    custom_card = {
        "header": {"title": {"tag": "plain_text", "content": "自定义卡片"}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "详情"}},
            {"tag": "action", "actions": [{"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "去补全"}, "url": "https://portal.example.invalid/contacts/stores/YC-SH01/edit"}]},
        ],
    }
    r2 = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "contacts",
            "channel": "notify",
            "open_id": "ou_person_1",
            "card": custom_card,
        },
    )
    assert r2.status_code == 200
    assert prov.sent_im[-1]["content"] == custom_card

    # 3) 纯文本消息自动附加末尾链接；webhook 卡片自动补按钮；富文本 post 自动补超链接
    r3 = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "nss",
            "event_type": "weekly_report",
            "channel": "notify",
            "sub_type": "text",
            "open_id": "ou_person_1",
            "text": "本周问卷填写率 82%",
        },
    )
    assert r3.status_code == 200
    assert "查看 NSS 周报：https://portal.example.invalid/nss/weekly-reports" in prov.sent_im[-1]["content"]["text"]

    r4 = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "cleaner",
            "event_type": "timeout_threshold",
            "channel": "notify",
            "sub_type": "webhook",
            "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/mock",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": "超时告警"}},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "单日超时 5 次"}}],
            },
        },
    )
    assert r4.status_code == 200
    wh_btn = prov.webhooks[-1]["payload"]["elements"][-1]["actions"][0]
    assert wh_btn["url"] == "https://portal.example.invalid/timeout/timeout"
    assert wh_btn["text"]["content"] == "查看超时提醒统计"

    r5 = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "report",
            "event_type": "exemption_submitted",
            "channel": "notify",
            "sub_type": "post",
            "open_id": "ou_person_1",
            "post": {"zh_cn": {"title": "待审批提醒", "content": [[{"tag": "text", "text": "有新豁免申请"}]]}},
        },
    )
    assert r5.status_code == 200
    assert prov.sent_im[-1]["msg_type"] == "post"
    assert prov.sent_im[-1]["content"]["zh_cn"]["content"][-1] == [
        {"tag": "a", "text": "处理豁免申请", "href": "https://portal.example.invalid/report/admin/exemptions"}
    ]


def test_cancel_group_assign_todos_script_dry_run_execute_and_idempotency(tmp_path: Path, capsys):
    import importlib.util

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "cancel_group_assign_todos.py"
    spec = importlib.util.spec_from_file_location("cancel_group_assign_todos", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db_file = tmp_path / "hc_cancel.sqlite3"
    conn = db.connect(db_file)
    # 写入：2 条相同 task_guid（需去重）、1 条已不存在(404)、1 条无关业务 todo（不可误删）、1 条历史客户群规则
    service.insert_log(
        conn,
        system_id="groups",
        scene="未归属门店客户群认领提醒",
        rule_id="groups_unassigned_alert",
        channel="todo",
        sub_type="todo_create",
        recipient_key="ou_sup_1",
        recipient_name="张督导",
        title="指派未归属门店客户群（共275个）",
        status="sent",
        remote_id="guid_dup_1",
    )
    service.insert_log(
        conn,
        system_id="groups",
        scene="未归属门店客户群认领提醒",
        rule_id="groups_unassigned_alert",
        channel="todo",
        sub_type="todo_create",
        recipient_key="ou_sup_2",
        recipient_name="李督导",
        title="指派未归属门店客户群（共275个）",
        status="sent",
        remote_id="guid_dup_1",
    )
    service.insert_log(
        conn,
        system_id="groups",
        scene="未归属门店客户群认领提醒",
        rule_id="groups_unassigned_alert",
        channel="todo",
        sub_type="todo_create",
        recipient_key="ou_sup_3",
        recipient_name="王督导",
        title="指派未归属门店客户群（共338个）",
        status="sent",
        remote_id="guid_404_gone",
    )
    service.insert_log(
        conn,
        system_id="groups",
        scene="新增待关联门店记录提醒",
        rule_id="groups_unmapped_store_alert",
        channel="todo",
        sub_type="todo_create",
        recipient_key="ou_adm_1",
        recipient_name="管理员",
        title="确认待关联门店名称（共3条）",
        status="sent",
        remote_id="guid_keep_me",
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO system_rules_registry(system_id, system_name, manage_path, rules_json, updated_at, updated_by)
        VALUES ('groups', '门店与用户分群', '/notifications', ?, '2026-12-29 10:00:00', '管理员')
        """,
        (
            json.dumps(
                [
                    {"id": "groups_unassigned_alert", "trigger_type": "unassigned_group_detected", "name": "未归属门店客户群认领提醒", "enabled": True},
                    {"id": "groups_unmapped_store_alert", "trigger_type": "unmapped_store_detected", "name": "新增待关联门店记录提醒", "enabled": True},
                ],
                ensure_ascii=False,
            ),
        ),
    )
    conn.commit()
    conn.close()

    rules_json = tmp_path / "groups_notify_rules.json"
    rules_json.write_text(
        json.dumps(
            {
                "rules": [
                    {"id": "groups_unassigned_alert", "trigger_type": "unassigned_group_detected", "name": "未归属门店客户群认领提醒"},
                    {"id": "groups_unmapped_store_alert", "trigger_type": "unmapped_store_detected", "name": "新增待关联门店记录提醒"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _MockDeleteProvider(FeishuProvider):
        def __init__(self) -> None:
            super().__init__("cli_mock", "sec_mock")
            self.deleted_guids: list[str] = []

        def delete_todo(self, task_guid: str, *, dry_run: bool = False) -> FeishuTodoResult:
            self.deleted_guids.append(task_guid)
            if task_guid == "guid_404_gone":
                return FeishuTodoResult(ok=True, task_guid=task_guid, action="already_gone")
            return FeishuTodoResult(ok=True, task_guid=task_guid, action="deleted")

    prov = _MockDeleteProvider()

    # 1) --dry-run 绝不调飞书 DELETE 也不改库
    dry_res = mod.run_cleanup(db_file, execute=False, provider=prov, groups_rules_file=rules_json)
    assert dry_res["matched_log_rows"] == 3
    assert dry_res["unique_task_guids"] == 2
    assert dry_res["registry_rules_removed"] == 1
    assert dry_res["local_rules_removed"] == 1
    assert prov.deleted_guids == []

    # 2) --execute 去重调用 DELETE，200 与 404 均视为幂等成功，仅取消命中行，保留无关待办，清理规则注册表与本地规则文件
    exec_res = mod.run_cleanup(db_file, execute=True, provider=prov, groups_rules_file=rules_json)
    assert sorted(prov.deleted_guids) == ["guid_404_gone", "guid_dup_1"]
    assert exec_res["deleted_count"] == 1
    assert exec_res["already_gone_count"] == 1
    assert exec_res["failed_count"] == 0
    assert exec_res["cancelled_log_rows"] == 3
    assert exec_res["registry_rules_removed"] == 1

    verify = db.connect(db_file)
    st_by_guid = {r["remote_id"]: r["status"] for r in verify.execute("SELECT remote_id, status FROM notify_logs").fetchall()}
    assert st_by_guid["guid_dup_1"] == "cancelled"
    assert st_by_guid["guid_404_gone"] == "cancelled"
    assert st_by_guid["guid_keep_me"] == "sent"
    reg_after = json.loads(verify.execute("SELECT rules_json FROM system_rules_registry WHERE system_id='groups'").fetchone()["rules_json"])
    assert [r["id"] for r in reg_after] == ["groups_unmapped_store_alert"]
    verify.close()

    local_after = json.loads(rules_json.read_text(encoding="utf-8"))["rules"]
    assert [r["id"] for r in local_after] == ["groups_unmapped_store_alert"]

    # 3) 二次运行严格幂等（零重复调用、零错误），且 CLI stdout 零 PII
    prov.deleted_guids.clear()
    rc = mod.main(["--dry-run", "--db", str(db_file), "--groups-rules-file", str(rules_json)])
    assert rc == 0
    out_txt = capsys.readouterr().out
    assert "命中日志 0 条" in out_txt
    assert "ou_sup_" not in out_txt and "张督导" not in out_txt


def test_lanclaw_unified_privacy_masking_logs_exports_and_configs(env_app):
    """验证 LanClaw 仅脱敏 11 位手机号与 18 位身份证号，其余业务数据（姓名/VIN/车牌/地址）原样展示，且不破坏飞书投递。"""
    app, prov, db_file = env_app
    c = app.test_client()

    # 1) 真实调用发送接口（收件人手机号 13800138001 必须可正常解析 open_id 并发送飞书通知与待办）
    r_send = c.post(
        "/api/v1/notify/send",
        headers=_auth_hdr(),
        json={
            "system_id": "vip",
            "channel": "both",
            "scene": "客户 13900007777 异常跟进",
            "phone": "13800138001",
            "recipient_name": "张督导",
            "recipient_role": "supervisor",
            "store_name": "武汉光谷用户中心",
            "biz_key": "LDP29H922SM000105",
            "title": "王建国(13900007777) 身份证42010119900101123X 待跟进",
            "text": "车主王建国，VIN LDP29H922SM000105，车牌鄂A12345，地址武汉市江夏区光谷大道88号，电话13900007777，证件42010119900101123X",
            "todo": {
                "action": "create",
                "summary": "跟进王建国 LDP29H922SM000105 13900007777",
                "description": "身份证42010119900101123X 电话13900007777",
            },
        },
    )
    assert r_send.status_code == 200
    assert r_send.get_json()["open_id"] == "ou_person_1"
    assert len(prov.sent_im) == 1 and len(prov.todos) == 1

    # 2) 模拟历史库中已落库的未脱敏老数据（直接 SQL 写入），验证读路径与导出兜底脱敏
    conn = db.connect(db_file)
    conn.execute(
        """
        INSERT INTO notify_logs (
            created_at, log_date, system_id, system_name, scene, channel, sub_type,
            recipient_key, recipient_name, store_name, biz_key, title, content_preview, status, error_message
        ) VALUES (
            '2026-12-20 10:00:00', '2026-12-20', 'nss', 'NSS问卷提醒', '历史跟进15900001234', 'notify', 'text',
            'ou_person_2', '李经理', '北京中心店', 'LDP29H922SM000999',
            '历史标题15900001234', '历史内容证件110101198506071234，车牌京A88888', 'failed', '目标15900001234失败'
        )
        """
    )
    conn.commit()
    conn.close()

    # 3) /api/v1/logs、/logs HTML 与 /export/logs.xlsx 均脱敏手机号与 18 位身份证号，保留姓名/VIN/车牌/地址
    api_logs = c.get("/api/v1/logs?limit=50", headers=_auth_hdr()).get_json()
    raw_api = json.dumps(api_logs, ensure_ascii=False)
    for secret in ("13800138001", "13900007777", "15900001234", "42010119900101123X", "110101198506071234"):
        assert secret not in raw_api
    for masked in ("139****7777", "159****1234", "420101********123X", "110101********1234"):
        assert masked in raw_api
    for unmasked in ("王建国", "LDP29H922SM000105", "鄂A12345", "武汉市江夏区光谷大道88号", "京A88888"):
        assert unmasked in raw_api

    logs_html = c.get("/logs").get_data(as_text=True)
    for secret in ("13800138001", "13900007777", "15900001234", "42010119900101123X", "110101198506071234"):
        assert secret not in logs_html
    assert "420101********123X" in logs_html and "139****7777" in logs_html
    assert "LDP29H922SM000105" in logs_html and "王建国" in logs_html

    wb = openpyxl.load_workbook(io.BytesIO(c.get("/export/logs.xlsx").data))
    xlsx_text = " ".join(str(cell) for row in wb.active.iter_rows(values_only=True) for cell in row if cell)
    for secret in ("13800138001", "13900007777", "15900001234", "42010119900101123X", "110101198506071234"):
        assert secret not in xlsx_text
    assert "139****7777" in xlsx_text and "420101********123X" in xlsx_text and "LDP29H922SM000105" in xlsx_text

    # 4) 规则同步与配置/审计接口脱敏外部联系人手机号与身份证号
    r_put = c.put(
        "/api/v1/configs/vip",
        headers=_auth_hdr(),
        json={
            "rules": [
                {
                    "id": "vip_custom_privacy",
                    "name": "VIP提醒规则",
                    "enabled": True,
                    "delivery_mode": "notify",
                    "custom_recipients": [{"name": "外部顾问", "phone": "13700005555"}],
                    "body_template": "证件420101199202025678 联系13700005555",
                }
            ],
            "actor": "管理员",
            "change_summary": "新增外部接收人13700005555 证件420101199202025678",
        },
    )
    assert r_put.status_code == 200
    put_raw = json.dumps(r_put.get_json(), ensure_ascii=False)
    assert "13700005555" not in put_raw and "420101199202025678" not in put_raw
    assert "137****5555" in put_raw and "420101********5678" in put_raw

    cfg_raw = json.dumps(c.get("/api/v1/configs/vip", headers=_auth_hdr()).get_json(), ensure_ascii=False)
    assert "13700005555" not in cfg_raw and "420101199202025678" not in cfg_raw
    assert "137****5555" in cfg_raw and "420101********5678" in cfg_raw

    audit_raw = json.dumps(c.get("/api/v1/audit?system=vip", headers=_auth_hdr()).get_json(), ensure_ascii=False)
    assert "13700005555" not in audit_raw and "420101199202025678" not in audit_raw
    assert "137****5555" in audit_raw and "420101********5678" in audit_raw

    sys_html = c.get("/systems").get_data(as_text=True)
    assert "13700005555" not in sys_html and "420101199202025678" not in sys_html


def test_lanclaw_five_tier_rbac_and_layout_alignment(tmp_path: Path, monkeypatch):
    """验证 LanClaw 五级角色 RBAC（含 policy 实时生效、readonly_admin 零写入 403、模板准入拦截）与 1360px/24px 版式对齐。"""
    import time
    from lanxin_auth.policy import DEFAULT_ROLE_TEMPLATES, save_account_binding, save_role_template

    pol_file = tmp_path / "permissions-policy.json"
    # 初始化策略文件：仅 admin / readonly_admin 默认拥有 lanclaw
    save_role_template(pol_file, "readonly_admin", DEFAULT_ROLE_TEMPLATES["readonly_admin"]["apps"])
    save_role_template(pol_file, "supervisor", DEFAULT_ROLE_TEMPLATES["supervisor"]["apps"])
    save_role_template(pol_file, "store", DEFAULT_ROLE_TEMPLATES["store"]["apps"])
    save_role_template(pol_file, "user", DEFAULT_ROLE_TEMPLATES["user"]["apps"])

    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "hc-rbac-token-0001")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW", "on")
    monkeypatch.setenv("LANXIN_AUTH_ISSUER", "https://sso.example.invalid")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_ID", "cid-rbac")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_SECRET", "csec-rbac")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW_BASE_URL", "https://portal.example.invalid/lanclaw")
    monkeypatch.setenv("LANXIN_AUTH_LANCLAW_SESSION_SECRET", "r" * 48)
    monkeypatch.setenv("LANXIN_AUTH_POLICY_FILE", str(pol_file))

    prov = FakeFeishuProvider()
    app = create_app(tmp_path / "lanclaw_rbac.sqlite3", provider=prov)
    app.config["TESTING"] = True
    c = app.test_client()
    auth_ext = app.extensions["lanxin_auth"]
    now = time.time()

    def _set_role_cookie(name: str, display: str, role: str, *, ga: bool = False, gr: bool = False, apps=None):
        ck = auth_ext._sign({
            "app": "lanclaw",
            "sub": f"sub-{name}",
            "name": name,
            "dn": display,
            "em": "",
            "role": role,
            "exp": now + 3600,
            "rv": now + 3600,
            "ap": list(apps or []),
            "ga": ga,
            "gr": gr,
            "iat": now,
        })
        c.set_cookie(auth_ext.cfg.cookie_name, ck)

    origin_hdr = {"Origin": "https://portal.example.invalid"}

    # 1) admin：全量页面可读、写接口 200、/systems 展示测试发送按钮，顶栏与容器统一 1360px / 24px
    _set_role_cookie("admin_u", "刘管理员", "admin", ga=True)
    for path in ("/", "/logs", "/systems"):
        r = c.get(path)
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "--ds-shell-max, 1360px" in html
        assert "--ds-shell-pad, 24px" in html
        assert "hc-nav ds-nav" in html
    assert 'id="btn-open-dispatch"' in c.get("/systems").get_data(as_text=True)
    assert c.post(
        "/api/v1/notify/send",
        headers=origin_hdr,
        json={"system_id": "nss", "channel": "notify", "dry_run": True, "text": "admin ok"},
    ).status_code == 200

    # 2) readonly_admin：全量页面与读 API 200，前端隐藏测试发送按钮，全部写 API 返回 403
    _set_role_cookie("ro_u", "王只读", "readonly_admin", gr=True)
    for path in ("/", "/logs", "/systems", "/api/v1/stats", "/api/v1/logs", "/api/v1/configs", "/api/v1/audit"):
        assert c.get(path).status_code == 200
    assert 'id="btn-open-dispatch"' not in c.get("/systems").get_data(as_text=True)
    assert c.post(
        "/api/v1/notify/send",
        headers=origin_hdr,
        json={"system_id": "nss", "channel": "notify", "dry_run": True, "text": "nope"},
    ).status_code == 403
    assert c.put("/api/v1/configs/nss", headers=origin_hdr, json={"rules": []}).status_code == 403
    assert c.post("/api/v1/audit", headers=origin_hdr, json={"system_id": "nss", "summary": "x"}).status_code == 403

    # 3) supervisor / store / user：默认策略不含 lanclaw -> 页面与 API 均返回 403
    for uname, disp, role in (
        ("sup_u", "张督导", "supervisor"),
        ("store_u", "李门店", "store"),
        ("plain_u", "赵用户", "user"),
    ):
        _set_role_cookie(uname, disp, role)
        assert c.get("/").status_code == 403
        assert c.get("/systems").status_code == 403
        assert c.get("/api/v1/logs").status_code == 403
        assert c.post("/api/v1/notify/send", headers=origin_hdr, json={"system_id": "nss", "text": "x"}).status_code == 403

    # 4) 单账号特批授予 supervisor 访问 lanclaw 后：可读页面与日志，但所有写 API 依然返回 403
    save_account_binding(pol_file, "sup_u", use_template_apps=False, custom_apps=["lanclaw"])
    _set_role_cookie("sup_u", "张督导", "supervisor")
    assert c.get("/").status_code == 200
    assert c.get("/systems").status_code == 200
    assert 'id="btn-open-dispatch"' not in c.get("/systems").get_data(as_text=True)
    assert c.get("/api/v1/logs").status_code == 200
    assert c.post("/api/v1/notify/send", headers=origin_hdr, json={"system_id": "nss", "dry_run": True, "text": "x"}).status_code == 403
    assert c.put("/api/v1/systems/nss/rules", headers=origin_hdr, json={"rules": []}).status_code == 403


def test_auth_send_otp_endpoint_zero_log_and_profile_fetch(tmp_path: Path, monkeypatch):
    """验证 /api/v1/auth/send-otp：仅服务令牌可调、未绑飞书 404、自动查飞书真实姓名回填缓存、严禁把验证码写入 notify_logs 或污染统计。"""
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "otp-secret-token-123456")
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(tmp_path / "missing_dir.json"))
    monkeypatch.setenv("LANXIN_CASDOOR_DB", str(tmp_path / "missing_casdoor.db"))
    monkeypatch.setenv("LANCLAW_RECIPIENT_FILES", str(tmp_path / "missing_recips.json"))

    prov = FakeFeishuProvider()
    db_file = tmp_path / "hc_otp.sqlite3"
    app = create_app(db_file, provider=prov)
    app.config["TESTING"] = True
    c = app.test_client()
    hdr = {"Authorization": "Bearer otp-secret-token-123456"}

    # 1) 未带服务令牌经代理拒绝 401
    r_unauth = c.post(
        "/api/v1/auth/send-otp",
        json={"phone": "13800138001", "code": "618293", "ttl_minutes": 5},
        headers={"X-Forwarded-For": "203.0.113.5"},
    )
    assert r_unauth.status_code == 401

    # 2) 非法手机号 400 / 非法验证码 400
    assert c.post("/api/v1/auth/send-otp", headers=hdr, json={"phone": "12345", "code": "618293"}).status_code == 400
    assert c.post("/api/v1/auth/send-otp", headers=hdr, json={"phone": "13800138001", "code": "abc"}).status_code == 400

    # 3) 未绑定企业飞书账号返回 404 + phone_not_in_feishu
    r_nf = c.post("/api/v1/auth/send-otp", headers=hdr, json={"phone": "13999998888", "code": "618293"})
    assert r_nf.status_code == 404
    assert r_nf.get_json()["error"] == "phone_not_in_feishu"

    # 4) 绑定飞书的手机号：发送卡片、返回飞书真实姓名、回填 phone_cache，且绝不写入 notify_logs 或污染统计
    r_ok = c.post("/api/v1/auth/send-otp", headers=hdr, json={"phone": "+86 138-0013-8001", "code": "618293", "ttl_minutes": 5})
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body["ok"] is True
    assert body["open_id"] == "ou_person_1"
    assert body["name"] == "张飞书"
    assert body["message_id"].startswith("om_msg_")
    assert "618293" not in json.dumps(body, ensure_ascii=False)

    # 校验确实通过飞书私聊发出了验证码卡片，且已更名为「兰芯智能保客 · 登录验证码」
    assert len(prov.sent_im) == 1
    sent_card = prov.sent_im[0]["content"]
    assert sent_card["header"]["title"]["content"] == "兰芯智能保客 · 登录验证码"
    assert "云驰服务运营" not in json.dumps(sent_card, ensure_ascii=False)
    assert "618293" in sent_card["elements"][0]["text"]["content"]

    # 严禁落库 notify_logs，且每日统计为 0
    conn = db.connect(db_file)
    assert conn.execute("SELECT COUNT(*) FROM notify_logs").fetchone()[0] == 0
    pc_row = conn.execute("SELECT open_id, name FROM phone_cache WHERE phone='13800138001'").fetchone()
    assert pc_row is not None and pc_row["name"] == "张飞书"
    conn.close()
    stats = c.get("/api/v1/stats", headers=hdr).get_json()
    assert stats["range"]["notify_count"] == 0 and stats["range"]["notify_people"] == 0


def test_feishu_provider_get_user_profile_calls_contact_v3(tmp_path: Path, monkeypatch):
    conn = db.connect(tmp_path / "prof.sqlite3")
    prov = FeishuProvider("cli_p", "sec_p")
    called: list[tuple[str, str, dict]] = []

    def fake_authed(method: str, path: str, *, params=None, payload=None, timeout=None):
        called.append((method, path, dict(params or {})))
        return {"code": 0, "data": {"user": {"open_id": "ou_new_1", "name": "陈新员工"}}}

    monkeypatch.setattr(prov, "_authed_req", fake_authed)
    prof = prov.get_user_profile("ou_new_1", conn=conn, phone="13700137777")
    assert prof["name"] == "陈新员工"
    assert called == [("GET", "/contact/v3/users/ou_new_1", {"user_id_type": "open_id"})]
    row = conn.execute("SELECT open_id, name FROM phone_cache WHERE phone='13700137777'").fetchone()
    assert row is not None and row["open_id"] == "ou_new_1" and row["name"] == "陈新员工"
    conn.close()


def test_feishu_card_buttons_multi_row_auto_detail_and_text_fallback(tmp_path: Path, monkeypatch):
    """验证 /api/v1/notify/send：原生 buttons(multi_url + 颜色 + 超3个分行)、link_url/正文链接自动转[查看详情]卡片、卡片失败自动回退纯文本。"""
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "btn-test-token-777")
    prov = FakeFeishuProvider()
    app = create_app(tmp_path / "hc_buttons.sqlite3", provider=prov)
    app.config["TESTING"] = True
    c = app.test_client()
    hdr = {"Authorization": "Bearer btn-test-token-777"}

    # 1) 传入 4 个 buttons（primary / danger / default）：升级为交互卡片，自动 3+1 分行，每个按钮带 multi_url
    r1 = c.post(
        "/api/v1/notify/send",
        headers=hdr,
        json={
            "system_id": "report",
            "channel": "notify",
            "open_id": "ou_person_1",
            "recipient_name": "刘管理员",
            "title": "豁免申请待审批",
            "text": "华东区提交 1 条门店指标豁免单，请尽快处理。",
            "buttons": [
                {"label": "同意", "url": "https://portal.example.invalid/report/ex/1/approve?t=abc", "type": "primary"},
                {"label": "驳回", "url": "https://portal.example.invalid/report/ex/1/reject?t=abc", "type": "danger"},
                {"label": "查看详情", "url": "/report/admin/exemptions", "type": "default"},
                {"label": "进入报表", "url": "/report/", "type": "default"},
            ],
        },
    )
    assert r1.status_code == 200 and r1.get_json()["ok"] is True
    im1 = prov.sent_im[-1]
    assert im1["msg_type"] == "interactive"
    card1 = im1["content"]
    action_rows = [e for e in card1["elements"] if e.get("tag") == "action"]
    assert len(action_rows) == 2
    assert len(action_rows[0]["actions"]) == 3
    assert len(action_rows[1]["actions"]) == 1
    assert action_rows[0]["actions"][0]["type"] == "primary"
    assert action_rows[0]["actions"][1]["type"] == "danger"
    assert action_rows[0]["actions"][2]["type"] == "default"
    assert action_rows[0]["actions"][0]["multi_url"]["ios_url"] == "https://portal.example.invalid/report/ex/1/approve?t=abc"
    assert "兰芯智能保客" in card1["elements"][-1]["elements"][0]["content"]

    # 2) 未传 buttons 但传 detail_url：自动升级为交互卡片并渲染单个 [查看详情] primary 按钮
    r2 = c.post(
        "/api/v1/notify/send",
        headers=hdr,
        json={
            "system_id": "nss",
            "channel": "notify",
            "open_id": "ou_person_2",
            "title": "NSS 问卷提醒",
            "text": "今日待跟进问卷 3 份。",
            "detail_url": "https://portal.example.invalid/nss/",
        },
    )
    assert r2.status_code == 200 and r2.get_json()["ok"] is True
    im2 = prov.sent_im[-1]
    assert im2["msg_type"] == "interactive"
    btn2 = [e for e in im2["content"]["elements"] if e.get("tag") == "action"][0]["actions"][0]
    assert btn2["text"]["content"] == "查看详情"
    assert btn2["type"] == "primary"
    assert btn2["multi_url"]["pc_url"] == "https://portal.example.invalid/nss/"

    # 3) 正文末尾裸露系统链接：自动剥离裸 URL 并升级为带 [查看详情] 按钮的交互卡片
    r3 = c.post(
        "/api/v1/notify/send",
        headers=hdr,
        json={
            "system_id": "groups",
            "channel": "notify",
            "open_id": "ou_person_2",
            "title": "待关联门店",
            "text": "新增 2 家待关联门店。\nhttps://portal.example.invalid/segments/mappings?status=pending",
        },
    )
    assert r3.status_code == 200 and r3.get_json()["ok"] is True
    im3 = prov.sent_im[-1]
    assert im3["msg_type"] == "interactive"
    assert "https://portal.example.invalid/segments/mappings" not in im3["content"]["elements"][0]["text"]["content"]
    btn3 = [e for e in im3["content"]["elements"] if e.get("tag") == "action"][0]["actions"][0]
    assert btn3["text"]["content"] == "查看详情"
    assert btn3["multi_url"]["url"] == "https://portal.example.invalid/segments/mappings?status=pending"

    # 4) 卡片发送失败时自动回退纯文本，且保留按钮文案与跳转链接
    orig_send = prov.send_im_message

    def fail_card_only(receive_id: str, *, receive_id_type: str = "open_id", msg_type: str = "text", content_obj: dict[str, Any]):
        if msg_type == "interactive":
            raise RuntimeError("模拟飞书卡片结构异常")
        return orig_send(receive_id, receive_id_type=receive_id_type, msg_type=msg_type, content_obj=content_obj)

    monkeypatch.setattr(prov, "send_im_message", fail_card_only)
    r4 = c.post(
        "/api/v1/notify/send",
        headers=hdr,
        json={
            "system_id": "hub",
            "channel": "notify",
            "open_id": "ou_person_1",
            "title": "系统权限申请",
            "text": "张三申请开通区域报表只读权限",
            "buttons": [
                {"label": "同意", "url": "https://portal.example.invalid/admin/perm/1/approve?t=z", "type": "primary"},
                {"label": "驳回", "url": "https://portal.example.invalid/admin/perm/1/reject?t=z", "type": "danger"},
            ],
        },
    )
    assert r4.status_code == 200
    b4 = r4.get_json()
    assert b4["ok"] is True and b4["fallback_text"] is True
    im4 = prov.sent_im[-1]
    assert im4["msg_type"] == "text"
    fb_txt = im4["content"]["text"]
    assert "【系统权限申请】" in fb_txt
    assert "同意：https://portal.example.invalid/admin/perm/1/approve?t=z" in fb_txt
    assert "驳回：https://portal.example.invalid/admin/perm/1/reject?t=z" in fb_txt

    # 5) 确认 LanClaw 模板无手动刷新按钮且全仓不含旧名称「云驰服务运营」
    for path in ("/", "/logs", "/systems"):
        html = c.get(path).get_data(as_text=True)
        assert "手动刷新" not in html
        assert "云驰服务运营" not in html
