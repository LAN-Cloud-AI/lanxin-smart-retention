from __future__ import annotations

import json
import sqlite3

from lanxin_mcp.datasources import reportdb, stores as stores_ds
from lanxin_mcp.masking import mask_name, mask_phone, mask_vin
from tests.conftest import VIN_A, VIN_B, VIN_E, VIN_F


def test_sqlite_connection_is_readonly_uri(settings, monkeypatch):
    calls = []
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        calls.append((str(database), kwargs))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    rows = reportdb.list_snapshots(path=settings.reportdb_path)
    assert rows
    assert calls
    for database, kwargs in calls:
        assert database.startswith("file:")
        assert "?mode=ro" in database
        assert kwargs == {"uri": True}


def test_list_snapshots(settings):
    rows = reportdb.list_snapshots(limit=30, path=settings.reportdb_path)
    assert [r["snapshot_date"] for r in rows] == ["2026-01-02", "2026-01-01"]
    first = rows[0]
    assert first["files"] == ["first.xlsx"]
    assert first["row_counts"] == {"first_service": 2}
    assert first["region_mode"] == "store"
    assert len(reportdb.list_snapshots(limit=1, path=settings.reportdb_path)) == 1
    assert reportdb.list_snapshots(path="/nonexistent/reportdb.sqlite3") == []


def test_get_report_summary(settings):
    latest = reportdb.get_report_summary(path=settings.reportdb_path)
    assert latest["ok"] is True
    assert latest["table_key"] == "summary"
    assert latest["date"] == "2026-01-02"
    assert latest["region_mode"] == "store"
    assert latest["computed_at"] == "2026-01-02 08:31:00"
    assert "meta" not in latest["payload"]
    assert "source" not in json.dumps(latest["payload"], ensure_ascii=False)
    old = reportdb.get_report_summary(date="2026-01-01", path=settings.reportdb_path)
    assert old["ok"] is True
    assert "meta" not in old["payload"]
    direct = reportdb.get_report_summary(table_key="direct-stores", path=settings.reportdb_path)
    assert direct["ok"] is True
    assert direct["payload"]["blocks"][0]["rows"][0][0] == "样例甲城服务中心"
    underscore = reportdb.get_report_summary(table_key="direct_stores", path=settings.reportdb_path)
    assert underscore["table_key"] == "direct-stores"
    bad = reportdb.get_report_summary(table_key="not-a-table", path=settings.reportdb_path)
    assert bad["ok"] is False and "不支持" in bad["error"]
    missing_date = reportdb.get_report_summary(date="2099-01-01", path=settings.reportdb_path)
    assert missing_date["ok"] is False
    missing_db = reportdb.get_report_summary(path="/nonexistent/x.sqlite3")
    assert missing_db["ok"] is False and "不存在" in missing_db["error"]


