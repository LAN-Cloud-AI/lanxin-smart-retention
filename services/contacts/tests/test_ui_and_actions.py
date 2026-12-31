"""UI 交互、列表页退网/安全跳转与超级管理员督导变更权限专项测试。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
AUTH_ROOT = ROOT.parent / "lanxin-1" / "lanxin-auth"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if AUTH_ROOT.exists() and str(AUTH_ROOT) not in sys.path:
    sys.path.insert(0, str(AUTH_ROOT))

from lanxin_contacts import db, ops, seed, web  # noqa: E402


def _fake_resolver(phones: list[str]) -> dict[str, str]:
    return {
        p: f"ou_hc_{p[-4:]}"
        for p in phones
        if p.startswith(("13", "15", "18", "19"))
    }


def _sample_bitable_ndjson(tmp_path: Path) -> Path:
    rows = [
        {
            "record_id": "rec1",
            "店代码": "YC-SH01",
            "店名称": "云驰汽车武汉光谷用户中心",
            "区域": "华中1区",
            "门店省": "湖北省",
            "门店市": "武汉市",
            "门店区": "江夏区",
            "督导": [{"id": "ou_old_1", "name": "许三林"}],
            "督导手机号": "18100001111",
            "门店售后业务负责人 1": [{"id": "ou_old_2", "name": "金铃伟"}],
            "售后业务负责人手机号 1": "13500002222",
        },
        {
            "record_id": "rec2",
            "店代码": "MSCAHS002",
            "店名称": "云驰汽车安庆宜秀零售中心",
            "区域": "华中2区",
            "门店省": "安徽省",
            "门店市": "安庆市",
            "门店区": "宜秀区",
            "督导": [{"id": "ou_old_1", "name": "许三林"}],
            "督导手机号": "18100001111",
            "门店售后业务负责人 1": [{"id": "ou_old_3", "name": "陈二"}],
            "售后业务负责人手机号 1": "13800003333",
        },
        {
            "record_id": "rec3",
            "店代码": "MSCSDS001",
            "店名称": "云驰汽车青岛市北零售中心",
            "区域": "华北区",
            "门店省": "山东省",
            "门店市": "青岛市",
            "门店区": "市北区",
            "督导": [{"id": "ou_old_4", "name": "张德文"}],
            "督导手机号": "13900004444",
            "门店售后业务负责人 1": [{"id": "ou_old_5", "name": "林培瑄"}],
            "售后业务负责人手机号 1": "18600005555",
        },
    ]
    p = tmp_path / "bitable.ndjson"
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return p


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in rendered HTML"
    return m.group(1)


def _setup_seeded_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, auth_on: bool = False):
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    seed.seed_database(
        conn,
        _sample_bitable_ndjson(tmp_path),
        keep_open_ids=False,
        resolve_feishu=True,
        export_out=exp_file,
        resolver=_fake_resolver,
    )
    conn.close()

    if auth_on:
        monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "on")
        monkeypatch.setenv("LANXIN_AUTH_ISSUER", "https://sso.example.invalid")
        monkeypatch.setenv("LANXIN_AUTH_CLIENT_ID", "cid")
        monkeypatch.setenv("LANXIN_AUTH_CLIENT_SECRET", "csec")
        monkeypatch.setenv("LANXIN_AUTH_CONTACTS_BASE_URL", "https://contacts.example.invalid")
        monkeypatch.setenv("LANXIN_AUTH_CONTACTS_SESSION_SECRET", "s" * 48)
        monkeypatch.setenv("LANXIN_AUTH_CONTACTS_SERVICE_TOKENS", "sync:user:svc-readonly-tok-1234567890")
    else:
        monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
        monkeypatch.setenv("CONTACTS_DEV_USER", "sysadmin")
        monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")

    app = web.create_app(db_file=db_file, export_file=exp_file, phone_resolver=_fake_resolver)
    return app, db_file, exp_file


def _find_sup(client, name: str) -> dict:
    data = client.get("/api/v1/supervisors").get_json()
    assert data["ok"] is True
    for sp in data["supervisors"]:
        if sp["name"] == name:
            return sp
    raise AssertionError(f"supervisor not found: {name}")


# ---------------------------------------------------------------------------
# 1. 全站无“复制”按钮 + 列表页“更多 > 退网”与高危弹窗
# ---------------------------------------------------------------------------


def test_zero_copy_buttons_across_pages_and_names_without_visible_phones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, db_file, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    # 写入包含手机号格式的历史审计日志，验证 /audit 自动解析为真实姓名且不暴露手机号
    conn = db.connect(db_file)
    conn.execute(
        "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("2026-12-29 10:00:00", "张明(13800138099)", "admin", "update_store", "YC-SH01", "武汉光谷", "编辑门店 YC-SH01"),
    )
    conn.execute(
        "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("2026-12-29 10:01:00", "18100001111", "supervisor", "update_store", "YC-SH01", "武汉光谷", "编辑门店 YC-SH01"),
    )
    conn.commit()
    conn.close()

    client = app.test_client()

    for role in ("admin", "supervisor", "readonly_admin", "user"):
        monkeypatch.setenv("CONTACTS_DEV_ROLE", role)
        for path in ("/", "/stores/YC-SH01", "/supervisors", "/audit"):
            resp = client.get(path)
            assert resp.status_code == 200
            html = resp.get_data(as_text=True)
            body_html = html.split("<body", 1)[1]
            visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", body_html, flags=re.S | re.I)
            visible = re.sub(r"<[^>]+>", " ", visible)
            assert "mc-copy-btn" not in html, f"unexpected mc-copy-btn on {path} ({role})"
            assert "data-copy" not in html, f"unexpected data-copy on {path} ({role})"
            assert "ant-page-header-sub" not in body_html, f"unexpected subtitle on {path}"
            assert "return confirm(" not in body_html, f"native confirm found on {path}"
            assert "18100001111" not in visible, f"raw phone leaked on {path} ({role})"
            assert "13500002222" not in visible, f"raw phone leaked on {path} ({role})"
            assert "13800138099" not in visible, f"actor phone leaked on {path} ({role})"
            assert "****" not in visible
        # /audit 历史手机号操作人自动解析为真实姓名
        audit_html = client.get("/audit").get_data(as_text=True)
        assert "张明" in audit_html and "许三林" in audit_html
        # 主表与详情页仍展示真实姓名
        assert "许三林" in client.get("/").get_data(as_text=True)
        assert "金铃伟" in client.get("/stores/YC-SH01").get_data(as_text=True)

    # 编辑表单页保留手机号输入框以便维护，但仅预填脱敏值（绝不暴露明文 11 位手机号），且弹窗具备 flex 滚动链与 ds-modal-open 滚动锁
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    edit_html = client.get("/stores/YC-SH01/edit").get_data(as_text=True)
    assert 'name="supervisor_phone"' in edit_html
    assert "181****1111" in edit_html and "18100001111" not in edit_html
    assert "135****2222" in edit_html and "13500002222" not in edit_html
    base_html = client.get("/").get_data(as_text=True)
    assert ".mc-modal-dialog > form" in base_html
    assert "overscroll-behavior: contain" in base_html
    assert "ds-modal-open" in base_html


def test_index_more_menu_and_retire_modal_visibility_by_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, _, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    client = app.test_client()

    for edit_role in ("admin", "supervisor"):
        monkeypatch.setenv("CONTACTS_DEV_ROLE", edit_role)
        html = client.get("/").get_data(as_text=True)
        body_html = html.split("<body", 1)[1]
        assert "mc-more-trigger" in body_html
        assert "更多" in body_html
        assert 'id="mc-retire-modal"' in body_html
        assert "ant-btn-danger-filled" in body_html
        assert "/retire" in body_html

    for readonly_role in ("readonly_admin", "user"):
        monkeypatch.setenv("CONTACTS_DEV_ROLE", readonly_role)
        html = client.get("/").get_data(as_text=True)
        body_html = html.split("<body", 1)[1]
        assert "mc-more-trigger" not in body_html
        assert 'id="mc-row-more-menu"' not in body_html
        assert 'id="mc-retire-modal"' not in body_html
        assert 'id="mc-restore-modal"' not in body_html


def test_retire_and_restore_next_redirect_and_open_redirect_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, _, exp_file = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "xusanlin")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "supervisor")
    client = app.test_client()

    csrf = _extract_csrf(client.get("/").get_data(as_text=True))

    # 1) 空原因退网 + 安全相对路径 next（带查询参数）
    r1 = client.post(
        "/stores/YC-SH01/retire",
        data={"_csrf": csrf, "reason": "", "next": "/?region=%E5%8D%8E%E4%B8%AD%E5%8C%BA"},
        follow_redirects=False,
    )
    assert r1.status_code == 303
    assert r1.headers["Location"] == "/?region=%E5%8D%8E%E4%B8%AD%E5%8C%BA"
    st = client.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert st["status"] == "retired"
    assert st["retired_reason"] == ""
    assert json.loads(exp_file.read_text(encoding="utf-8"))["store_count"] == 2

    # 2) 安全恢复在网 + next=/?status=retired
    r2 = client.post(
        "/stores/YC-SH01/restore",
        data={"_csrf": csrf, "reason": "恢复测试", "next": "/?status=retired"},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert r2.headers["Location"] == "/?status=retired"
    assert client.get("/api/v1/stores/YC-SH01").get_json()["store"]["status"] == "active"
    assert json.loads(exp_file.read_text(encoding="utf-8"))["store_count"] == 3

    # 3) 非空原因退网 + 多种不安全 next（协议相对、绝对外链、反斜杠、CRLF）必须回退到 /stores/<code>
    unsafe_nexts = [
        "//evil.example/phish",
        "https://evil.example/phish",
        "/\\evil.example",
        "/\r\nLocation: https://evil.example",
        "javascript:alert(1)",
    ]
    for idx, bad_next in enumerate(unsafe_nexts):
        action = "retire" if idx % 2 == 0 else "restore"
        resp = client.post(
            f"/stores/MSCAHS002/{action}",
            data={"_csrf": csrf, "reason": f"测试-{idx}", "next": bad_next},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["Location"] == "/stores/MSCAHS002", f"unsafe next accepted: {bad_next!r}"


# ---------------------------------------------------------------------------
# 2. 超级管理员督导管理（Web 表单 + REST API + 门店/导出同步 + 审计）
# ---------------------------------------------------------------------------


def test_admin_supervisor_web_crud_sync_export_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, db_file, exp_file = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    client = app.test_client()

    # 先让一家华中区门店退网，用于验证退网门店不受后续督导编辑/删除影响
    conn = db.connect(db_file)
    ops.retire_store(conn, "MSCAHS002", reason="历史退网", actor="superadm", actor_role="admin")
    conn.close()

    # 1) GET /supervisors 包含超级管理员控件、弹窗与合法 JSON 载荷
    r_page = client.get("/supervisors")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert 'id="mc-add-supervisor-btn"' in html
    assert "mc-edit-sup-btn" in html
    assert "mc-del-sup-btn" in html
    assert 'id="mc-supervisor-modal"' in html
    assert 'id="mc-delete-supervisor-modal"' in html
    m_json = re.search(
        r'<script id="mc-supervisors-data" type="application/json">(.*?)</script>',
        html,
        flags=re.S,
    )
    assert m_json
    modal_payload = json.loads(m_json.group(1))
    assert len(modal_payload["items"]) == 2
    assert modal_payload["regionOwners"]["华中区"] == "许三林"
    csrf = _extract_csrf(html)

    # 缺少 CSRF 应拒
    r_no_csrf = client.post(
        "/supervisors/new",
        data={"name": "无令牌督导", "phone": "13800009001"},
    )
    assert r_no_csrf.status_code == 400

    # 2) 新增督导（含自定义新区域「华南特区」）
    r_add = client.post(
        "/supervisors/new",
        data={
            "_csrf": csrf,
            "status": "active",
            "name": "赵新督导",
            "phone": "13800009001",
            "regions": ["华东区"],
            "regions_custom": "华南特区、西北区",
            "note": "新入职区域督导",
        },
        follow_redirects=False,
    )
    assert r_add.status_code == 303
    assert r_add.headers["Location"] == "/supervisors?status=active"

    zhao = _find_sup(client, "赵新督导")
    assert zhao["managed"] is True
    assert zhao["id"] is not None
    assert zhao["phone"] == "138****9001"
    assert zhao["open_id"] == "ou_hc_9001"
    assert zhao["note"] == "新入职区域督导"
    assert sorted(zhao["managed_regions"]) == ["华东区", "华南特区", "西北区"]

    # 自定义区域应出现在后续 /supervisors 页面区域勾选列表中
    assert "华南特区" in client.get("/supervisors").get_data(as_text=True)

    # 3) 编辑督导：改名、改手机号，并接管「华中区」（原属许三林）
    r_edit = client.post(
        f"/supervisors/{zhao['id']}/edit",
        data={
            "_csrf": csrf,
            "status": "active",
            "name": "赵敏督导",
            "phone": "13800009002",
            "regions": ["华中区", "华东区"],
            "regions_custom": "",
            "note": "接管华中区",
        },
        follow_redirects=False,
    )
    assert r_edit.status_code == 303

    zhao2 = _find_sup(client, "赵敏督导")
    assert zhao2["phone"] == "138****9002"
    assert zhao2["open_id"] == "ou_hc_9002"
    assert sorted(zhao2["managed_regions"]) == ["华东区", "华中区"]
    # 原华中区督导许三林不再拥有华中区
    xu = _find_sup(client, "许三林")
    assert "华中区" not in xu["managed_regions"]

    # 在网华中区门店 YC-SH01 及其导出目录同步为新督导（浏览器 API 脱敏，磁盘导出保留原号供飞书解析），已退网门店保留历史督导
    active_hub = client.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert active_hub["supervisor"]["name"] == "赵敏督导"
    assert active_hub["supervisor"]["phone"] == "138****9002"
    assert active_hub["supervisor"]["open_id"] == "ou_hc_9002"

    retired_ah = client.get("/api/v1/stores/MSCAHS002").get_json()["store"]
    assert retired_ah["supervisor"]["name"] == "许三林"

    disk_dir = json.loads(exp_file.read_text(encoding="utf-8"))
    hub_exported = next(s for s in disk_dir["stores"] if s["code"] == "YC-SH01")
    assert hub_exported["supervisor"]["name"] == "赵敏督导"
    assert hub_exported["supervisor"]["phone"] == "13800009002"

    # 4) 删除督导并移交至张德文
    zhang = _find_sup(client, "张德文")
    r_del_transfer = client.post(
        f"/supervisors/{zhao2['id']}/delete",
        data={"_csrf": csrf, "status": "active", "transfer_to_id": str(zhang["id"])},
        follow_redirects=False,
    )
    assert r_del_transfer.status_code == 303

    sup_names = {sp["name"] for sp in client.get("/api/v1/supervisors").get_json()["supervisors"]}
    assert "赵敏督导" not in sup_names
    zhang_after = _find_sup(client, "张德文")
    assert "华中区" in zhang_after["managed_regions"]
    assert "华北区" in zhang_after["managed_regions"]

    hub_after_transfer = client.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert hub_after_transfer["supervisor"]["name"] == "张德文"
    assert hub_after_transfer["supervisor"]["phone"] == "139****4444"
    disk_dir2 = json.loads(exp_file.read_text(encoding="utf-8"))
    hub_exported2 = next(s for s in disk_dir2["stores"] if s["code"] == "YC-SH01")
    assert hub_exported2["supervisor"]["name"] == "张德文"

    # 5) 删除督导且不移交：名下在网门店督导置空，导出同步更新
    r_del_plain = client.post(
        f"/supervisors/{zhang['id']}/delete",
        data={"_csrf": csrf, "status": "active", "transfer_to_id": ""},
        follow_redirects=False,
    )
    assert r_del_plain.status_code == 303

    hub_cleared = client.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert hub_cleared["supervisor"]["name"] == ""
    assert hub_cleared["supervisor"]["phone"] == ""
    disk_dir3 = json.loads(exp_file.read_text(encoding="utf-8"))
    hub_exported3 = next(s for s in disk_dir3["stores"] if s["code"] == "YC-SH01")
    assert hub_exported3["supervisor"]["name"] == ""

    # 6) 审计日志记录 create_supervisor / update_supervisor / delete_supervisor，/audit 正常渲染
    logs = client.get("/api/v1/audit?limit=20").get_json()["logs"]
    actions = [lg["action"] for lg in logs]
    assert "create_supervisor" in actions
    assert "update_supervisor" in actions
    assert actions.count("delete_supervisor") == 2

    r_audit = client.get("/audit")
    assert r_audit.status_code == 200
    audit_html = r_audit.get_data(as_text=True)
    assert "新增督导" in audit_html
    assert "编辑督导" in audit_html
    assert "删除督导" in audit_html


def test_admin_supervisor_rest_api_crud_and_error_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app, _, exp_file = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    client = app.test_client()

    # POST /api/v1/supervisors -> 201
    r_create = client.post(
        "/api/v1/supervisors",
        json={
            "name": "API督导甲",
            "phone": "15800007777",
            "regions": ["西南区", "东北特区"],
            "note": "接口创建",
        },
    )
    assert r_create.status_code == 201
    created = r_create.get_json()
    assert created["ok"] is True
    sup_id = created["supervisor"]["id"]
    assert created["supervisor"]["open_id"] == "ou_hc_7777"
    assert sorted(created["supervisor"]["managed_regions"]) == ["东北特区", "西南区"]

    # 重名冲突 -> 409
    r_dup = client.post(
        "/api/v1/supervisors",
        json={"name": "API督导甲", "phone": "15800008888"},
    )
    assert r_dup.status_code == 409

    # 非法手机号 -> 400
    r_bad_phone = client.post(
        "/api/v1/supervisors",
        json={"name": "非法手机督导", "phone": "12345"},
    )
    assert r_bad_phone.status_code == 400

    # PATCH 局部更新（不传 regions 时保留原 regions）
    r_patch = client.patch(
        f"/api/v1/supervisors/{sup_id}",
        json={"note": "仅更新备注"},
    )
    assert r_patch.status_code == 200
    patched = r_patch.get_json()["supervisor"]
    assert patched["name"] == "API督导甲"
    assert patched["note"] == "仅更新备注"
    assert sorted(patched["managed_regions"]) == ["东北特区", "西南区"]

    # PUT 接管华北区，同步在网门店 MSCSDS001 及 store_directory.json
    r_put = client.put(
        f"/api/v1/supervisors/{sup_id}",
        json={"name": "API督导乙", "phone": "15800006666", "regions": ["华北区"]},
    )
    assert r_put.status_code == 200
    assert r_put.get_json()["updated_stores"] == 1
    assert r_put.get_json()["reassigned_regions"] == {"华北区": "张德文"}
    sd_store = client.get("/api/v1/stores/MSCSDS001").get_json()["store"]
    assert sd_store["supervisor"]["name"] == "API督导乙"
    assert sd_store["supervisor"]["phone"] == "158****6666"
    disk_dir = json.loads(exp_file.read_text(encoding="utf-8"))
    sd_exported = next(s for s in disk_dir["stores"] if s["code"] == "MSCSDS001")
    assert sd_exported["supervisor"]["name"] == "API督导乙"
    assert sd_exported["supervisor"]["phone"] == "15800006666"

    # 不存在 ID -> 404
    assert client.patch("/api/v1/supervisors/999999", json={"note": "x"}).status_code == 404
    assert client.delete("/api/v1/supervisors/999999").status_code == 404

    # 移交给自己 -> 400；非法 transfer_to_id -> 400
    assert client.delete(
        f"/api/v1/supervisors/{sup_id}",
        json={"transfer_to_id": sup_id},
    ).status_code == 400
    assert client.delete(
        f"/api/v1/supervisors/{sup_id}?transfer_to_id=abc",
    ).status_code == 400

    # DELETE 带 transfer_to_id 查询参数移交回张德文 -> 200
    zhang = _find_sup(client, "张德文")
    r_del = client.delete(f"/api/v1/supervisors/{sup_id}?transfer_to_id={zhang['id']}")
    assert r_del.status_code == 200
    del_body = r_del.get_json()
    assert del_body["ok"] is True
    assert del_body["transferred_to"] == "张德文"
    assert del_body["affected_stores"] == 1
    assert client.get("/api/v1/stores/MSCSDS001").get_json()["store"]["supervisor"]["name"] == "张德文"


# ---------------------------------------------------------------------------
# 3. 严格仅超级管理员（admin）可变更督导：dev 模式 & 真实 lanxin_auth 模式
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["supervisor", "readonly_admin", "user"])
def test_non_admin_roles_blocked_from_supervisor_mutations_dev_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str
):
    app, _, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    client = app.test_client()

    # 先拿到一个真实存在的 supervisor id
    xu = _find_sup(client, "许三林")
    sup_id = xu["id"]

    monkeypatch.setenv("CONTACTS_DEV_USER", f"u_{role}")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", role)

    # GET /supervisors 可读，但不渲染任何新增/编辑/删除按钮或弹窗
    r_get = client.get("/supervisors")
    assert r_get.status_code == 200
    html = r_get.get_data(as_text=True)
    assert 'id="mc-add-supervisor-btn"' not in html
    assert "mc-edit-sup-btn" not in html
    assert "mc-del-sup-btn" not in html
    assert 'id="mc-supervisor-modal"' not in html
    assert 'id="mc-delete-supervisor-modal"' not in html
    assert "新增督导" not in html
    assert client.get("/api/v1/supervisors").status_code == 200

    # 所有 Web & API 督导写接口全部返回 403
    assert client.post("/supervisors/new", data={"name": "越权督导"}).status_code == 403
    assert client.post(f"/supervisors/{sup_id}/edit", data={"name": "越权改名"}).status_code == 403
    assert client.post(f"/supervisors/{sup_id}/delete", data={}).status_code == 403

    r_api_post = client.post("/api/v1/supervisors", json={"name": "越权API"})
    assert r_api_post.status_code == 403
    assert r_api_post.get_json()["error"] == "forbidden"

    assert client.put(f"/api/v1/supervisors/{sup_id}", json={"name": "越权PUT"}).status_code == 403
    assert client.patch(f"/api/v1/supervisors/{sup_id}", json={"note": "越权PATCH"}).status_code == 403
    assert client.delete(f"/api/v1/supervisors/{sup_id}").status_code == 403


def test_lanxin_auth_on_supervisor_mutations_strictly_admin_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """验证真实 lanxin_auth 中间件开启时，仅 admin 可变更督导，supervisor 虽可编门店但改督导必 403。"""
    pytest.importorskip("lanxin_auth.core")
    app, _, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=True)
    auth = app.extensions["lanxin_auth"]
    client = app.test_client()

    def _cookie_for(name: str, role: str, ga: bool = False) -> str:
        return auth._sign({
            "app": "contacts",
            "sub": name,
            "name": name,
            "dn": name,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["contacts"],
            "ga": ga,
            "gr": role == "readonly_admin",
            "iat": auth.cfg.clock(),
        })

    # 先以 admin 获取真实 supervisor id
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("adm1", "admin", ga=True))
    xu = _find_sup(client, "许三林")
    sup_id = xu["id"]

    # 1) supervisor / readonly_admin / user：全部督导写接口 403，且页面无按钮
    for role in ("supervisor", "readonly_admin", "user"):
        client.set_cookie(auth.cfg.cookie_name, _cookie_for(f"u_{role}", role))
        r_page = client.get("/supervisors")
        assert r_page.status_code == 200
        html = r_page.get_data(as_text=True)
        assert 'id="mc-add-supervisor-btn"' not in html
        assert "mc-edit-sup-btn" not in html
        assert "mc-del-sup-btn" not in html

        assert client.post("/supervisors/new", data={"name": "越权"}).status_code == 403
        assert client.post(f"/supervisors/{sup_id}/edit", data={"name": "越权"}).status_code == 403
        assert client.post(f"/supervisors/{sup_id}/delete", data={}).status_code == 403
        assert client.post("/api/v1/supervisors", json={"name": "越权"}).status_code == 403
        assert client.put(f"/api/v1/supervisors/{sup_id}", json={"name": "越权"}).status_code == 403
        assert client.patch(f"/api/v1/supervisors/{sup_id}", json={"note": "越权"}).status_code == 403
        assert client.delete(f"/api/v1/supervisors/{sup_id}").status_code == 403

    # 验证 supervisor 仍保有本区域门店写权限（确认未误伤本区门店管理，同时跨区 403）
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("许三林", "supervisor"))
    r_store = client.post(
        "/api/v1/stores",
        json={
            "code": "SUP901",
            "name": "督导权限门店",
            "region": "华中区",
            "supervisor": {"name": "许三林", "phone": "18100001111"},
        },
    )
    assert r_store.status_code == 201
    assert client.post(
        "/api/v1/stores",
        json={"code": "SUP902", "name": "跨区越权门店", "region": "华北区"},
    ).status_code == 403

    # 2) 只读 service token：可读 /api/v1/supervisors，不可写督导
    client.delete_cookie(auth.cfg.cookie_name)
    svc_headers = {"X-Lanxin-Token": "svc-readonly-tok-1234567890"}
    assert client.get("/api/v1/supervisors", headers=svc_headers).status_code == 200
    assert client.post(
        "/api/v1/supervisors",
        headers=svc_headers,
        json={"name": "svc越权"},
    ).status_code == 403

    # 3) admin：完整督导 CRUD 成功
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("adm1", "admin", ga=True))
    r_adm_page = client.get("/supervisors")
    assert r_adm_page.status_code == 200
    assert 'id="mc-add-supervisor-btn"' in r_adm_page.get_data(as_text=True)

    r_adm_create = client.post(
        "/api/v1/supervisors",
        json={"name": "认证新督导", "phone": "13800005555", "regions": ["西北区"]},
    )
    assert r_adm_create.status_code == 201
    new_id = r_adm_create.get_json()["supervisor"]["id"]
    assert client.patch(
        f"/api/v1/supervisors/{new_id}",
        json={"note": "已通过认证修改"},
    ).status_code == 200
    assert client.delete(f"/api/v1/supervisors/{new_id}").status_code == 200


def test_todo_settings_ui_api_and_rbac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证 /supervisors 待办配置弹窗、/api/v1/todo-settings 及非超级管理员 403 拦截。"""
    app, _, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    client = app.test_client()

    # 1) 非 admin 角色看不到「待办配置」按钮/弹窗，POST 全返回 403
    for role in ("user", "readonly_admin", "supervisor"):
        monkeypatch.setenv("CONTACTS_DEV_USER", f"u_{role}")
        monkeypatch.setenv("CONTACTS_DEV_ROLE", role)
        r_page = client.get("/supervisors")
        assert r_page.status_code == 200
        html = r_page.get_data(as_text=True)
        assert 'id="mc-todo-settings-btn"' not in html
        assert 'id="mc-todo-settings-modal"' not in html

        r_get = client.get("/api/v1/todo-settings")
        assert r_get.status_code == 200
        assert r_get.get_json() == {
            "ok": True,
            "todo_for_supervisor": True,
            "todo_for_store": False,
        }
        assert client.post("/supervisors/todo-settings", data={"todo_for_store": "1"}).status_code == 403
        assert client.post("/api/v1/todo-settings", json={"todo_for_store": True}).status_code == 403

    # 2) admin 可见弹窗并可通过表单与 JSON API 保存配置 + 写入审计日志
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    r_adm = client.get("/supervisors")
    assert r_adm.status_code == 200
    adm_html = r_adm.get_data(as_text=True)
    assert 'id="mc-todo-settings-btn"' in adm_html
    assert 'id="mc-todo-settings-modal"' in adm_html
    assert 'action="/supervisors/todo-settings"' in adm_html
    csrf = _extract_csrf(adm_html)

    # 表单切换：关闭督导、开启门店联络人
    r_form = client.post(
        "/supervisors/todo-settings",
        data={"_csrf": csrf, "status": "active", "todo_for_store": "1"},
        follow_redirects=False,
    )
    assert r_form.status_code == 303
    assert r_form.headers["Location"].endswith("/supervisors?status=active")
    assert client.get("/api/v1/todo-settings").get_json() == {
        "ok": True,
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }

    # JSON API 切换：两者皆开
    r_api = client.post(
        "/api/v1/todo-settings",
        json={"todo_for_supervisor": True, "todo_for_store": True},
    )
    assert r_api.status_code == 200
    assert r_api.get_json() == {
        "ok": True,
        "todo_for_supervisor": True,
        "todo_for_store": True,
    }
    assert "待办配置" in client.get("/audit").get_data(as_text=True)

    # 3) 真实 lanxin_auth 中间件模式下 supervisor 仍被严格拦截 403，admin 可写
    lanxin_auth_core = pytest.importorskip("lanxin_auth.core")
    assert lanxin_auth_core is not None
    app_sso, _, _ = _setup_seeded_app(tmp_path / "sso", monkeypatch, auth_on=True)
    auth = app_sso.extensions["lanxin_auth"]
    c_sso = app_sso.test_client()

    def _cookie_for(name: str, role: str, ga: bool = False) -> str:
        return auth._sign({
            "app": "contacts",
            "sub": name,
            "name": name,
            "dn": name,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["contacts"],
            "ga": ga,
            "gr": role == "readonly_admin",
            "iat": auth.cfg.clock(),
        })

    c_sso.set_cookie(auth.cfg.cookie_name, _cookie_for("sup1", "supervisor"))
    assert c_sso.post("/api/v1/todo-settings", json={"todo_for_store": True}).status_code == 403
    assert c_sso.post("/supervisors/todo-settings", data={"todo_for_store": "1"}).status_code == 403

    c_sso.set_cookie(auth.cfg.cookie_name, _cookie_for("adm1", "admin", ga=True))
    r_sso_ok = c_sso.post("/api/v1/todo-settings", json={"todo_for_supervisor": True, "todo_for_store": True})
    assert r_sso_ok.status_code == 200
    assert r_sso_ok.get_json()["todo_for_store"] is True


