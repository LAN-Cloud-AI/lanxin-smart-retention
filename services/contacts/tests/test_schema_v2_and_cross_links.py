"""Schema v2 (20 Bitable fields), merge sync, 7-system cross-links, and exports tests."""

from __future__ import annotations

import io
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parent.parent
AUTH_ROOT = ROOT.parent / "lanxin-1" / "lanxin-auth"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if AUTH_ROOT.exists() and str(AUTH_ROOT) not in sys.path:
    sys.path.insert(0, str(AUTH_ROOT))

from lanxin_contacts import db, export, ops, sync_job, web  # noqa: E402


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


def _create_v1_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL,
            province TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            retired_at TEXT NOT NULL DEFAULT '',
            retired_reason TEXT NOT NULL DEFAULT '',
            retired_by TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            seq INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'seed',
            updated_by TEXT NOT NULL DEFAULT 'seed'
        );
        CREATE TABLE store_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_code TEXT NOT NULL REFERENCES stores(code) ON DELETE CASCADE,
            role TEXT NOT NULL,
            slot INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            open_id TEXT NOT NULL DEFAULT '',
            open_id_resolved_at TEXT NOT NULL DEFAULT '',
            UNIQUE(store_code, role, slot)
        );
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            actor TEXT NOT NULL,
            actor_role TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            store_code TEXT NOT NULL DEFAULT '',
            store_name TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL,
            diff_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE supervisors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            phone TEXT NOT NULL DEFAULT '',
            open_id TEXT NOT NULL DEFAULT '',
            open_id_resolved_at TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'system',
            updated_by TEXT NOT NULL DEFAULT 'system'
        );
        CREATE TABLE supervisor_regions (
            region TEXT PRIMARY KEY,
            supervisor_id INTEGER NOT NULL REFERENCES supervisors(id) ON DELETE CASCADE
        );
        INSERT INTO meta(key, value) VALUES ('schema_version', '1');
        INSERT INTO stores(code, name, region, province, city, district, status, created_at, updated_at)
        VALUES ('YC-SH01', '云驰汽车武汉光谷用户中心', '华中区', '湖北省', '武汉市', '江夏区', 'active', '2026-01-01 00:00:00', '2026-01-01 00:00:00');
        INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at)
        VALUES ('YC-SH01', 'supervisor', 1, '许三林', '18100001111', 'ou_sup_1', '2026-01-01 00:00:00');
        """
    )
    conn.commit()
    conn.close()


def test_v1_to_v2_migration_is_idempotent(tmp_path: Path):
    db_file = tmp_path / "legacy_v1.sqlite3"
    _create_v1_db(db_file)

    conn = db.connect(db_file)
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(stores)").fetchall()}
    for col in ops.STORE_EXT_FIELDS:
        assert col in cols, f"missing migrated column {col}"
    assert db.get_meta(conn, "schema_version") == "2"

    indexes = {str(r["name"]) for r in conn.execute("PRAGMA index_list(stores)").fetchall()}
    assert "idx_stores_store_type" in indexes
    assert "idx_stores_legacy_code" in indexes

    store = ops.get_store(conn, "YC-SH01")
    assert store is not None
    assert store["supervisor"]["open_id"] == "ou_sup_1"
    assert store["store_type"] == ""
    conn.close()

    # Re-opening must be idempotent
    conn2 = db.connect(db_file)
    assert db.get_meta(conn2, "schema_version") == "2"
    assert ops.get_store(conn2, "YC-SH01")["name"] == "云驰汽车武汉光谷用户中心"
    conn2.close()


def test_bitable_20_fields_parse_and_merge_strategy(tmp_path: Path):
    # Date helper checks (ms timestamp -> Beijing YYYY-MM-DD, string formats)
    # 2024-06-15 00:00:00+08:00 == 1718380800000 ms
    assert sync_job.extract_bitable_date(1718380800000) == "2024-06-15"
    assert sync_job.extract_bitable_date(1718380800) == "2024-06-15"
    assert sync_job.extract_bitable_date("2024/6/5") == "2024-06-05"
    assert sync_job.extract_bitable_date("2024-06-15 10:30:00") == "2024-06-15"
    assert sync_job.extract_bitable_date("") == ""
    assert sync_job.extract_bitable_people_or_text([{"name": "张工"}, {"name": "李工"}]) == "张工、李工"

    db_file = tmp_path / "sync_v2.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)

    full_record: dict[str, Any] = {
        "record_id": "rec_v2_1",
        "fields": {
            "店代码": "YC-SH01",
            "店名称": "云驰汽车武汉光谷用户中心",
            "门店全称": "武汉云驰光谷汽车销售服务有限公司",
            "原代码": "oldhub02",
            "原门店名称": "武汉光谷老体验中心",
            "门店类型": "直营店",
            "门店功能": "交付+服务",
            "区域": "华中2区",
            "门店省": "湖北省",
            "门店市": "武汉市",
            "门店区": "江夏区",
            "门店地址": "武汉市江夏区光谷大道88号（联系人 13800138000）",
            "门店邮箱": "guanggu@lanxin.invalid",
            "入网时间": 1718380800000,
            "技术支援": [{"id": "ou_tech_1", "name": "王技师"}],
            "技术大区": "中南技术大区",
            "技术援助区域": "华中片区",
            "督导": [{"id": "ou_sup_1", "name": "许三林"}],
            "督导手机号": "18100001111",
            "门店售后业务负责人 1": [{"id": "ou_mgr_1", "name": "金铃伟"}],
            "售后业务负责人手机号 1": "13500002222",
        },
    }

    parsed = sync_job.parse_source_record(full_record)
    assert parsed is not None
    assert parsed["code"] == "YC-SH01"
    assert parsed["region"] == "华中区"
    assert parsed["full_name"] == "武汉云驰光谷汽车销售服务有限公司"
    assert parsed["legacy_code"] == "OLDHUB02"
    assert parsed["legacy_name"] == "武汉光谷老体验中心"
    assert parsed["store_type"] == "直营店"
    assert parsed["store_func"] == "交付+服务"
    assert parsed["joined_at"] == "2024-06-15"
    assert parsed["tech_support"] == "王技师"
    assert parsed["tech_director"] == "中南技术大区"
    assert parsed["tech_region"] == "华中片区"

    # Round 1: Bitable inserts store with all 20 fields
    res1 = sync_job.sync_from_bitable(
        conn,
        source_records=[full_record],
        export_out=exp_file,
        resolver=lambda phones: {p: f"ou_res_{p[-4:]}" for p in phones},
    )
    assert res1["added_codes"] == ["YC-SH01"]
    st1 = ops.get_store(conn, "YC-SH01")
    assert st1 is not None
    assert st1["store_type"] == "直营店"
    assert st1["store_func"] == "交付+服务"
    assert st1["joined_at"] == "2024-06-15"
    assert st1["legacy_code"] == "OLDHUB02"
    assert st1["tech_support"] == "王技师"
    assert st1["supervisor"]["open_id"] == "ou_sup_1"
    assert st1["service_managers"][0]["open_id"] == "ou_mgr_1"

    # Disk export contains all 11 extended fields
    disk_payload = json.loads(exp_file.read_text(encoding="utf-8"))
    disk_store = disk_payload["stores"][0]
    for f in ops.STORE_EXT_FIELDS:
        assert f in disk_store
    assert disk_store["store_type"] == "直营店"
    assert disk_store["joined_at"] == "2024-06-15"

    # Manual edit adds note & email
    ops.update_store(
        conn,
        "YC-SH01",
        name=st1["name"],
        region=st1["region"],
        province=st1["province"],
        city=st1["city"],
        district=st1["district"],
        note="人工维护备注",
        email="manual-keep@lanxin.invalid",
        tech_support="人工指定技师",
        supervisor=st1["supervisor"],
        service_managers=st1["service_managers"],
        actor="测试管理员",
    )

    # Round 2: Bitable updates store_type & address, leaves email & tech_support empty
    partial_record = {
        "record_id": "rec_v2_1",
        "fields": {
            "店代码": "YC-SH01",
            "店名称": "云驰汽车武汉光谷用户中心",
            "门店类型": "代理店",
            "门店地址": "武汉市江夏区新光谷大道99号",
            "门店邮箱": "",
            "技术支援": "",
            "区域": "华中区",
            "门店省": "湖北省",
            "门店市": "武汉市",
            "门店区": "江夏区",
        },
    }
    res2 = sync_job.sync_from_bitable(
        conn,
        source_records=[partial_record],
        export_out=exp_file,
        resolver=lambda phones: {},
    )
    assert any(u["code"] == "YC-SH01" for u in res2["updated_stores"])
    st2 = ops.get_store(conn, "YC-SH01")
    assert st2 is not None
    # Non-empty Bitable fields updated
    assert st2["store_type"] == "代理店"
    assert st2["address"] == "武汉市江夏区新光谷大道99号"
    # Empty Bitable fields preserved manual DB values
    assert st2["email"] == "manual-keep@lanxin.invalid"
    assert st2["tech_support"] == "人工指定技师"
    assert st2["note"] == "人工维护备注"
    # Existing supervisor, managers & open_ids untouched
    assert st2["supervisor"]["name"] == "许三林"
    assert st2["supervisor"]["open_id"] == "ou_sup_1"
    assert st2["service_managers"][0]["name"] == "金铃伟"
    assert st2["service_managers"][0]["open_id"] == "ou_mgr_1"
    conn.close()


def test_sync_cli_skip_remind_alias(monkeypatch, tmp_path: Path):
    called: dict[str, Any] = {}

    def fake_run_daily_job(conn, **kwargs):
        called.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(sync_job, "run_daily_job", fake_run_daily_job)
    rc = sync_job.main(["--skip-remind", "--db", str(tmp_path / "c.sqlite3")])
    assert rc == 0
    assert called["do_sync"] is True
    assert called["do_remind"] is False


def test_web_detail_cross_links_edit_api_and_exports(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    db_file = tmp_path / "web_v2.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    app = web.create_app(
        db_file=db_file,
        export_file=exp_file,
        phone_resolver=lambda phones: {p: f"ou_w_{p[-4:]}" for p in phones},
    )
    client = app.test_client()

    # Create store via API with all 11 extended fields (including sensitive phone & ID in address)
    r_create = client.post(
        "/api/v1/stores",
        json={
            "code": "YC-SH01",
            "name": "云驰汽车武汉光谷用户中心",
            "full_name": "武汉云驰光谷汽车销售服务有限公司",
            "legacy_code": "oldhub02",
            "legacy_name": "光谷旧中心",
            "store_type": "直营店",
            "store_func": "交付+服务",
            "region": "华中区",
            "province": "湖北省",
            "city": "武汉市",
            "district": "江夏区",
            "address": "光谷大道88号 联系 13800138000 证件 420101199001011234",
            "email": "hub002@lanxin.invalid",
            "joined_at": "2024-06-15",
            "tech_support": "王技师",
            "tech_director": "中南技术大区",
            "tech_region": "华中片区",
            "supervisor": {"name": "许三林", "phone": "18100001111"},
            "service_managers": [{"name": "金铃伟", "phone": "13500002222"}],
        },
    )
    assert r_create.status_code == 201
    created = r_create.get_json()["store"]
    assert created["store_type"] == "直营店"
    assert created["legacy_code"] == "OLDHUB02"
    assert "138****8000" in created["address"]
    assert "420101********1234" in created["address"]
    assert "13800138000" not in created["address"]
    assert "420101199001011234" not in created["address"]

    # Partial PATCH without ext fields preserves all 11 ext fields
    r_patch = client.patch("/api/v1/stores/YC-SH01", json={"note": "仅更新备注"})
    assert r_patch.status_code == 200
    patched = r_patch.get_json()["store"]
    assert patched["note"] == "仅更新备注"
    assert patched["store_type"] == "直营店"
    assert patched["full_name"] == "武汉云驰光谷汽车销售服务有限公司"
    assert patched["joined_at"] == "2024-06-15"

    # GET /stores/YC-SH01 renders 7-system switcher + all 11 fields + privacy masking + AGENTS.md compliance
    r_detail = client.get("/stores/YC-SH01", headers={"X-Forwarded-Host": "portal.example.invalid"})
    assert r_detail.status_code == 200
    html = r_detail.get_data(as_text=True)
    assert "mc-cross-nav" in html
    assert "跨系统直达" in html
    for label in ("门店总档案", "兰芯联络人", "企业微信管理", "区域报表", "NSS 问卷提醒", "事故车提醒", "VIP 保养提醒"):
        assert label in html, f"missing cross-link label {label}"
    for path_frag in (
        "/segments/stores/YC-SH01",
        "/contacts/stores/YC-SH01",
        "/timeout/stores/YC-SH01",
        "/report/stores/YC-SH01",
        "/nss/stores/YC-SH01",
        "/accident/stores/YC-SH01",
        "/vip/stores/YC-SH01",
    ):
        assert path_frag in html, f"missing cross-link url {path_frag}"
    assert 'class="is-current" aria-current="page"' in html
    # Extended fields visible, sensitive values masked
    assert "武汉云驰光谷汽车销售服务有限公司" in html
    assert "直营店" in html
    assert "交付+服务" in html
    assert "OLDHUB02" in html
    assert "光谷旧中心" in html
    assert "2024-06-15" in html
    assert "王技师" in html
    assert "中南技术大区" in html
    assert "华中片区" in html
    assert "138****8000" in html
    assert "420101********1234" in html
    assert "13800138000" not in html
    assert "420101199001011234" not in html
    # AGENTS.md UI redlines
    assert "" not in html and "" not in html
    assert "已脱敏" not in html
    assert 'class="ant-page-header-sub' not in html

    # GET & POST /stores/YC-SH01/edit roundtrip for all 11 extended fields
    r_edit_get = client.get("/stores/YC-SH01/edit")
    assert r_edit_get.status_code == 200
    edit_html = r_edit_get.get_data(as_text=True)
    assert "" not in edit_html and "" not in edit_html
    csrf = _extract_csrf(edit_html)
    r_edit_post = client.post(
        "/stores/YC-SH01/edit",
        data={
            "_csrf": csrf,
            "name": "云驰汽车武汉光谷用户中心",
            "full_name": "武汉云驰光谷新全称有限公司",
            "legacy_code": "NEWHUB02",
            "legacy_name": "新历史名称",
            "store_type": "代理店",
            "store_func": "服务中心",
            "region": "华中区",
            "province": "湖北省",
            "city": "武汉市",
            "district": "江夏区",
            "address": "光谷新路100号",
            "email": "new@lanxin.invalid",
            "joined_at": "2025-01-20",
            "tech_support": "赵技师",
            "tech_director": "华中技术大区",
            "tech_region": "鄂赣片区",
            "note": "表单编辑更新",
            "supervisor_name": "许三林",
            "supervisor_phone": "181****1111",
            "manager_name_1": "金铃伟",
            "manager_phone_1": "135****2222",
        },
        follow_redirects=False,
    )
    assert r_edit_post.status_code == 303

    r_get = client.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert r_get["full_name"] == "武汉云驰光谷新全称有限公司"
    assert r_get["store_type"] == "代理店"
    assert r_get["store_func"] == "服务中心"
    assert r_get["legacy_code"] == "NEWHUB02"
    assert r_get["joined_at"] == "2025-01-20"
    assert r_get["tech_support"] == "赵技师"

    # CSV & XLSX export contain all 11 new headers & values
    csv_text = client.get("/export.csv").get_data(as_text=True)
    for col_hdr in ("门店全称", "门店类型", "门店功能", "门店地址", "门店邮箱", "入网时间", "原代码", "原门店名称", "技术支援", "技术大区", "技术援助区域"):
        assert col_hdr in csv_text
    assert "武汉云驰光谷新全称有限公司" in csv_text
    assert "代理店" in csv_text
    assert "NEWHUB02" in csv_text

    wb = openpyxl.load_workbook(io.BytesIO(client.get("/export.xlsx").data))
    ws = wb.active
    xlsx_headers = [c for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    assert "门店全称" in xlsx_headers
    assert "技术援助区域" in xlsx_headers
    xlsx_row2 = [c for c in next(ws.iter_rows(min_row=2, max_row=2, values_only=True))]
    assert "武汉云驰光谷新全称有限公司" in xlsx_row2
    assert "鄂赣片区" in xlsx_row2

    # 未知门店码：Web 详情页返回 HTTP 200 友好空态并保留 7 系统切换栏；API 仍返回 404 JSON
    r_unknown = client.get(
        "/stores/unknownstore999",
        headers={"X-Forwarded-Host": "portal.example.invalid"},
    )
    assert r_unknown.status_code == 200
    u_html = r_unknown.get_data(as_text=True)
    assert "UNKNOWNSTORE999" in u_html
    assert "mc-cross-nav" in u_html
    for path_frag in (
        "/segments/stores/UNKNOWNSTORE999",
        "/contacts/stores/UNKNOWNSTORE999",
        "/timeout/stores/UNKNOWNSTORE999",
        "/report/stores/UNKNOWNSTORE999",
        "/nss/stores/UNKNOWNSTORE999",
        "/accident/stores/UNKNOWNSTORE999",
        "/vip/stores/UNKNOWNSTORE999",
    ):
        assert path_frag in u_html, f"missing unknown cross-link {path_frag}"
    assert 'class="is-current" aria-current="page"' in u_html
    assert "" not in u_html and "" not in u_html
    assert "已脱敏" not in u_html
    assert 'class="ant-page-header-sub' not in u_html

    r_api_unknown = client.get("/api/v1/stores/UNKNOWNSTORE999")
    assert r_api_unknown.status_code == 404
    assert r_api_unknown.get_json()["ok"] is False

    # 含 11 位手机号的门店邮箱在页面、浏览器 API 与 CSV/XLSX 导出全链路脱敏，且编辑不改动邮箱时不损坏原值
    r_mail_store = client.post(
        "/api/v1/stores",
        json={
            "code": "MSCSHS001",
            "name": "上海邮箱脱敏测试店",
            "region": "华东区",
            "province": "上海市",
            "city": "上海市",
            "district": "浦东新区",
            "email": "13912345678@qq.com",
            "supervisor": {"name": "许三林", "phone": "18100001111"},
            "service_managers": [{"name": "李经理", "phone": "13500003333"}],
        },
    )
    assert r_mail_store.status_code == 201
    assert r_mail_store.get_json()["store"]["email"] == "139****5678@qq.com"

    for endpoint in ("/", "/stores/MSCSHS001", "/api/v1/stores/MSCSHS001", "/api/v1/directory", "/export.csv"):
        body = client.get(endpoint).get_data(as_text=True)
        assert "13912345678" not in body, f"raw phone leaked in email on {endpoint}"
        if endpoint != "/":
            assert "139****5678@qq.com" in body, f"masked email missing on {endpoint}"

    wb_mail = openpyxl.load_workbook(io.BytesIO(client.get("/export.xlsx").data))
    xlsx_all = " ".join(str(c) for row in wb_mail.active.iter_rows(values_only=True) for c in row if c)
    assert "13912345678" not in xlsx_all
    assert "139****5678@qq.com" in xlsx_all

    # 表单打开编辑页再保存（未改邮箱），库中原邮箱保持不变
    edit_mail_html = client.get("/stores/MSCSHS001/edit").get_data(as_text=True)
    assert "13912345678" not in edit_mail_html
    assert "139****5678@qq.com" in edit_mail_html
    csrf2 = _extract_csrf(edit_mail_html)
    r_keep_mail = client.post(
        "/stores/MSCSHS001/edit",
        data={
            "_csrf": csrf2,
            "name": "上海邮箱脱敏测试店",
            "region": "华东区",
            "province": "上海市",
            "city": "上海市",
            "district": "浦东新区",
            "email": "139****5678@qq.com",
            "note": "仅更新备注不改邮箱",
            "supervisor_name": "许三林",
            "supervisor_phone": "181****1111",
            "manager_name_1": "李经理",
            "manager_phone_1": "135****3333",
        },
        follow_redirects=False,
    )
    assert r_keep_mail.status_code == 303
    conn_chk = db.connect(db_file)
    try:
        assert ops.get_store(conn_chk, "MSCSHS001")["email"] == "13912345678@qq.com"
    finally:
        conn_chk.close()