def test_query_detail_masking_aliases_and_filters(settings):
    for alias in ("first_service", "first-service"):
        res = reportdb.query_detail(alias, path=settings.reportdb_path)
        assert res["ok"] is True
        assert res["dataset"] == "first_service"
        assert res["date"] == "2026-01-02"
        assert res["total"] == 2
        assert len(res["items"]) == 2
        assert res["full_detail"] is False
        assert res["items"][0]["vin"] == VIN_A

    full = reportdb.query_detail("first_service", full_detail=True, path=settings.reportdb_path)
    assert full["items"][0]["vin"] == VIN_A
    assert full["items"][0]["store_name"] == "样例甲城服务中心"

    task = reportdb.query_detail("task_items", path=settings.reportdb_path)
    row = task["items"][0]
    assert row["vin"] == VIN_A
    assert row["user_name"] == "张三"
    assert row["owner_name"] == "李四"
    assert row["user_phone"] == "000****0001"
    assert row["owner_phone"] == "000****0002"

    task_full = reportdb.query_detail("task_items", full_detail=True, path=settings.reportdb_path)
    row_full = task_full["items"][0]
    assert row_full["vin"] == VIN_A
    assert row_full["user_name"] == "张三"
    # 手机号无论 full_detail 与否一律脱敏
    assert row_full["user_phone"] == "000****0001"
    assert row_full["owner_phone"] == "000****0002"

    stock = reportdb.query_detail("stock_items", path=settings.reportdb_path)
    assert stock["ok"] is True and stock["total"] == 2
    assert stock["items"][0]["part_no"] == "PART-1"
    filtered = reportdb.query_detail("stock_items", q="PART-2", path=settings.reportdb_path)
    assert filtered["total"] == 1 and filtered["items"][0]["part_no"] == "PART-2"
    region_stock = reportdb.query_detail("stock_items", region="华北", path=settings.reportdb_path)
    assert region_stock["total"] == 1
    assert region_stock["items"][0]["store_code"] == "TST0002"

    # 区域归一：华南 与 华南区 均可匹配
    r1 = reportdb.query_detail("first_service", region="华南", path=settings.reportdb_path)
    r2 = reportdb.query_detail("first_service", region="华南区", path=settings.reportdb_path)
    assert r1["total"] == r2["total"] == 1
    assert r1["items"][0]["vin"] == VIN_A
    by_store = reportdb.query_detail("first_service", store="TST0002", path=settings.reportdb_path)
    assert by_store["total"] == 1 and by_store["items"][0]["store_name"] == "样例乙城服务中心"
    by_q = reportdb.query_detail("renewal", q="000004", path=settings.reportdb_path)
    assert by_q["total"] == 1 and by_q["items"][0]["vin"] == "LTESTVIN000000004"

    page = reportdb.query_detail("first_service", limit=1, offset=1, path=settings.reportdb_path)
    assert page["total"] == 2 and len(page["items"]) == 1 and page["offset"] == 1
    clamped = reportdb.query_detail("first_service", limit=9999, path=settings.reportdb_path)
    assert clamped["limit"] == 200
    bad = reportdb.query_detail("bogus", path=settings.reportdb_path)
    assert bad["ok"] is False and bad["items"] == [] and bad["total"] == 0
    missing = reportdb.query_detail("first_service", path="/nonexistent/db.sqlite3")
    assert missing["ok"] is False and missing["items"] == []


def test_list_exemptions_filters_and_masking(settings):
    res = reportdb.list_exemptions(path=settings.reportdb_path)
    assert res["ok"] is True and res["total"] == 2
    assert res["items"][0]["status"] == "pending"  # pending 优先
    assert res["items"][0]["vin"] == VIN_F
    assert res["items"][0]["vin_key"] == VIN_F

    full = reportdb.list_exemptions(full_detail=True, path=settings.reportdb_path)
    assert full["items"][0]["vin"] == VIN_F

    approved = reportdb.list_exemptions(status="approved", path=settings.reportdb_path)
    assert approved["total"] == 1 and approved["items"][0]["vin"] == VIN_B
    by_indicator = reportdb.list_exemptions(indicator="first-service", path=settings.reportdb_path)
    assert by_indicator["total"] == 1 and by_indicator["items"][0]["status"] == "pending"
    by_region = reportdb.list_exemptions(region="华北", path=settings.reportdb_path)
    assert by_region["total"] == 1 and by_region["items"][0]["status"] == "approved"
    by_store = reportdb.list_exemptions(store="样例甲城服务中心", path=settings.reportdb_path)
    assert by_store["total"] == 1
    page = reportdb.list_exemptions(limit=1, offset=1, path=settings.reportdb_path)
    assert page["total"] == 2 and len(page["items"]) == 1
    clamped = reportdb.list_exemptions(limit=1000, path=settings.reportdb_path)
    assert clamped["limit"] == 200
    missing = reportdb.list_exemptions(path="/nonexistent/db.sqlite3")
    assert missing["ok"] is False and missing["items"] == []


