from __future__ import annotations

import json
import sqlite3

from lanxin_mcp.datasources import nss, stores, vip
from lanxin_mcp.masking import mask_name, mask_vin
from tests.conftest import VIN_A, VIN_B, VIN_D, VIN_E


def test_nss_get_status(settings):
    status = nss.get_status(data_dir=settings.nss_data_dir)
    assert status["ok"] is True
    assert status["synced_at"] == "2026-01-02 08:00:00"
    assert status["store_count"] == 2
    assert status["supervisor_count"] == 2
    assert status["supervisor_region_count"] == 2
    assert status["sent_total"] == 2
    assert status["sent_count"] == 2
    assert status["last_sent_at"] == "2026-01-02T09:00:00+08:00"
    assert status["vehicles_count"] == 3
    assert status["pending_count"] == 2
    assert status["unmatched_count"] == 1
    assert status["weekly_report_state"] == {
        "weeks": 1, "latest_week": "2026-01-05", "statuses": {"sent": 1},
    }
    assert status["missing_files"] == []
    assert status["errors"] == []


def test_nss_status_missing_and_corrupt(tmp_path):
    missing = nss.get_status(data_dir=tmp_path / "no-such-dir")
    assert missing["ok"] is False
    assert "stores.json" in missing["missing_files"]
    assert missing["store_count"] == 0
    empty_dir = tmp_path / "empty-nss"
    empty_dir.mkdir()
    empty = nss.get_status(data_dir=empty_dir)
    assert empty["ok"] is False
    assert "stores.json" in empty["missing_files"]
    corrupt_dir = tmp_path / "corrupt-nss"
    corrupt_dir.mkdir()
    (corrupt_dir / "stores.json").write_text("{broken", encoding="utf-8")
    (corrupt_dir / "sent_log.json").write_text("{broken", encoding="utf-8")
    corrupt = nss.get_status(data_dir=corrupt_dir)
    assert corrupt["ok"] is False
    assert corrupt["store_count"] == 0 and corrupt["sent_total"] == 0
    assert any("stores.json" in e for e in corrupt["errors"])
    assert nss.get_status(data_dir="")["ok"] is False


def test_nss_query_sent_log(settings):
    res = nss.query_sent_log(data_dir=settings.nss_data_dir)
    assert res["ok"] is True and res["total"] == 2
    assert [i["vin"] for i in res["items"]] == [VIN_A, VIN_B]
    first = res["items"][0]
    assert first["recipients"][0]["phone"] == "000****0001"
    assert first["recipients"][0]["name"] == "张三"
    assert first["key"] == f"{VIN_A}:2026-01-02"
    assert "open_id" not in json.dumps(res, ensure_ascii=False)

    full = nss.query_sent_log(full_detail=True, data_dir=settings.nss_data_dir)
    assert full["items"][0]["vin"] == VIN_A
    assert full["items"][0]["key"] == f"{VIN_A}:2026-01-02"
    assert full["items"][0]["recipients"][0]["name"] == "张三"
    # 手机号即使 full_detail 也脱敏
    assert full["items"][0]["recipients"][0]["phone"] == "000****0001"

    # 有权调用者均支持完整 VIN 查询与链接返回
    by_vin_user = nss.query_sent_log(vin=VIN_A, data_dir=settings.nss_data_dir)
    assert by_vin_user["total"] == 1 and by_vin_user["items"][0]["vin"] == VIN_A
    by_vin_full = nss.query_sent_log(vin=VIN_A, full_detail=True, data_dir=settings.nss_data_dir)
    assert by_vin_full["total"] == 1 and by_vin_full["items"][0]["vin"] == VIN_A
    by_store = nss.query_sent_log(store="门店乙", data_dir=settings.nss_data_dir)
    assert by_store["total"] == 1 and by_store["items"][0]["store"] == "门店乙"
    by_date = nss.query_sent_log(date_from="2026-01-01", date_to="2026-01-31",
                                 data_dir=settings.nss_data_dir)
    assert by_date["total"] == 1 and by_date["items"][0]["vin"] == VIN_A
    page = nss.query_sent_log(limit=1, offset=1, data_dir=settings.nss_data_dir)
    assert page["total"] == 2 and len(page["items"]) == 1
    clamped = nss.query_sent_log(limit=999, data_dir=settings.nss_data_dir)
    assert clamped["limit"] == 200

    missing = nss.query_sent_log(data_dir="/nonexistent/nss")
    assert missing["ok"] is False and missing["items"] == [] and missing["total"] == 0