def test_clean_business_ui_copy_and_audit_formatting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证网页渲染不含 CSRF、原始 seed/system/英文审计字段名或导出路径报错。"""
    app, db_file, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    client = app.test_client()

    # 模拟历史库中残留的英文审计摘要与导出异常文本
    conn = db.connect(db_file)
    with conn:
        conn.execute(
            "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary, diff_json) "
            "VALUES ('2026-12-28 10:00:00', 'seed', 'admin', 'update_store', 'YC-SH01', '云驰汽车武汉光谷用户中心', "
            "'编辑门店 YC-SH01 云驰汽车武汉光谷用户中心：name、service_managers、supervisor', '{}')"
        )
        conn.execute(
            "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary, diff_json) "
            "VALUES ('2026-12-28 09:00:00', 'system', 'admin', 'seed', '', '', "
            "'种子导入 110 家门店（来源：store_directory.json）', '{}')"
        )
        db.set_meta(conn, "export_pending", "1")
        db.set_meta(conn, "export_error", "PermissionError: /srv/secret/store_directory.json")
    conn.close()

    # 1) 首页不泄露 export_error 原始路径/异常类，且无倒三角
    home_html = client.get("/").get_data(as_text=True)
    assert "PermissionError" not in home_html
    assert "/srv/secret/" not in home_html
    assert "通讯录同步暂未完成" in home_html
    assert "" not in home_html and "" not in home_html

    # 2) 变更记录页：英文审计字段、seed/system 操作人及历史种子导入摘要均格式化为中文
    audit_html = client.get("/audit").get_data(as_text=True)
    assert "service_managers" not in audit_html
    assert "store_directory.json" not in audit_html
    assert "种子导入" not in audit_html
    assert "店名称、售后业务负责人、服务督导" in audit_html
    assert "初始化导入 110 家门店" in audit_html
    assert "系统初始化" in audit_html

    # 3) 门店详情页：创建人/更新人及历史变更记录不显示原始 seed/system/英文键
    detail_html = client.get("/stores/YC-SH01").get_data(as_text=True)
    assert "（seed）" not in detail_html
    assert "（system）" not in detail_html
    assert "service_managers" not in detail_html
    assert "系统初始化" in detail_html

    # 4) 缺失 CSRF 令牌的错误提示不暴露 CSRF 英文术语
    r_csrf = client.post("/stores/YC-SH01/retire", data={"reason": "test"})
    assert r_csrf.status_code == 400
    err_html = r_csrf.get_data(as_text=True)
    assert "CSRF" not in err_html
    assert "页面校验已过期" in err_html


def test_contacts_lanclaw_notifications_and_unified_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    from lanxin_contacts import feishu as mc_feishu

    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    monkeypatch.delenv("CONTACTS_NOTIFY_RULES_FILE", raising=False)
    monkeypatch.setenv("CONTACTS_DB", str(db_file))
    monkeypatch.setenv("CONTACTS_ADMIN_REMIND_PHONES", "13700137000")

    app = web.create_app(db_file=str(db_file), export_file=str(exp_file), phone_resolver=_fake_resolver)
    client = app.test_client()

    # 1) 通知管理页面渲染与零三角校验
    r_page = client.get("/notifications")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert "通知管理" in html
    assert "门店联系人或飞书账号缺漏巡检" in html
    assert "" not in html and "" not in html

    # 2) 只读管理员可查看通知管理不可修改；督导 / 门店 / 普通用户无权访问通知管理（403）
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "readonly_admin")
    assert client.get("/notifications").status_code == 200
    assert client.post("/api/notifications/rules", json={"name": "越权修改"}).status_code == 403
    for blocked_role in ("supervisor", "store", "user"):
        monkeypatch.setenv("CONTACTS_DEV_ROLE", blocked_role)
        assert client.get("/notifications").status_code == 403
        assert client.post("/api/notifications/rules", json={"name": "越权修改"}).status_code == 403

    # 3) 管理员保存规则并自动同步数据库待办开关
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    r_save = client.post(
        "/api/notifications/rules",
        json={
            "id": "contacts_incomplete_patrol",
            "name": "门店联络人信息缺漏每日巡检提醒",
            "enabled": True,
            "trigger_type": "contact_incomplete_patrol",
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["supervisor"],
            "title_template": "待补全门店联络人",
            "body_template": "涉及门店：{门店名称}",
            "todo_summary_template": "补全门店：{门店名称}",
        },
    )
    assert r_save.status_code == 200
    conn = db.connect(db_file)
    todo_cfg = ops.get_todo_settings(conn)
    assert todo_cfg["todo_for_supervisor"] is False and todo_cfg["todo_for_store"] is False

    # 4) 启用 LanClaw 后，FeishuClient 与门店退网状态变更均走统一接口
    monkeypatch.setenv("LANXIN_LANCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "test-hc-token")
    hc_calls: list[tuple[str, dict]] = []

    def fake_hc_open(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        hc_calls.append((url, body))
        if url.endswith("/api/v1/notify/resolve-phones"):
            return io.BytesIO(json.dumps({"ok": True, "resolved": {"13800138000": "ou_contacts_138"}}).encode())
        return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": "om_c_1"}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)
    fc = mc_feishu.FeishuClient(app_id="", app_secret="")
    assert fc.is_configured is True
    assert fc.resolve_phones_batch(["13800138000"]) == {"13800138000": "ou_contacts_138"}
    assert fc.send_text("ou_contacts_138", "测试提醒") == {"message_id": "om_c_1"}

    ops.create_store(
        conn,
        code="MSCTEST99",
        name="武汉测试中心",
        region="华中区",
        province="湖北省",
        city="武汉市",
        district="江夏区",
        supervisor={"name": "张督导", "phone": "13800138000"},
        service_managers=[],
        actor="管理员",
        resolver=_fake_resolver,
    )
    from lanxin_contacts import sync_job as mc_sync

    # 巡检规则设为仅发通知（delivery_mode=notify），不应下发待办，且通过 lanclaw_context 传递门店与规则元数据
    rem_res = mc_sync.run_reminders(conn, dry_run=False, resolver=_fake_resolver)
    assert rem_res["supervisor_sent_count"] >= 1
    assert rem_res["todos"]["created_count"] == 0
    conn.close()
    send_calls = [b for u, b in hc_calls if u.endswith("/api/v1/notify/send")]
    assert any(b.get("biz_key") == "store-change:MSCTEST99:新增门店" and b.get("recipient_role") == "admin" for b in send_calls)
    assert any(b.get("rule_id") == "contacts_incomplete_patrol" and b.get("store_code") == "MSCTEST99" for b in send_calls)

    # 5) 反向校验：通过 /api/v1/todo-settings 修改待办配置后，通知管理配置源同步联动，零冲突
    r_ts = client.post("/api/v1/todo-settings", json={"todo_for_supervisor": True, "todo_for_store": True})
    assert r_ts.status_code == 200
    patrol_after = app.extensions["lanclaw_notify_store"].get_rule("contacts_incomplete_patrol")
    assert patrol_after is not None
    assert patrol_after["delivery_mode"] == "both"
    assert "supervisor" in patrol_after["recipient_roles"] and "store" in patrol_after["recipient_roles"]

    # 6) --sync-only 静默同步不触发任何提醒发送
    sync_calls: list[str] = []
    monkeypatch.setattr(mc_sync, "run_reminders", lambda *a, **kw: sync_calls.append("remind") or {})
    monkeypatch.setattr(mc_sync, "sync_from_bitable", lambda *a, **kw: {"status": "ok"})
    conn2 = db.connect(db_file)
    try:
        res_sync_only = mc_sync.run_daily_job(conn2, do_sync=True, do_remind=False, dry_run=True)
    finally:
        conn2.close()
    assert res_sync_only["remind"] is None
    assert sync_calls == []


def test_privacy_masking_edit_form_preservation_and_id_cards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证编辑表单不预填明文手机号、提交脱敏值保留原号、改新号重解析，且 18 位身份证号全链脱敏。"""
    import io
    import openpyxl

    app, db_file, exp_file = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    client = app.test_client()

    # 1) /supervisors 弹窗 JSON 不含明文手机号，且提交原脱敏值保留数据库原号
    sup_html = client.get("/supervisors").get_data(as_text=True)
    assert "18100001111" not in sup_html
    assert "181****1111" in sup_html
    csrf = _extract_csrf(sup_html)
    xu = _find_sup(client, "许三林")
    r_sup_keep = client.post(
        f"/supervisors/{xu['id']}/edit",
        data={
            "_csrf": csrf,
            "status": "active",
            "name": "许三林",
            "phone": "181****1111",
            "regions": ["华中区"],
            "note": "证件42010119900101123X 备用13900008888",
        },
        follow_redirects=False,
    )
    assert r_sup_keep.status_code == 303
    conn = db.connect(db_file)
    try:
        db_xu = ops.get_supervisor(conn, xu["id"])
        assert db_xu is not None and db_xu["phone"] == "18100001111"
        assert db_xu["open_id"] == "ou_hc_1111"
    finally:
        conn.close()

    # 浏览器 API 与 HTML 中备注里的 18 位身份证号和手机号均脱敏
    xu_after = _find_sup(client, "许三林")
    assert "420101********123X" in xu_after["note"]
    assert "139****8888" in xu_after["note"]
    assert "42010119900101123X" not in xu_after["note"]
    assert "13900008888" not in xu_after["note"]
    sup_html2 = client.get("/supervisors").get_data(as_text=True)
    assert "42010119900101123X" not in sup_html2 and "13900008888" not in sup_html2

    # 2) /stores/YC-SH01/edit 不预填明文手机号，原样提交保留原号与 open_id；改新号则更新并重解析
    edit_html = client.get("/stores/YC-SH01/edit").get_data(as_text=True)
    assert "18100001111" not in edit_html and "13500002222" not in edit_html
    assert "181****1111" in edit_html and "135****2222" in edit_html
    csrf_edit = _extract_csrf(edit_html)

    r_keep = client.post(
        "/stores/YC-SH01/edit",
        data={
            "_csrf": csrf_edit,
            "name": "云驰汽车武汉光谷用户中心",
            "region": "华中区",
            "province": "湖北省",
            "city": "武汉市",
            "district": "江夏区",
            "note": "法人身份证420101198805061234 联系13700006666",
            "supervisor_name": "许三林",
            "supervisor_phone": "181****1111",
            "manager_name_1": "金铃伟",
            "manager_phone_1": "135****2222",
        },
        follow_redirects=False,
    )
    assert r_keep.status_code == 303
    conn = db.connect(db_file)
    try:
        db_st = ops.get_store(conn, "YC-SH01")
        assert db_st["supervisor"]["phone"] == "18100001111"
        assert db_st["service_managers"][0]["phone"] == "13500002222"
        assert db_st["service_managers"][0]["open_id"] == "ou_hc_2222"
    finally:
        conn.close()

    # 详情页、API、CSV、XLSX 全部屏蔽 18 位身份证号和 11 位手机号，且无“已脱敏”自白文案
    detail_html = client.get("/stores/YC-SH01").get_data(as_text=True)
    assert "420101********1234" in detail_html and "137****6666" in detail_html
    assert "420101198805061234" not in detail_html and "13700006666" not in detail_html
    assert "已脱敏" not in detail_html

    api_audit_raw = json.dumps(client.get("/api/v1/audit?limit=20").get_json(), ensure_ascii=False)
    assert "18100001111" not in api_audit_raw and "13500002222" not in api_audit_raw
    assert "420101198805061234" not in api_audit_raw and "13700006666" not in api_audit_raw

    csv_body = client.get("/export.csv").get_data(as_text=True)
    assert "420101********1234" in csv_body and "137****6666" in csv_body
    assert "420101198805061234" not in csv_body and "18100001111" not in csv_body

    wb = openpyxl.load_workbook(io.BytesIO(client.get("/export.xlsx").data))
    xlsx_vals = " ".join(str(c) for row in wb.active.iter_rows(values_only=True) for c in row if c)
    assert "420101********1234" in xlsx_vals and "181****1111" in xlsx_vals
    assert "420101198805061234" not in xlsx_vals and "18100001111" not in xlsx_vals

    # 3) 输入新 11 位手机号则更新数据库并重新解析 open_id，磁盘导出同步为新明文号
    r_change = client.post(
        "/stores/YC-SH01/edit",
        data={
            "_csrf": csrf_edit,
            "name": "云驰汽车武汉光谷用户中心",
            "region": "华中区",
            "province": "湖北省",
            "city": "武汉市",
            "district": "江夏区",
            "note": "",
            "supervisor_name": "许三林",
            "supervisor_phone": "181****1111",
            "manager_name_1": "金铃伟",
            "manager_phone_1": "15900007788",
        },
        follow_redirects=False,
    )
    assert r_change.status_code == 303
    conn = db.connect(db_file)
    try:
        db_st2 = ops.get_store(conn, "YC-SH01")
        assert db_st2["supervisor"]["phone"] == "18100001111"
        assert db_st2["service_managers"][0]["phone"] == "15900007788"
        assert db_st2["service_managers"][0]["open_id"] == "ou_hc_7788"
    finally:
        conn.close()
    disk_dir = json.loads(exp_file.read_text(encoding="utf-8"))
    hub_disk = next(s for s in disk_dir["stores"] if s["code"] == "YC-SH01")
    assert hub_disk["service_managers"][0]["phone"] == "15900007788"
    assert hub_disk["service_managers"][0]["open_id"] == "ou_hc_7788"

    # 4) 新增门店从下拉选中已有督导（带脱敏号）可正确还原数据库真实手机号并解析 open_id
    new_html = client.get("/stores/new").get_data(as_text=True)
    assert "18100001111" not in new_html and "181****1111" in new_html
    csrf_new = _extract_csrf(new_html)
    r_new_masked = client.post(
        "/stores/new",
        data={
            "_csrf": csrf_new,
            "code": "MSCHUB777",
            "name": "云驰武汉新建店",
            "region": "华中区",
            "province": "湖北省",
            "city": "武汉市",
            "district": "汉阳区",
            "supervisor_name": "许三林",
            "supervisor_phone": "181****1111",
        },
        follow_redirects=False,
    )
    assert r_new_masked.status_code == 303
    conn = db.connect(db_file)
    try:
        db_new = ops.get_store(conn, "MSCHUB777")
        assert db_new["supervisor"]["phone"] == "18100001111"
        assert db_new["supervisor"]["open_id"] == "ou_hc_1111"
    finally:
        conn.close()