def test_reportdb_stores_queries(settings):
    rows = reportdb.list_stores(path=settings.reportdb_path)
    assert [r["code"] for r in rows] == ["TST0002", "TST0001"]
    assert all(r["active"] for r in rows)
    zhang_row = next(r for r in rows if r["code"] == "TST0001")
    assert zhang_row["supervisor"] == "张督导"
    assert zhang_row["supervisor_phone"] == "000****0001"
    all_rows = reportdb.list_stores(active_only=False, path=settings.reportdb_path)
    assert len(all_rows) == 3
    cs = reportdb.list_stores(region="华南", path=settings.reportdb_path)
    assert [r["code"] for r in cs] == ["TST0001"]
    by_prov = reportdb.list_stores(province="北京市", path=settings.reportdb_path)
    assert [r["code"] for r in by_prov] == ["TST0002"]
    by_sup = reportdb.list_stores(supervisor="张督导", path=settings.reportdb_path)
    assert [r["code"] for r in by_sup] == ["TST0001"]
    by_q = reportdb.list_stores(q="乙城", path=settings.reportdb_path)
    assert [r["code"] for r in by_q] == ["TST0002"]

    assert reportdb.get_store("TST0001", path=settings.reportdb_path)["name"] == "样例甲城服务中心"
    assert reportdb.get_store("样例乙城服务中心", path=settings.reportdb_path)["code"] == "TST0002"
    assert reportdb.get_store("TST0003", path=settings.reportdb_path)["active"] is False
    assert reportdb.get_store("不存在", path=settings.reportdb_path) is None
    sups = reportdb.list_supervisors(path=settings.reportdb_path)
    assert {s["name"] for s in sups} == {"张督导", "李督导"}
    zhang = next(s for s in sups if s["name"] == "张督导")
    assert zhang["store_count"] == 1 and zhang["phone"] == "000****0001"


def test_empty_and_missing_database_are_graceful(tmp_path):
    empty = tmp_path / "empty.sqlite3"
    sqlite3.connect(str(empty)).close()
    assert reportdb.list_snapshots(path=empty) == []
    summary = reportdb.get_report_summary(path=empty)
    assert summary["ok"] is False
    detail = reportdb.query_detail("first_service", path=empty)
    assert detail["ok"] is False and detail["items"] == []
    exemptions = reportdb.list_exemptions(path=empty)
    assert exemptions["ok"] is False and exemptions["items"] == []
    assert reportdb.list_stores(path=empty) == []
    assert reportdb.get_store("TST0001", path=empty) is None
    assert reportdb.list_supervisors(path=empty) == []


def test_report_summary_spare_parts_payload_whitelist(settings):
    conn = sqlite3.connect(str(settings.reportdb_path))
    payload = {
        "slug": "spare-parts",
        "name": "常备件备库率",
        "created_by": "00000000001",
        "note": "内部备注",
        "source": "内部来源",
        "operator": "internal-op",
        "matrix": {
            "headers": ["序号", "名称"],
            "rows": [{"seq": 1, "code": "TST0001", "name": "门店", "region": "华南",
                      "rate": 0.5, "vals": [1, 2], "created_by": "00000000001",
                      "note": "row-note", "source": "row-source", "secret": "x"}],
            "list": {
                "id": 7, "effective_from": "2026-01-01", "created_at": "2026-01-01 00:00:00",
                "created_by": "00000000001", "note": "名单备注", "source": "名单来源",
                "extra": "hidden",
            },
            "threshold": 0.8,
            "unexpected": "drop-me",
        },
        "cells": [[1, 1, "联系 +86 000-0000-0001", None]],
        "blocks": [{"title": "块", "headers": ["a"], "rows": [["x"]], "source": "drop"}],
    }
    conn.execute(
        "INSERT OR REPLACE INTO report_results(snapshot_date,table_key,region_mode,computed_at,payload) "
        "VALUES (?,?,?,?,?)",
        ("2026-01-03", "spare-parts", "store", "2026-01-03 09:00:00",
         json.dumps(payload, ensure_ascii=False)),
    )
    conn.commit()
    conn.close()
    res = reportdb.get_report_summary(table_key="spare-parts", date="2026-01-03", path=settings.reportdb_path)
    assert res["ok"] is True
    raw = json.dumps(res["payload"], ensure_ascii=False)
    for forbidden in ("created_by", "note", "source", "operator", "secret", "drop-me", "hidden",
                      "内部备注", "内部来源", "00000000001", "名单备注", "名单来源"):
        assert forbidden not in raw, forbidden
    assert res["payload"]["matrix"]["list"] == {
        "id": 7, "effective_from": "2026-01-01", "created_at": "2026-01-01 00:00:00",
    }
    assert res["payload"]["matrix"]["rows"][0] == {
        "seq": 1, "code": "TST0001", "name": "门店", "region": "华南",
        "rate": 0.5, "vals": [1, 2],
    }
    assert "000****0001" in raw
    assert "block" not in raw or "drop" not in raw