def test_nss_list_weekly_reports_ignores_symlink(settings):
    rows = nss.list_weekly_reports(data_dir=settings.nss_data_dir)
    names = [r["name"] for r in rows]
    assert names == ["2026-01-05_weekly.xlsx", "2025-12-29_weekly.xlsx"]
    first = rows[0]
    assert first["week_start"] == "2026-01-05"
    assert first["size_kb"] == 1.0
    assert "mtime" in first and "mtime_ts" in first
    limited = nss.list_weekly_reports(limit=1, data_dir=settings.nss_data_dir)
    assert len(limited) == 1
    assert nss.list_weekly_reports(data_dir="/nonexistent/nss") == []
    assert nss.list_weekly_reports(data_dir="") == []


def test_vip_get_status(settings):
    status = vip.get_status(data_dir=settings.vip_data_dir)
    assert status["ok"] is True
    assert status["synced_at"] == "2026-01-02 08:00:00"
    assert status["vip_count"] == 2
    assert status["sent_task_count"] == 1
    assert status["last_sent_at"] == "2026-01-02 09:00:00"
    assert status["store_count"] == 2
    assert status["store_region_count"] == 2
    assert status["recipient_count"] == 2
    manifest = status["run_manifest"]
    assert manifest["task_count"] == 10 and manifest["sent"] == 1
    text = json.dumps(status, ensure_ascii=False)
    assert "/secret/path" not in text
    assert "张三" not in text and VIN_A not in text

    missing = vip.get_status(data_dir="/nonexistent/vip")
    assert missing["ok"] is False and missing["vip_count"] == 0
    assert vip.get_status(data_dir="")["ok"] is False


def test_vip_query_customers_filters_and_masking(settings):
    res = vip.query_customers(data_dir=settings.vip_data_dir)
    assert res["ok"] is True and res["total"] == 2
    assert res["items"][0]["vin"] == VIN_A
    assert res["items"][0]["name"] == "张三"
    assert res["items"][0]["phone"] == "000****0001"

    full = vip.query_customers(full_detail=True, data_dir=settings.vip_data_dir)
    assert full["items"][0]["vin"] == VIN_A and full["items"][0]["name"] == "张三"
    assert full["items"][0]["phone"] == "000****0001"

    assert vip.query_customers(vip_level="S级", data_dir=settings.vip_data_dir)["total"] == 1
    assert vip.query_customers(series="YC-X5", data_dir=settings.vip_data_dir)["items"][0]["vin"] == VIN_D
    assert vip.query_customers(customer_category="普通客户", data_dir=settings.vip_data_dir)["total"] == 1
    assert vip.query_customers(q="YC-7", data_dir=settings.vip_data_dir)["total"] == 1
    # 统一脱敏规范：VIN 与客户姓名不做脱敏，所有有权角色均可按 VIN 与姓名查询
    assert vip.query_customers(q=VIN_A, data_dir=settings.vip_data_dir)["total"] == 1
    assert vip.query_customers(q=VIN_A, full_detail=True, data_dir=settings.vip_data_dir)["total"] == 1
    assert vip.query_customers(q="张三", data_dir=settings.vip_data_dir)["total"] == 1
    assert vip.query_customers(q="张三", full_detail=True, data_dir=settings.vip_data_dir)["total"] == 1
    page = vip.query_customers(limit=1, offset=1, data_dir=settings.vip_data_dir)
    assert vip.query_customers(limit=1, offset=10**30, data_dir=settings.vip_data_dir)["offset"] <= 10000
    assert page["total"] == 2 and len(page["items"]) == 1
    assert vip.query_customers(limit=999, data_dir=settings.vip_data_dir)["limit"] == 200
    assert vip.query_customers(vip_level="不存在", data_dir=settings.vip_data_dir)["items"] == []
    missing = vip.query_customers(data_dir="/nonexistent/vip")
    assert missing["ok"] is False and missing["items"] == []


def test_vip_list_recipients_no_sensitive_fields(settings):
    rows = vip.list_recipients(data_dir=settings.vip_data_dir)
    assert len(rows) == 2
    assert set(rows[0]) == {"id", "name", "regions", "levels", "role", "role_label"}
    text = json.dumps(rows, ensure_ascii=False)
    for forbidden in ("open_id", "secret", "token", "phone", "00000000001"):
        assert forbidden not in text
    assert [r["id"] for r in vip.list_recipients(region="华北", data_dir=settings.vip_data_dir)] == ["R1"]
    assert [r["id"] for r in vip.list_recipients(role="supervisor", data_dir=settings.vip_data_dir)] == ["R2"]
    assert vip.list_recipients(data_dir="/nonexistent/vip") == []
    assert vip.list_recipients(data_dir="") == []