def test_stage2_no_manual_sync_buttons_floating_alerts_and_brand_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证移除全部手动同步/刷新按钮、顶部提示升级为浮层且保留自动同步后端，同时完成品牌更名约束。"""
    app, db_file, _ = _setup_seeded_app(tmp_path, monkeypatch, auth_on=False)
    monkeypatch.setenv("CONTACTS_DEV_USER", "superadm")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")

    # 人为制造未解析 open_id 与 export_pending=1，确认管理员页面也不出现任何手动同步/刷新按钮或占流 inline alert
    conn = db.connect(db_file)
    with conn:
        conn.execute("UPDATE store_contacts SET open_id = '' WHERE store_code = 'YC-SH01'")
        db.set_meta(conn, "export_pending", "1")
    conn.close()

    client = app.test_client()
    for path in (
        "/",
        "/stores/YC-SH01",
        "/stores/new",
        "/stores/YC-SH01/edit",
        "/supervisors",
        "/audit",
        "/notifications",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"unexpected status on {path}"
        html = resp.get_data(as_text=True)
        body_html = html.split("<body", 1)[1]
        assert "云驰服务运营" not in html, f"old brand leaked on {path}"
        assert "交付服务部 · 服务运营" in body_html, f"footer attribution missing on {path}"
        assert "/actions/resolve-open-ids" not in body_html, f"manual sync form still rendered on {path}"
        buttons_and_links = re.findall(r"<(?:button|a)\b[^>]*>.*?</(?:button|a)>", body_html, flags=re.S | re.I)
        for ctrl in buttons_and_links:
            ctrl_txt = re.sub(r"<[^>]+>", "", ctrl).strip()
            for banned in ("同步飞书账号", "同步多维表格", "立即同步", "手动同步", "重新同步", "刷新"):
                assert banned not in ctrl_txt, f"manual sync/refresh control {ctrl_txt!r} found on {path}"
        if path != "/audit":
            assert "同步飞书账号" not in body_html, f"manual feishu sync button still rendered on {path}"
        assert "同步多维表格" not in body_html, f"manual bitable sync button still rendered on {path}"
        assert "立即同步" not in body_html and "手动同步" not in body_html and "重新同步" not in body_html
        # 引入统一浮层反馈底座
        assert "window.LanxinFeedback" in html

    # 1) export_pending 提示使用 .ant-alert-toast-auto + hidden，零文档流占位
    home_html = client.get("/").get_data(as_text=True)
    assert 'class="ant-alert ant-alert-warning ant-alert-toast-auto"' in home_html
    assert "通讯录同步暂未完成" in home_html

    # 2) 操作后 flash 消息渲染为 .ant-alert-toast-auto（且不重复输出 data-af-toast）
    csrf = _extract_csrf(home_html)
    r_ret = client.post(
        "/stores/YC-SH01/retire",
        data={"_csrf": csrf, "reason": "Stage2 浮层校验"},
        follow_redirects=True,
    )
    assert r_ret.status_code == 200
    ret_html = r_ret.get_data(as_text=True)
    assert 'class="ant-alert ant-alert-success ant-alert-toast-auto"' in ret_html
    assert "data-af-toast=" not in ret_html
    # 退网门店详情页不渲染顶部占流 ant-alert，退网信息展示在门店基础信息卡片内
    assert 'class="ant-alert ant-alert-warning ant-mb-4"' not in ret_html
    assert "该门店已退网" in ret_html
    assert "原因：Stage2 浮层校验" in ret_html

    # 3) 自动同步后端能力保持完整（ops.resolve_missing_open_ids 与 /api/v1/resolve-open-ids 仍正常工作）
    r_api_resolve = client.post("/api/v1/resolve-open-ids", json={})
    assert r_api_resolve.status_code == 200
    assert r_api_resolve.get_json()["ok"] is True