def test_sqlite_uri_encodes_special_characters(tmp_path, monkeypatch):
    db_path = tmp_path / "a#b?c%d.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE snapshots (snapshot_date TEXT, ingested_at TEXT, source TEXT, files TEXT, row_counts TEXT, region_mode TEXT, calc_ms INTEGER)")
    conn.execute("INSERT INTO snapshots VALUES ('2026-01-02','2026-01-02 00:00:00','t','[]','{}','store',1)")
    conn.commit()
    conn.close()
    calls = []
    real_connect = sqlite3.connect

    def spy(database, *args, **kwargs):
        calls.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    rows = reportdb.list_snapshots(path=db_path)
    assert rows and rows[0]["snapshot_date"] == "2026-01-02"
    assert calls and any("%23" in c and "%3F" in c and "%25" in c and c.endswith("?mode=ro") for c in calls)


def test_query_detail_escapes_like_wildcards_and_clamps_offset(settings):
    conn = sqlite3.connect(str(settings.reportdb_path))
    rows = [
        ("2026-01-02", 9001, "VINP000000000001", "华南区", "TST0001", "100%店", "2025-12-01", "2026-01-01", "2026-01", "否", "华南区", 1),
        ("2026-01-02", 9002, "VINP000000000002", "华南区", "TST0001", "1000X店", "2025-12-01", "2026-01-01", "2026-01", "否", "华南区", 1),
        ("2026-01-02", 9003, "VINP000000000003", "华南区", "TST0001", "A_B店", "2025-12-01", "2026-01-01", "2026-01", "否", "华南区", 1),
        ("2026-01-02", 9004, "VINP000000000004", "华南区", "TST0001", "AXB店", "2025-12-01", "2026-01-01", "2026-01", "否", "华南区", 1),
    ]
    conn.executemany(
        "INSERT INTO first_service(snapshot_date,row_no,vin,src_region,store_code,store_name,deliver_date,"
        "due_date,assess_month,done,region,in_scope) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows,
    )
    conn.commit()
    conn.close()
    pct = reportdb.query_detail("first_service", store="100%", path=settings.reportdb_path)
    assert pct["total"] == 1 and pct["items"][0]["store_name"] == "100%店"
    underscore = reportdb.query_detail("first_service", store="A_B", path=settings.reportdb_path)
    assert underscore["total"] == 1 and underscore["items"][0]["store_name"] == "A_B店"
    clamped = reportdb.query_detail("first_service", offset=10**30, path=settings.reportdb_path)
    assert clamped["offset"] <= 10000
    assert "filters" in clamped and all(isinstance(v, bool) for v in clamped["filters"].values())