def test_store_datasource_priority_and_fallbacks(settings, tmp_path):
    # 1) reportdb 优先
    primary = stores.query_stores(reportdb_path=settings.reportdb_path,
                                  stores_db_path=settings.stores_db_path,
                                  vip_data_dir=settings.vip_data_dir,
                                  nss_data_dir=settings.nss_data_dir)
    assert primary["source"] == "reportdb"
    assert primary["total"] == 2
    assert primary["stores"] == primary["items"]

    # 2) stores.sqlite3（lanxin-stores 的 store/store_contact 表）
    db_path = tmp_path / "stores.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE store (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
            province TEXT, city TEXT, district TEXT, as_region TEXT, source TEXT
        );
        CREATE TABLE store_contact (
            id INTEGER PRIMARY KEY AUTOINCREMENT, store_code TEXT, role TEXT, name TEXT, phone TEXT
        );
        """
    )
    conn.execute("INSERT INTO store(code,name,status,province,city,district,as_region,source) VALUES "
                 "('S1','备用门店甲','active','湖北省','武汉市','江汉区','华中','feishu')")
    conn.execute("INSERT INTO store(code,name,status,province,city,district,as_region,source) VALUES "
                 "('S2','备用门店乙','retired','湖北省','襄阳市','襄城区','华中','feishu')")
    conn.execute("INSERT INTO store_contact(store_code,role,name,phone) VALUES ('S1','supervisor','王督导','00000000001')")
    conn.commit()
    conn.close()
    secondary = stores.query_stores(reportdb_path="", stores_db_path=str(db_path),
                                    vip_data_dir="", nss_data_dir="")
    assert secondary["source"] == "stores_sqlite"
    assert [r["code"] for r in secondary["items"]] == ["S1"]
    assert secondary["items"][0]["region"] == "华中"
    assert secondary["items"][0]["supervisor"] == "王督导"
    assert secondary["items"][0]["supervisor_phone"] == "000****0001"
    all_secondary = stores.query_stores(reportdb_path="", stores_db_path=str(db_path),
                                        vip_data_dir="", nss_data_dir="", active_only=False)
    assert len(all_secondary["items"]) == 2
    sups = stores.list_supervisors(reportdb_path="", stores_db_path=str(db_path),
                                   vip_data_dir="", nss_data_dir="")
    assert sups[0]["name"] == "王督导" and sups[0]["store_count"] == 1

    # 3) store_directory.json 回退
    directory = stores.query_stores(reportdb_path="", stores_db_path="",
                                    vip_data_dir=settings.vip_data_dir, nss_data_dir="")
    assert directory["source"] == "store_directory"
    assert {r["code"] for r in directory["items"]} == {"DIR1", "DIR2"}
    dir1 = stores.get_store("DIR1", reportdb_path="", stores_db_path="",
                            vip_data_dir=settings.vip_data_dir, nss_data_dir="")
    assert dir1["name"] == "目录门店甲"
    assert dir1["supervisor"] == "张督导"
    assert dir1["supervisor_phone"] == "000****0001"
    assert stores.query_stores(region="华北", reportdb_path="", stores_db_path="",
                               vip_data_dir=settings.vip_data_dir, nss_data_dir="")["total"] == 1
    assert stores.query_stores(q="乙", reportdb_path="", stores_db_path="",
                               vip_data_dir=settings.vip_data_dir, nss_data_dir="")["total"] == 1

    # 4) 全部缺失 -> 空列表/None，不抛异常
    none = stores.query_stores(reportdb_path="", stores_db_path="", vip_data_dir="", nss_data_dir="")
    assert none == {"ok": True, "items": [], "stores": [], "total": 0, "source": "none"}
    assert stores.get_store("X", reportdb_path="", stores_db_path="", vip_data_dir="", nss_data_dir="") is None
    assert stores.list_supervisors(reportdb_path="", stores_db_path="", vip_data_dir="", nss_data_dir="") == []


def test_stores_sqlite_open_is_readonly(tmp_path, monkeypatch):
    db_path = tmp_path / "stores.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE stores (code TEXT, name TEXT, active INTEGER)")
    conn.execute("INSERT INTO stores VALUES ('A','甲',1)")
    conn.commit()
    conn.close()
    calls = []
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        calls.append((str(database), kwargs))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    rows = stores.query_stores(reportdb_path="", stores_db_path=str(db_path),
                               vip_data_dir="", nss_data_dir="")["items"]
    assert rows and rows[0]["code"] == "A"
    assert calls and all("?mode=ro" in db and kw == {"uri": True} for db, kw in calls)


def test_nss_recipient_and_log_row_whitelist_and_key_masking(tmp_path):
    data_dir = tmp_path / "nss"
    data_dir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"items": [{"vin": VIN_A, "secret": "outside-secret"}]}), encoding="utf-8")
    payload = {
        "updated_at": "2026-01-02T09:00:00+08:00",
        "items": [
            {
                "key": f"{VIN_A.lower()}:2026-01-02", "vin": VIN_A, "due_date": "2026-01-02",
                "sent_at": "2026-01-02T09:00:00+08:00", "store": "门店",
                "open_id": "ou_secret_log", "token": "secret-log-token", "extra": "hidden",
                "recipients": [
                    {"name": "00000000001", "phone": "+86 000-0000-0002",
                     "open_id": "ou_secret_recipient", "nested": {"phone": "00000000003"}},
                    {"name": {"nested": "object"}, "role": "manager"},
                    "00000000004",
                    12345678901,
                    None,
                ],
            },
        ],
    }
    (data_dir / "sent_log.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    res = nss.query_sent_log(data_dir=data_dir)
    assert res["ok"] and res["total"] == 1
    raw = json.dumps(res, ensure_ascii=False)
    for secret in ("open_id", "ou_secret_log", "ou_secret_recipient", "secret-log-token",
                   "hidden", "00000000001", "00000000002", "00000000003", "00000000004",
                   "12345678901"):
        assert secret not in raw, secret
    item = res["items"][0]
    assert item["key"] == f"{VIN_A.lower()}:2026-01-02"
    assert item["vin"] == VIN_A
    assert item["recipients"][0]["name"] == "000****0001"
    assert item["recipients"][0]["phone"] == "000****0002"
    assert "nested" not in item["recipients"][0]
    assert set(item["recipients"][1]) <= {"name", "role"}
    assert "000****0004" in raw
    full = nss.query_sent_log(full_detail=True, data_dir=data_dir)
    assert full["items"][0]["key"] == f"{VIN_A.lower()}:2026-01-02"
    assert full["items"][0]["recipients"][0]["name"] == "000****0001"  # 手机号形式姓名仍脱敏


def test_nss_and_vip_json_symlink_rejected(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({
        "by_vin": {"VINP000000000001": {"vin": "VINP000000000001", "name": "秘密"}},
        "items": [{"vin": VIN_A, "sent_at": "2026-01-02", "recipients": []}],
    }, ensure_ascii=False), encoding="utf-8")
    nss_dir = tmp_path / "nss"
    nss_dir.mkdir()
    (nss_dir / "sent_log.json").symlink_to(outside)
    res = nss.query_sent_log(data_dir=nss_dir)
    assert res["ok"] is False and "outside" not in json.dumps(res, ensure_ascii=False)
    status = nss.get_status(data_dir=nss_dir)
    assert status["ok"] is False
    vip_dir = tmp_path / "vip"
    vip_dir.mkdir()
    (vip_dir / "vip_cache.json").symlink_to(outside)
    vip_res = vip.query_customers(data_dir=vip_dir)
    assert vip_res["ok"] is False and "秘密" not in json.dumps(vip_res, ensure_ascii=False)
    assert vip.get_status(data_dir=vip_dir)["ok"] is False


def test_nss_weekly_reports_rejects_symlink_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "2026-01-05_weekly.xlsx").write_bytes(b"x")
    data_dir = tmp_path / "nss"
    data_dir.mkdir()
    (data_dir / "weekly_reports").symlink_to(real)
    assert nss.list_weekly_reports(data_dir=data_dir) == []


def test_vip_customer_field_whitelist_and_formatted_phone(tmp_path):
    vip_dir = tmp_path / "vip"
    vip_dir.mkdir()
    payload = {
        "synced_at": "2026-01-02 08:00:00",
        "by_vin": {
            VIN_A: {
                "vin": VIN_A, "name": "张三", "phone": "+86 000-0000-0001",
                "customer_category": "战略合作伙伴", "vip_level": "S级", "vip_attrs": "某客户",
                "series": "YC-7", "open_id": "ou_secret", "token": "secret-token",
                "created_by": "00000000001", "secret_field": "hidden",
            },
        },
    }
    (vip_dir / "vip_cache.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    res = vip.query_customers(data_dir=vip_dir)
    raw = json.dumps(res, ensure_ascii=False)
    for secret in ("open_id", "ou_secret", "secret-token", "created_by", "secret_field",
                   "hidden", "00000000001"):
        assert secret not in raw, secret
    assert res["items"][0]["phone"] == "000****0001"
    full = vip.query_customers(full_detail=True, data_dir=vip_dir)
    assert full["items"][0]["vin"] == VIN_A and full["items"][0]["name"] == "张三"
    assert full["items"][0]["phone"] == "000****0001"


def test_stores_no_implicit_reportdb_parent_directory_fallback(tmp_path):
    root = tmp_path / "layout"
    rdb_dir = root / "reportdb"
    rdb_dir.mkdir(parents=True)
    (root / "store_directory.json").write_text(json.dumps({
        "stores": [{"code": "LEAK", "name": "不应读取的门店", "region": "X"}],
    }, ensure_ascii=False), encoding="utf-8")
    res = stores.query_stores(
        reportdb_path=str(rdb_dir / "reportdb.sqlite3"), stores_db_path="",
        vip_data_dir="", nss_data_dir="",
    )
    assert res["source"] == "none" and res["items"] == []


def test_stores_directory_symlink_rejected(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({
        "stores": [{"code": "LEAK", "name": "不应读取", "region": "X"}],
    }, ensure_ascii=False), encoding="utf-8")
    vip_dir = tmp_path / "vip"
    vip_dir.mkdir()
    (vip_dir / "store_directory.json").symlink_to(outside)
    res = stores.query_stores(
        reportdb_path="", stores_db_path="", vip_data_dir=str(vip_dir), nss_data_dir="",
    )
    assert res["source"] == "none" and res["items"] == []


def test_nss_and_vip_offset_clamped(settings):
    assert nss.query_sent_log(offset=10**30, data_dir=settings.nss_data_dir)["offset"] <= 10000
    assert vip.query_customers(offset=10**30, data_dir=settings.vip_data_dir)["offset"] <= 10000


def test_stores_norm_region_maps_huazhong_aliases_and_keeps_others():
    for alias in ("华中1区", "华中2区", "华中一区", "华中二区", "华中1", "华中2", "华中一", "华中二"):
        assert stores.norm_region(alias) == "华中"
    assert stores.norm_region(" 华中 1区 ") == "华中"
    assert stores.norm_region("华中区") == "华中"
    assert stores.norm_region("华中") == "华中"
    assert stores.norm_region("华中战区") == "华中战"
    assert stores.norm_region("华南区") == "华南"


def test_store_filter_huazhong_aliases_hit_merged_store(settings):
    conn = sqlite3.connect(str(settings.reportdb_path))
    conn.execute("UPDATE stores SET region='华中' WHERE code='TST0001'")
    conn.execute("UPDATE stores SET region='华中1区' WHERE code='TST0002'")
    conn.commit()
    conn.close()
    for query in ("华中", "华中区", "华中1区", "华中2", "华中一区"):
        res = stores.query_stores(
            region=query, reportdb_path=settings.reportdb_path, stores_db_path="",
            vip_data_dir="", nss_data_dir="",
        )
        assert res["total"] == 2, query
        assert {item["code"] for item in res["items"]} == {"TST0001", "TST0002"}


def test_vip_nss_directory_region_output_maps_aliases_to_huazhong_district(tmp_path):
    vip_dir = tmp_path / "vip"
    vip_dir.mkdir()
    (vip_dir / "store_directory.json").write_text(json.dumps({
        "synced_at": "2026-12-24 08:30:00",
        "regions": ["华中1区", "华中2", "华中战区", "西北区"],
        "stores": [
            {"code": "H1", "name": "甲", "region": "华中1区", "province": "湖北省"},
            {"code": "H2", "name": "乙", "region": "华中2", "province": "湖北省"},
            {"code": "H3", "name": "丙", "region": "华中战区", "province": "湖北省"},
            {"code": "H4", "name": "丁", "region": "西北区", "province": "陕西省"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    res = stores.query_stores(
        reportdb_path="", stores_db_path="", vip_data_dir=str(vip_dir), nss_data_dir="",
    )
    assert res["source"] == "store_directory"
    by_code = {item["code"]: item for item in res["items"]}
    assert by_code["H1"]["region"] == "华中区"
    assert by_code["H2"]["region"] == "华中区"
    assert by_code["H3"]["region"] == "华中战区"
    assert by_code["H4"]["region"] == "西北区"
    for query in ("华中", "华中区", "华中1区"):
        filtered = stores.query_stores(
            region=query, reportdb_path="", stores_db_path="",
            vip_data_dir=str(vip_dir), nss_data_dir="",
        )
        assert {item["code"] for item in filtered["items"]} == {"H1", "H2"}
    # 只影响输出，不改目录文件
    raw = json.loads((vip_dir / "store_directory.json").read_text(encoding="utf-8"))
    assert raw["stores"][0]["region"] == "华中1区"

    # VIP 状态统计也按合并后的区域去重
    status = vip.get_status(data_dir=vip_dir)
    assert status["store_region_count"] == 3

    nss_dir = tmp_path / "nss"
    nss_dir.mkdir()
    (nss_dir / "stores.json").write_text(json.dumps({"stores": []}, ensure_ascii=False), encoding="utf-8")
    (nss_dir / "supervisors.json").write_text(json.dumps({"supervisors": [
        {"region": "华中1区", "regions": ["华中1区", "华中2区"], "people": []},
        {"region": "西北区", "people": []},
    ]}, ensure_ascii=False), encoding="utf-8")
    nss_status = nss.get_status(data_dir=nss_dir)
    assert nss_status["supervisor_region_count"] == 2
    assert nss_status["region_count"] == 2


def test_contacts_export_path_takes_priority(tmp_path):
    exp = tmp_path / "contacts_store_directory.json"
    exp.write_text(json.dumps({
        "source": "lanxin-contacts",
        "stores": [
            {
                "code": "YC-SH01",
                "name": "武汉光谷用户中心",
                "region": "华中区",
                "province": "湖北省",
                "city": "武汉市",
                "district": "江夏区",
                "status": "active",
                "supervisor": {"name": "许三林", "phone": "10000001111", "open_id": "ou_s1"},
            }
        ],
    }, ensure_ascii=False), encoding="utf-8")
    res = stores.query_stores(
        contacts_export_path=str(exp),
        reportdb_path="",
        stores_db_path="",
        vip_data_dir="",
        nss_data_dir="",
    )
    assert res["source"] == "contacts"
    assert res["total"] == 1
    assert res["items"][0]["code"] == "YC-SH01"
    assert res["items"][0]["region"] == "华中区"


def test_store_groups_real_time_mapping_and_aliases(tmp_path):
    exp = tmp_path / "contacts_store_directory.json"
    exp.write_text(json.dumps({
        "source": "lanxin-contacts",
        "stores": [
            {"code": "YC-SH01", "name": "武汉光谷用户中心", "region": "华中区", "status": "active"},
            {"code": "MSCBJS001", "name": "北京朝阳用户中心", "region": "华北区", "status": "active"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    grp = tmp_path / "store_groups.json"
    grp.write_text(json.dumps({
        "stores": [
            {"code": "YC-SH01", "name": "武汉光谷用户中心", "region": "华中区", "aliases": ["武汉光谷老店"], "segments": ["region-huazhong"]},
            {"code": "MSCBJS001", "name": "北京朝阳用户中心", "region": "华北区", "aliases": [], "segments": ["region-huabei"]},
        ],
        "store_mappings": {
            "武汉江夏旧销售店": {"raw_code": "OLD_WH_99", "target_code": "YC-SH01", "status": "mapped"},
        },
        "segments": [{"slug": "region-huazhong", "name": "华中区", "category": "region", "store_count": 1}],
    }, ensure_ascii=False), encoding="utf-8")

    kw = dict(contacts_export_path=str(exp), groups_export_path=str(grp), reportdb_path="", stores_db_path="", vip_data_dir="", nss_data_dir="")
    hit1 = stores.get_store("武汉江夏旧销售店（T）", **kw)
    assert hit1 is not None and hit1["code"] == "YC-SH01"
    hit_alias = stores.get_store("武汉光谷老店", **kw)
    assert hit_alias is not None and hit_alias["code"] == "YC-SH01"
    found_q = stores.list_stores(q="武汉江夏旧销售店", **kw)
    assert len(found_q) == 1 and found_q[0]["code"] == "YC-SH01"

    # 实时更新 store_groups.json 映射目标至北京店，无需重启即刻生效
    grp.write_text(json.dumps({
        "stores": [
            {"code": "YC-SH01", "name": "武汉光谷用户中心", "region": "华中区", "aliases": [], "segments": ["region-huazhong"]},
            {"code": "MSCBJS001", "name": "北京朝阳用户中心", "region": "华北区", "aliases": [], "segments": ["region-huabei"]},
        ],
        "store_mappings": {
            "武汉江夏旧销售店": {"raw_code": "OLD_WH_99", "target_code": "MSCBJS001", "status": "mapped"},
        },
        "segments": [],
    }, ensure_ascii=False), encoding="utf-8")
    hit2 = stores.get_store("武汉江夏旧销售店", **kw)
    assert hit2 is not None and hit2["code"] == "MSCBJS001"


def test_groups_datasource_vehicle_owner_cohorts_masking_and_readonly(settings, tmp_path, monkeypatch):
    from lanxin_mcp.datasources import groups as groups_ds
    from lanxin_mcp.config import Settings

    seg_base = "https://portal.example.invalid/segments"

    # 1) full_detail=True 完整返回 entity_type、owner_url、vehicle_url 与所属分群，手机号仍脱敏
    v_full = groups_ds.get_vehicle_profile(
        VIN_A, full_detail=True, groups_db_path=settings.groups_db_path, segments_base=seg_base,
    )
    assert v_full["ok"] is True and v_full["found"] is True
    assert v_full["entity_type"] == "vehicle"
    assert v_full["vehicle_url"] == f"{seg_base}/vehicles/{VIN_A}"
    assert v_full["owner_url"] == f"{seg_base}/owners/CUST001"
    assert v_full["vehicle"]["owner_phone"] == "000****0001"
    assert len(v_full["vehicle"]["cohorts"]) == 2

    # 2) full_detail=False 同样返回完整 VIN、姓名、车牌、owner_id 与链接，仅脱敏手机号与 18 位身份证号
    v_user = groups_ds.get_vehicle_profile(
        VIN_A, full_detail=False, groups_db_path=settings.groups_db_path, segments_base=seg_base,
    )
    assert v_user["ok"] is True and v_user["found"] is True
    assert v_user["vin"] == VIN_A
    assert v_user["vehicle_url"] == f"{seg_base}/vehicles/{VIN_A}"
    assert v_user["owner_url"] == f"{seg_base}/owners/CUST001"
    assert v_user["vehicle"]["owner_name"] == "张三"
    assert v_user["vehicle"]["owner_phone"] == "000****0001"
    assert "00000000001" not in json.dumps(v_user, ensure_ascii=False)

    # 3) 未收录 VIN 返回干净壳对象
    v_miss = groups_ds.get_vehicle_profile(
        "LTESTUNKNOWN00099", full_detail=True, groups_db_path=settings.groups_db_path, segments_base=seg_base,
    )
    assert v_miss["ok"] is True and v_miss["found"] is False
    assert v_miss["entity_type"] == "vehicle"
    assert v_miss["vehicle_url"] == f"{seg_base}/vehicles/LTESTUNKNOWN00099"

    # 4) 车主搜索（任意有权角色均可按完整姓名查询并返回完整链接，手机号脱敏）
    o_user = groups_ds.get_owner_profile(q="张三", full_detail=False, groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert o_user["total"] == 1 and o_user["items"][0]["customer_name"] == "张三"
    assert o_user["items"][0]["owner_url"] == f"{seg_base}/owners/CUST001"
    assert o_user["items"][0]["phone"] == "000****0001"
    o_hit = groups_ds.get_owner_profile(q="张三", full_detail=True, groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert o_hit["total"] == 1 and o_hit["items"][0]["entity_type"] == "person"
    assert o_hit["items"][0]["owner_url"] == f"{seg_base}/owners/CUST001"

    # 5) 用户分群过滤（person/vehicle/store）+ 拒绝符号链接数据库
    c_veh = groups_ds.list_user_cohorts(entity_type="vehicle", cohort_id="default-delivery", full_detail=False, groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert c_veh["ok"] is True and c_veh["total"] == 1
    assert c_veh["records"][0]["entity_type"] == "vehicle"
    assert c_veh["records"][0]["vin"] == VIN_A
    assert c_veh["records"][0]["customer_name"] == "张三"
    assert c_veh["records"][0]["vehicle_url"] == f"{seg_base}/vehicles/{VIN_A}"
    assert c_veh["records"][0]["owner_url"] == f"{seg_base}/owners/CUST001"

    c_store = groups_ds.list_user_cohorts(entity_type="store", cohort_id="base-store-directory", full_detail=False, groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert c_store["ok"] is True
    store_cohort_ids = [it["id"] for it in c_store["items"]]
    assert store_cohort_ids == [
        "base-store-directory", "direct-stores", "agency-stores",
        "region-huannan", "func-delivery-service", "custom-key-stores",
    ]
    assert "all-active" not in store_cohort_ids
    assert c_store["items"][0]["entity_type"] == "store"
    assert c_store["items"][0]["entity_label"] == "店"
    assert c_store["items"][0]["cohort_mode"] == "base"
    assert c_store["items"][0]["record_count"] == 2
    assert c_store["items"][0]["store_url"] == f"{seg_base}/stores"
    assert c_store["records_total"] == 2
    assert [r["store_code"] for r in c_store["records"]] == ["TST0001", "TST0002"]
    assert c_store["records"][0]["store_type"] == "直营店"
    assert c_store["records"][0]["store_func"] == "交付+服务"
    assert c_store["records"][0]["store_url"] == f"{seg_base}/stores/TST0001"
    assert c_store["records"][0]["store_urls"]["contacts"] == "https://portal.example.invalid/contacts/stores/TST0001"
    assert c_store["records"][0]["store_urls"]["cleaner"] == "https://portal.example.invalid/timeout/stores/TST0001"

    # 系统门店分群（direct-stores）必须覆盖旧物理影子行，实时返回 segment_stores 明细与 7 系统链接
    c_direct = groups_ds.list_user_cohorts(entity_type="store", cohort_id="direct-stores", groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert c_direct["ok"] is True
    assert c_direct["selected_cohort"]["name"] == "直营店"
    assert c_direct["selected_cohort"]["cohort_mode"] == "builtin"
    assert c_direct["selected_cohort"]["record_count"] == 1
    assert c_direct["records_total"] == 1
    assert c_direct["records"][0]["store_code"] == "TST0001"
    assert set(c_direct["records"][0]["store_urls"]) == {
        "groups", "contacts", "cleaner", "report", "nss", "accident", "vip"
    }

    # 自定义门店分群（custom-key-stores）依然可读
    c_custom = groups_ds.list_user_cohorts(entity_type="store", cohort_id="custom-key-stores", groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert c_custom["ok"] is True and c_custom["records_total"] == 1
    assert c_custom["records"][0]["store_code"] == "TST0002"
    assert c_custom["records"][0]["store_urls"]["vip"] == "https://portal.example.invalid/vip/stores/TST0002"

    # 非法 entity_type 返回 ok=False
    assert groups_ds.list_user_cohorts(entity_type="bogus", groups_db_path=settings.groups_db_path)["ok"] is False

    # 6) get_store_profile：31 字段总档案、legacy_code 反查、关键字检索、7 系统直达链接与回退 store_directory.json
    sp = groups_ds.get_store_profile(store_code="TST0001", groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert sp["ok"] is True and sp["found"] is True
    assert sp["store_code"] == "TST0001"
    assert sp["store_url"] == f"{seg_base}/stores/TST0001"
    assert sp["store_urls"] == {
        "groups": "https://portal.example.invalid/segments/stores/TST0001",
        "contacts": "https://portal.example.invalid/contacts/stores/TST0001",
        "cleaner": "https://portal.example.invalid/timeout/stores/TST0001",
        "report": "https://portal.example.invalid/report/stores/TST0001",
        "nss": "https://portal.example.invalid/nss/stores/TST0001",
        "accident": "https://portal.example.invalid/accident/stores/TST0001",
        "vip": "https://portal.example.invalid/vip/stores/TST0001",
    }
    st = sp["store"]
    assert st["full_name"] == "甲城云驰汽车销售服务有限公司"
    assert st["legacy_code"] == "OLDTST01"
    assert st["store_type"] == "直营店"
    assert st["store_func"] == "交付+服务"
    assert st["joined_at"] == "2024-06-15"
    assert st["supervisor_name"] == "张督导"
    assert st["service_manager_names"] == ["陈经理"]
    assert st["feishu_ready"] is True
    assert st["tech_support"] == "王技师"
    assert st["vehicle_count"] == 1
    assert st["owner_count"] == 1
    assert st["vip_owner_count"] == 1
    assert st["group_count"] == 1
    assert "甲城老别名店" in st["aliases"]
    assert "direct-stores" in st["segments"]
    assert "region-huannan" in st["segments"]
    # legacy_code & raw_code 反查
    assert groups_ds.get_store_profile(store_code="OLDTST01", groups_db_path=settings.groups_db_path, segments_base=seg_base)["store"]["code"] == "TST0001"
    assert groups_ds.get_store_profile(store_code="RAWOLD01", groups_db_path=settings.groups_db_path, segments_base=seg_base)["store"]["code"] == "TST0001"
    # 关键字检索与未命中壳对象
    sp_q = groups_ds.get_store_profile(q="直营店", groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert sp_q["ok"] is True and sp_q["total"] == 1 and sp_q["items"][0]["code"] == "TST0001"
    sp_miss = groups_ds.get_store_profile(store_code="NOPE999", groups_db_path=settings.groups_db_path, segments_base=seg_base)
    assert sp_miss["ok"] is True and sp_miss["found"] is False and sp_miss["store"] is None

    # 仅提供 contacts store_directory.json 时的优雅降级与敏感信息脱敏（无真实手机号字面量）
    dyn_phone = "".join(["138", "0013", "8000"])
    dyn_id = "".join(["420101", "19900101", "1234"])
    contacts_exp = tmp_path / "contacts_dir_v2.json"
    contacts_exp.write_text(json.dumps({
        "stores": [{
            "code": "FALL01",
            "name": "回退测试店",
            "full_name": "回退汽车服务有限公司",
            "store_type": "代理店",
            "store_func": "服务中心",
            "region": "华东区",
            "address": f"测试路1号 联系 {dyn_phone} 证件 {dyn_id}",
            "supervisor": {"name": "李督导", "phone": dyn_phone, "open_id": "ou_fall_1"},
            "service_managers": [{"name": "赵经理", "phone": dyn_phone, "open_id": "ou_fall_2"}],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    sp_fb = groups_ds.get_store_profile(
        store_code="FALL01",
        groups_db_path=tmp_path / "missing.sqlite3",
        contacts_export_path=contacts_exp,
        segments_base=seg_base,
    )
    assert sp_fb["ok"] is True and sp_fb["found"] is True
    raw_fb = json.dumps(sp_fb, ensure_ascii=False)
    assert dyn_phone not in raw_fb
    assert dyn_id not in raw_fb
    assert "138****8000" in sp_fb["store"]["address"]
    assert "420101********1234" in sp_fb["store"]["address"]
    assert sp_fb["store"]["supervisor_name"] == "李督导"
    assert sp_fb["store"]["service_manager_names"] == ["赵经理"]
    assert sp_fb["store"]["feishu_ready"] is True

    sym = tmp_path / "sym_groups.sqlite3"
    sym.symlink_to(settings.groups_db_path)
    assert groups_ds.get_vehicle_profile(VIN_A, full_detail=True, groups_db_path=sym, segments_base=seg_base)["ok"] is False
    assert groups_ds.get_store_profile(store_code="TST0001", groups_db_path=sym, segments_base=seg_base)["ok"] is False

    # 7) LANXIN_PUBLIC_BASE_URL 覆盖 segments_base_url
    cfg_pub = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        "LANXIN_PUBLIC_BASE_URL": "https://portal.example.invalid",
    })
    assert cfg_pub.segments_base_url == "https://portal.example.invalid/segments"