def test_query_detail_free_text_and_phone_format_masking_and_projection(tmp_path):
    db_path = tmp_path / "custom.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE task_items (snapshot_date TEXT, row_no INTEGER, vin TEXT, store_name TEXT, "
        "user_name TEXT, user_phone TEXT, owner_name TEXT, owner_phone TEXT, extra_phone TEXT)"
    )
    conn.execute(
        "INSERT INTO task_items VALUES ('2026-01-02',1,'LTESTVINXYZ123456','门店','李四',"
        "'+86 000-0000-0001','张三','+86 000-0000-0002','00000000003')"
    )
    conn.execute(
        "CREATE TABLE new_policy (snapshot_date TEXT, row_no INTEGER, vin TEXT, remark TEXT)"
    )
    conn.execute(
        "INSERT INTO new_policy VALUES ('2026-01-02',1,'LTESTVINXYZ123456','联系 +86 000-0000-0001 证件42010119900101123X 处理')"
    )
    conn.commit()
    conn.close()
    full = reportdb.query_detail("task_items", full_detail=True, path=db_path)
    assert full["ok"] and full["items"]
    row = full["items"][0]
    assert row["user_name"] == "李四"
    assert row["user_phone"] == "000****0001"
    assert row["owner_phone"] == "000****0002"
    assert "extra_phone" not in row
    assert "00000000003" not in json.dumps(full, ensure_ascii=False)
    free = reportdb.query_detail("new_policy", full_detail=True, path=db_path)
    assert "000****0001" in free["items"][0]["remark"]
    assert "420101********123X" in free["items"][0]["remark"]
    assert "00000000001" not in json.dumps(free, ensure_ascii=False)
    assert "42010119900101123X" not in json.dumps(free, ensure_ascii=False)


def test_list_exemptions_user_scope_and_account_masking(settings):
    conn = sqlite3.connect(str(settings.reportdb_path))
    conn.executemany(
        "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,evidence,"
        "requested_by,requested_at,request_snapshot,status,reviewed_by,reviewed_at,review_comment,effective_from,kind) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (VIN_A, VIN_A, "first_service", "TST0001", "门店甲", "华南区", "其他",
             "本人原因", "本人证据", "00000000001", "2026-01-02 10:00:00", "2026-01-02",
             "pending", "00000000002", "2026-01-03 10:00:00", "审批意见", None, "exempt"),
            (VIN_B, VIN_B, "first_service", "TST0001", "门店甲", "华南区", "其他",
             "他人原因", "他人证据", "other-user", "2026-01-02 10:00:00", "2026-01-02",
             "approved", "00000000002", "2026-01-03 10:00:00", "他人意见", "2026-01-03", "exempt"),
        ],
    )
    conn.commit()
    conn.close()
    own = reportdb.list_exemptions(
        requested_by="00000000001", redact_for_user=True, path=settings.reportdb_path,
    )
    assert own["ok"] is True and own["total"] == 1 and own["scope"] == "own"
    assert own["summary"]["total"] == 1 and own["summary"]["by_status"] == {"pending": 1}
    row = own["items"][0]
    for field in ("evidence", "reason", "review_comment"):
        assert field not in row
    assert row["requested_by"] == "000****0001"
    assert row["reviewed_by"] == "000****0002"
    raw = json.dumps(own, ensure_ascii=False)
    assert "本人证据" not in raw and "他人证据" not in raw and "00000000001" not in raw
    full = reportdb.list_exemptions(full_detail=True, path=settings.reportdb_path)
    full_raw = json.dumps(full, ensure_ascii=False)
    assert "00000000001" not in full_raw and "00000000002" not in full_raw
    assert any(item.get("requested_by") == "000****0001" for item in full["items"])
    assert any(item.get("reviewed_by") == "000****0002" for item in full["items"])
    page = reportdb.list_exemptions(limit=1, offset=10**30, path=settings.reportdb_path)
    assert page["offset"] <= 10000
