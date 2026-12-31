"""lanxin-groups 核心引擎、车主 ID 清洗关联、门店分群与 Web/API 测试。"""

from __future__ import annotations

import csv
import io
import json
import os
import re as _re
import sqlite3
from pathlib import Path

import pytest

from lanxin_groups import client, db, engine, export, ops, owners, web


@pytest.fixture(autouse=True)
def _isolate_prod_paths(tmp_path: Path, monkeypatch):
    """确保测试在生产主机上运行时绝不读取真实 /var/lib/lanxin-retention/data/* 路径。"""
    empty_dir = tmp_path / "_isolated_empty"
    monkeypatch.setenv("GROUPS_IMPORTS_DIR", str(empty_dir))
    for env_key in (
        "LANXIN_VEHICLE_FILES_XLSX",
        "LANXIN_CUSTOMER_INFO_XLSX",
        "LANXIN_CUSTOMER_VEHICLE_XLSX",
        "LANXIN_OWNER_VEHICLES_CSV",
        "LANXIN_OWNER_USERS_CSV",
        "LANXIN_CONTACTS_EXPORT_PATH",
        "LANXIN_CONTACTS_DB_PATH",
        "LANXIN_CONTACTS_URL",
        "LANXIN_TIMEOUT_DB_PATH",
        "LANXIN_STORES_DB_PATH",
        "LANXIN_YKYD_DB_PATH",
        "LANXIN_REPORTDB_PATH",
        "LANXIN_SCRM_CACHE_DB_PATH",
        "LANXIN_DMS_DATA_DIR",
        "LANXIN_NSS_DATA_DIR",
        "LANXIN_CASDOOR_DB_PATH",
    ):
        monkeypatch.setenv(env_key, str(empty_dir / env_key))
    monkeypatch.setenv("LANXIN_DMS_URL", "")
    monkeypatch.delenv("LANXIN_GROUPS_TOKEN", raising=False)


def _seed_sample_sources(tmp_path: Path) -> dict[str, Path]:
    # 1) contacts.sqlite3 (4 active stores across 3 regions + 1 retired)
    cdb_path = tmp_path / "contacts.sqlite3"
    c = sqlite3.connect(str(cdb_path))
    c.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE stores (
            code TEXT PRIMARY KEY, name TEXT, region TEXT, province TEXT,
            city TEXT, district TEXT, status TEXT, seq INTEGER
        );
        INSERT INTO meta VALUES ('export_version', '42');
        INSERT INTO stores VALUES
            ('YC-SH01', '云驰汽车武汉光谷服务中心', '华中区', '湖北省', '武汉市', '洪山区', 'active', 1),
            ('MSCHUB009', '云驰汽车武汉龙阳用户中心', '华中区', '湖北省', '武汉市', '汉阳区', 'active', 2),
            ('MSCSCS010', '云驰汽车成都机场路用户中心', '西南区', '四川省', '成都市', '武侯区', 'active', 3),
            ('MSCZJS005', '云驰汽车宁波海曙用户中心', '华东区', '浙江省', '宁波市', '海曙区', 'active', 4),
            ('MSCHUB099', '云驰汽车武汉旧退网店', '华中区', '湖北省', '武汉市', '江岸区', 'retired', 99);
        """
    )
    c.commit()
    c.close()

    # 2) reportdb.sqlite3 (snapshot + direct_order)
    rdb_path = tmp_path / "reportdb.sqlite3"
    r = sqlite3.connect(str(rdb_path))
    r.executescript(
        """
        CREATE TABLE snapshots (snapshot_date TEXT PRIMARY KEY);
        CREATE TABLE stores (code TEXT PRIMARY KEY, direct_order INTEGER);
        CREATE TABLE task_items (snapshot_date TEXT, vin TEXT, store_code TEXT);
        CREATE TABLE first_service (snapshot_date TEXT, vin TEXT, store_code TEXT);
        CREATE TABLE second_service (snapshot_date TEXT, vin TEXT, store_code TEXT);
        CREATE TABLE new_policy (snapshot_date TEXT, vin TEXT, store_code TEXT);
        CREATE TABLE renewal (snapshot_date TEXT, vin TEXT, store_code TEXT);
        INSERT INTO snapshots VALUES ('2026-12-28');
        INSERT INTO stores VALUES ('YC-SH01', 1), ('MSCSCS010', NULL);
        INSERT INTO task_items VALUES ('2026-12-28', 'LDP29H00000000001', 'YC-SH01');
        INSERT INTO first_service VALUES ('2026-12-28', 'LDP29H00000000002', 'MSCSCS010');
        """
    )
    r.commit()
    r.close()

    # 3) scrm_cache.sqlite3 (group members + follow remark phones)
    scdb_path = tmp_path / "scrm_cache.sqlite3"
    s = sqlite3.connect(str(scdb_path))
    s.executescript(
        """
        CREATE TABLE scrm_follow (external_userid TEXT, remark_mobiles TEXT, remark TEXT, is_del INTEGER);
        CREATE TABLE scrm_group_member (chat_id TEXT, userid TEXT, type INTEGER);
        INSERT INTO scrm_follow VALUES
            ('wm_owner_by_phone', '13800138002', '', 0),
            ('wm_fleet_mgr', '13900139999', '', 0);
        INSERT INTO scrm_group_member VALUES
            ('wr_ewid_match', 'wm_direct_csv', 2),
            ('wr_phone_match', 'wm_owner_by_phone', 2),
            ('wr_fleet_chat', 'wm_fleet_mgr', 2);
        """
    )
    s.commit()
    s.close()

    # 4) timeout.db (customer groups with various raw stores)
    tdb_path = tmp_path / "timeout.db"
    t = sqlite3.connect(str(tdb_path))
    t.executescript(
        """
        CREATE TABLE chat_store (
            room_id TEXT PRIMARY KEY, store TEXT, theater TEXT, group_name TEXT,
            in_robot INTEGER, create_time TEXT, owner_id TEXT, owner_name TEXT,
            owner_dept TEXT, member_count INTEGER
        );
        CREATE TABLE timeout_event (id INTEGER PRIMARY KEY, store TEXT);
        INSERT INTO chat_store VALUES
            ('wr_ewid_match', '云驰汽车南京体验中心', '华东战区', 'YC-7尊享服务群', 1, '2026-12-01', 'u1', '张三', '南京店', 6),
            ('wr_phone_match', '', '', '成都服务群', 1, '2026-12-02', 'u2', '李四', '销售部', 5),
            ('wr_plate_match', '云驰汽车南京体验中心', '华东战区', '鄂AFZ7925 车主群', 1, '2026-12-03', 'u3', '王五', '南京店', 4),
            ('wr_single_city', '云驰宁波慈溪展厅', '华东战区', '慈溪交车群', 1, '2026-12-04', 'u4', '赵六', '慈溪店', 4),
            ('wr_district', '云驰武汉光谷体验中心（T）', '华中战区', '光谷服务群', 0, '2026-12-05', 'u5', '钱七', '光谷店', 4),
            ('wr_pending_city', '云驰汽车拉萨体验中心', '西南战区', '拉萨客户群', 1, '2026-12-06', 'u6', '孙八', '拉萨店', 5),
            ('wr_non_store', '', '', '懂车帝智能DCC对接群', 0, '2026-12-07', 'u7', '运营', '卓联信息科技', 10),
            ('wr_fleet_chat', '云驰汽车拉萨体验中心', '西南战区', '大客户对接群', 1, '2026-12-08', 'u8', '周九', '拉萨店', 5);
        """
    )
    t.commit()
    t.close()

    # 5) Two Owner CSVs (including 8-char NEV plate, \N null, and a 6-car fleet owner)
    veh_csv = tmp_path / "全量车主群体-已交车_test.csv"
    with open(veh_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["车架号(未加密)", "车系", "车型", "车主ID", "销售渠道", "门店编码", "车牌号"])
        # Owner 1 (personal, has CSV ewid wm_direct_csv, VIN in reportdb -> YC-SH01)
        w.writerow(["LDP29H00000000001", "YC-7", "Max+", "14411500000001", "直营", "YC-SH01", "\\N"])
        # Owner 2 (personal, no CSV ewid -> enriched via phone 13800138002 -> MSCSCS010)
        w.writerow(["LDP29H00000000002", "全新YC-7", "Pro", "14411500000002", "4S", "MSCSCS010", "川AD12345"])
        # Owner 3 (personal, 8-char NEV plate 鄂AFZ7925 -> MSCHUB009)
        w.writerow(["LDP29H00000000003", "YC-9", "增程版", "14411500000003", "4S", "MSCHUB009", "鄂AFZ7925"])
        # Export / no owner_id
        w.writerow(["LDP29H00000000004", "YC-7", "GCC", "\\N", "4S", "MSXN002", "\\N"])
        # Fleet owner (6 vehicles >= threshold 5 -> must NOT pollute wr_fleet_chat)
        for i in range(6):
            w.writerow([f"LDP29H0000000010{i}", "YC-7", "标准版", "14411599999999", "4S", "YC-SH01", "\\N"])

    usr_csv = tmp_path / "云驰全量车主-用户群体_test.csv"
    with open(usr_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["企微客户ID(未加密)", "手机号码(未加密)", "QT_USERID(未加密)", "姓名"])
        w.writerow(["wm_direct_csv", "13800138001", "14411500000001", "张明远"])
        w.writerow(["\\N", "13800138002", "14411500000002", "李晓华"])
        w.writerow(["\\N", "13800138003", "14411500000003", "王涛"])
        w.writerow(["\\N", "13900139999", "14411599999999", "某集团车队"])

    return {
        "contacts": cdb_path,
        "reportdb": rdb_path,
        "scrm_cache": scdb_path,
        "timeout": tdb_path,
        "vehicles_csv": veh_csv,
        "users_csv": usr_csv,
    }


def test_full_sync_owner_linkage_and_rules(tmp_path: Path):
    src = _seed_sample_sources(tmp_path)
    conn = db.connect(tmp_path / "groups.sqlite3")
    try:
        res = engine.full_sync(
            conn,
            contacts_db=src["contacts"],
            reportdb_path=src["reportdb"],
            scrm_cache_path=src["scrm_cache"],
            timeout_db_path=src["timeout"],
            vehicles_csv_path=src["vehicles_csv"],
            users_csv_path=src["users_csv"],
        )
        s = res["summary"]
        assert s["stores_active"] == 4
        assert s["stores_retired"] == 1
        assert s["owners_total"] == 4
        assert s["owners_fleet"] == 1
        # CSV原生(1) + 手机反查补齐(1: owner2) + 手机反查补齐(1: fleet) = 3
        assert s["owners_ewid_linked"] == 3

        # 验证 SQLite 中绝无明文手机号
        raw_phones = [
            r["phone_masked"]
            for r in conn.execute("SELECT phone_masked FROM owner_profiles")
        ]
        assert all("****" in p for p in raw_phones if p)
        assert "13800138001" not in json.dumps(raw_phones)

        # 验证客户群归属（车辆归属优先）
        gmap = {
            r["room_id"]: dict(r)
            for r in conn.execute("SELECT * FROM group_assignments")
        }
        # 1) 虽原始店为南京，但 CSV 企微客户ID 命中车主1的武汉光谷车辆 -> 车辆归属优先！
        assert gmap["wr_ewid_match"]["target_code"] == "YC-SH01"
        assert gmap["wr_ewid_match"]["method"] == "vehicle_attr"
        assert json.loads(gmap["wr_ewid_match"]["series_json"]) == ["YC-7"]

        # 2) 原始店为空，但手机号反查命中车主2成都车辆 -> 自动归属成都！
        assert gmap["wr_phone_match"]["target_code"] == "MSCSCS010"
        assert gmap["wr_phone_match"]["method"] == "vehicle_attr"

        # 3) 8 位新能源绿牌 鄂AFZ7925 命中车主3武汉龙阳车辆！
        assert gmap["wr_plate_match"]["target_code"] == "MSCHUB009"
        assert gmap["wr_plate_match"]["method"] == "vehicle_attr"

        # 4) 慈溪 -> 宁波同城唯一售后店
        assert gmap["wr_single_city"]["target_code"] == "MSCZJS005"
        assert gmap["wr_single_city"]["method"] == "store_mapping"

        # 5) 武汉光谷体验中心（T） -> 多店城市地标匹配光谷
        assert gmap["wr_district"]["target_code"] == "YC-SH01"

        # 6) 拉萨无在网售后店且无个人车辆 -> 进入待人工分配池
        assert gmap["wr_pending_city"]["status"] == "pending"
        assert gmap["wr_pending_city"]["target_code"] is None

        # 7) 懂车帝内部对接群 -> non_store
        assert gmap["wr_non_store"]["status"] == "non_store"

        # 8) 6 台车集团大客户在拉萨群中，被隔离不盲目把拉萨群误投给武汉！
        assert gmap["wr_fleet_chat"]["status"] == "pending"

        # 验证直营门店分群已自动播种
        segs = {seg["slug"]: seg for seg in ops.list_segments(conn)}
        assert "all-active" in segs and segs["all-active"]["store_count"] == 4
        assert "direct-stores" in segs and segs["direct-stores"]["store_codes"] == ["YC-SH01"]
        assert "region-huazhong" in segs and set(segs["region-huazhong"]["store_codes"]) == {"YC-SH01", "MSCHUB009"}
    finally:
        conn.close()


def test_manual_override_persists_and_retired_demotes(tmp_path: Path):
    src = _seed_sample_sources(tmp_path)
    conn = db.connect(tmp_path / "groups.sqlite3")
    try:
        engine.full_sync(
            conn,
            contacts_db=src["contacts"],
            reportdb_path=src["reportdb"],
            scrm_cache_path=src["scrm_cache"],
            timeout_db_path=src["timeout"],
            vehicles_csv_path=src["vehicles_csv"],
            users_csv_path=src["users_csv"],
        )
        # 人工指派拉萨群到成都
        ops.assign_group(conn, room_id="wr_pending_city", target_code="MSCSCS010", actor="alice")
        # 再次全量同步，人工指派必须保留！
        engine.full_sync(
            conn,
            contacts_db=src["contacts"],
            reportdb_path=src["reportdb"],
            scrm_cache_path=src["scrm_cache"],
            timeout_db_path=src["timeout"],
            vehicles_csv_path=src["vehicles_csv"],
            users_csv_path=src["users_csv"],
        )
        row = conn.execute("SELECT target_code, method, status FROM group_assignments WHERE room_id='wr_pending_city'").fetchone()
        assert row["target_code"] == "MSCSCS010" and row["method"] == "manual" and row["status"] == "assigned"

        # 模拟成都店退网 -> 自动降级为 pending 提醒重分配
        c = sqlite3.connect(str(src["contacts"]))
        c.execute("UPDATE stores SET status='retired' WHERE code='MSCSCS010'")
        c.commit()
        c.close()
        engine.sync_contacts(conn, contacts_db=src["contacts"])
        row2 = conn.execute("SELECT target_code, status FROM group_assignments WHERE room_id='wr_pending_city'").fetchone()
        assert row2["target_code"] is None and row2["status"] == "pending"
    finally:
        conn.close()


def test_export_client_and_segments_crud(tmp_path: Path):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups.sqlite3"
    exp_file = tmp_path / "store_groups.json"
    conn = db.connect(db_file)
    try:
        engine.full_sync(
            conn,
            contacts_db=src["contacts"],
            reportdb_path=src["reportdb"],
            scrm_cache_path=src["scrm_cache"],
            timeout_db_path=src["timeout"],
            vehicles_csv_path=src["vehicles_csv"],
            users_csv_path=src["users_csv"],
        )
        ops.create_segment(
            conn,
            slug="pilot-stores",
            name="重点试点店",
            description="华中与西南试点门店",
            color="orange",
            store_codes=["YC-SH01", "MSCSCS010"],
            actor="alice",
        )
        with pytest.raises(ops.ValidationError):
            ops.delete_segment(conn, slug="all-active", actor="alice")

        payload = export.export_payload(conn, exp_file)
        assert exp_file.is_file()
        assert (os.stat(exp_file).st_mode & 0o777) == 0o600
        assert payload["store_count"] == 4
        # 导出 JSON 绝不含明文手机号
        raw_txt = exp_file.read_text(encoding="utf-8")
        assert "13800138001" not in raw_txt and "13800138002" not in raw_txt

        cli = client.StoreGroupsClient(export_path=exp_file)
        assert cli.available() is True
        assert cli.segment_store_codes("pilot-stores") == ["YC-SH01", "MSCSCS010"]
        res_store = cli.resolve_store("云驰宁波慈溪展厅")
        assert res_store and res_store["code"] == "MSCZJS005" and res_store["region"] == "华东区"
        res_grp = cli.resolve_group("wr_ewid_match", raw_store="云驰汽车南京体验中心")
        assert res_grp["code"] == "YC-SH01" and res_grp["region"] == "华中区"
    finally:
        conn.close()


def test_web_pages_and_api_rbac(tmp_path: Path, monkeypatch):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups.sqlite3"
    exp_file = tmp_path / "store_groups.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    for route in ("/", "/stores", "/mappings", "/cohorts", "/cohorts?entity_type=store", "/owners", "/vehicles", "/audit", "/healthz", "/api/v1/export", "/api/v1/stores", "/api/v1/groups", "/api/v1/segments", "/api/v1/owners", "/api/v1/user-cohorts"):
        resp = tc.get(route)
        assert resp.status_code == 200, f"GET {route} failed: {resp.status_code}"

    # /segments 老路径 302 安全重定向至 /cohorts?entity_type=store
    r_seg_redir = tc.get("/segments")
    assert r_seg_redir.status_code == 302
    assert r_seg_redir.headers["Location"].endswith("/cohorts?entity_type=store")

    # /groups 老路径 302 跳转至「企业微信管理」客户群归属页
    r_grp_redir = tc.get("/groups?status=pending")
    assert r_grp_redir.status_code == 302
    assert r_grp_redir.headers["Location"] == "http://127.0.0.1:5001/group-assignments?status=pending"

    # 验证 UI 定制字段与零内部规则/溯源文案
    idx_html = tc.get("/").get_data(as_text=True)
    assert "门店关联" in idx_html
    assert "门店清洗" not in idx_html
    assert "客户群归属" not in idx_html
    assert 'href="/groups' not in idx_html
    assert "车辆归属" not in idx_html
    assert "待人工分配" in idx_html
    assert "非门店" in idx_html
    assert ">门店名称<" in idx_html
    assert "店 · 门店实体" in idx_html
    assert "人 · 车主实体" in idx_html
    assert "车 · 车辆实体" in idx_html
    assert "data-ds-primary" in idx_html

    map_html = tc.get("/mappings").get_data(as_text=True)
    assert "<h1>门店关联</h1>" in map_html
    assert "门店关联清单" in map_html
    assert "门店清洗" not in map_html
    assert "门店名称清洗" not in map_html
    assert "门店归并清单" not in map_html
    assert "data-mg-combo" in map_html
    assert 'id="mg-active-stores-json"' in map_html
    assert ">状态<" in map_html
    assert 'id="m-source"' not in map_html
    for forbidden in (
        "依据与候选建议",
        "规则来源",
        "匹配方式",
        "同城唯一店",
        "同城门店",
        "门店迁转",
        "状态 / 方式",
        "人工确认结果优先保留",
        "车辆归属",
        "车 · ",
        '"votes"',
    ):
        assert forbidden not in map_html, f"/mappings leaked forbidden copy: {forbidden}"
    assert 'colspan="5"' in tc.get("/mappings?q=__no_such_store__").get_data(as_text=True)

    seg_html = tc.get("/cohorts?entity_type=store").get_data(as_text=True)
    assert "店 · 门店实体" in seg_html
    assert "手动勾选门店建群" in seg_html
    assert "直营体系在网售后门店" in seg_html
    for forbidden in (
        "slug:",
        "（自定义 · 与大区叠加归属）",
        "（系统自动同步）",
        "同一门店可同时归属多个分群",
        "既属于大区，又属于直营",
        "既属于各自售后大区",
        "各售后大区在网门店",
        "系统自动同步",
        "自动随联系人区域同步",
        "统一引用",
    ):
        assert forbidden not in seg_html, f"/cohorts?entity_type=store leaked forbidden copy: {forbidden}"

    own_html = tc.get("/owners").get_data(as_text=True)
    assert "占比 " in own_html
    assert "分群管理" in own_html
    assert "店 · 门店实体" in own_html
    assert ">车主姓名<" in own_html
    assert ">联系电话 / 地址<" in own_html
    assert "张明远" in own_html
    assert "138****8001" in own_html
    assert "13800138001" not in own_html
    for forbidden in (
        "页面均已脱敏",
        "未脱敏",
        "已脱敏",
        "已授权完整视图",
        "CSV 原生",
        "脱敏哈希",
        "QT_USERID",
        "按交付与售后车辆确定服务归属门店",
        "姓名 / 手机号",
        "无手机号",
    ):
        assert forbidden not in own_html, f"/owners leaked forbidden copy: {forbidden}"

    coh_html = tc.get("/cohorts").get_data(as_text=True)
    assert "分群管理" in coh_html
    assert "基础数据集" in coh_html
    assert "预置分群" in coh_html
    assert "自定义分群" in coh_html
    assert "人 · 车主实体" in coh_html
    assert "车 · 车辆实体" in coh_html
    assert "店 · 门店实体" in coh_html
    assert "所属实体：车主实体" in coh_html
    assert "所属实体：车辆实体" in coh_html
    assert "所属实体：门店实体" in coh_html
    coh_veh_html = tc.get("/cohorts?entity_type=vehicle").get_data(as_text=True)
    assert "已交付车辆明细（默认）" in coh_veh_html
    assert "实体交叉分析" in coh_veh_html
    nav_block = _re.findall(r"<nav class=\"ds-nav\"[^>]*>(.*?)</nav>", coh_html, _re.S)[0]
    assert len(nav_block.split("<a ")) - 1 == 5
    assert "分群管理" in nav_block
    assert "实体管理" in nav_block
    assert "门店关联" in nav_block
    assert "变更记录" in nav_block
    assert "通知管理" in nav_block
    assert "档案底表" not in nav_block
    assert "mg-role-pill" not in coh_html
    assert "门店清洗" not in nav_block
    assert "客户群归属" not in nav_block
    coh_visible = _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", coh_html, flags=_re.S | _re.I)
    for forbidden in (
        "页面均已脱敏",
        "已脱敏",
        "敏感列",
        "PII",
        "SQLite",
        "JSON",
        "CSRF",
        "系统自动同步",
        "统一引用",
        "slug:",
    ):
        assert forbidden not in coh_visible, f"/cohorts leaked forbidden copy: {forbidden}"

    # 校验全部页面无裸 / 与原始 Unicode 箭头，无 .ant-page-header-sub 元素，保留 22x22 BoardUI 箭头、垂直居中、冻结顶栏、24px 弹窗留白与弹窗滚动锁规范
    for page_html in (idx_html, map_html, seg_html, own_html, coh_html):
        assert "" not in page_html and "" not in page_html
        assert "↑↓" not in page_html
        assert 'class="ant-page-header-sub"' not in page_html
        assert "width: 22px; height: 22px;" in page_html
        assert "padding: 7px 38px 7px 12px" in page_html
        assert "line-height: 20px;" in page_html
        assert "padding: 24px;" in page_html
        assert "max-height: calc(100vh - 48px);" in page_html
        assert "flex: 0 0 auto;" in page_html
        assert "flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain;" in page_html
        assert "overscroll-behavior: contain;" in page_html
        assert "document.documentElement.style.overflow" in page_html
        assert ".ant-header, .topbar, body > .nav" in page_html
        assert ':where(input[type="checkbox"], input[type="radio"])' in page_html

    # 校验 /segments 门店勾选框用 label 容器垂直居中，不裸放 checkbox
    assert '<label class="mg-store-check"' in seg_html

    # 校验所有模板均使用标准 sprite.svg（<use href="#i-..."/>），无手写散装 SVG 或禁用箭头符号
    tmpl_dir = Path(__file__).resolve().parents[1] / "lanxin_groups" / "templates"
    for tmpl_path in sorted(tmpl_dir.glob("*.html")):
        raw = tmpl_path.read_text(encoding="utf-8")
        assert "ant-mb-3" not in raw, f"{tmpl_path.name} should use ant-mb-4 spacing"
        for svg_block in _re.findall(r"<svg[^>]*>.*?</svg>", raw, _re.S):
            assert "<use " in svg_block, f"{tmpl_path.name} contains hand-written non-sprite SVG"
        assert not _re.search(r"[▲▴►▸◄◂→←↑↓›‹»«]", raw), f"{tmpl_path.name} contains raw Unicode arrow"

    # Create segment via REST API
    r_create = tc.post("/api/v1/segments", json={"slug": "vip-focus", "name": "VIP重点店", "store_codes": ["YC-SH01"]})
    assert r_create.status_code == 201
    assert r_create.get_json()["segment"]["store_count"] == 1

    # Batch resolve API
    r_res = tc.post("/api/v1/resolve", json={"raw_stores": ["云驰宁波慈溪展厅"], "room_ids": ["wr_ewid_match"]})
    assert r_res.status_code == 200
    body = r_res.get_json()
    assert body["stores"]["云驰宁波慈溪展厅"]["target_code"] == "MSCZJS005"
    assert body["groups"]["wr_ewid_match"]["target_code"] == "YC-SH01"

    # Readonly user blocked from write operations
    monkeypatch.setenv("GROUPS_DEV_ROLE", "readonly_admin")
    r_forbid = tc.post("/api/v1/segments", json={"slug": "bad", "name": "禁止"})
    assert r_forbid.status_code == 403


def test_web_forms_csrf_and_batch_assign(tmp_path: Path, monkeypatch):
    import re as _re

    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups.sqlite3"
    exp_file = tmp_path / "store_groups.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    monkeypatch.setenv("GROUPS_DEV_REGIONS", "西南区")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # Missing CSRF -> 400
    assert tc.post("/groups/batch-assign", data={"room_ids": ["wr_pending_city"], "target_code": "MSCSCS010"}).status_code == 400

    html = tc.get("/mappings").get_data(as_text=True)
    m = _re.search(r'name="_csrf" value="([^"]+)"', html)
    assert m is not None
    tok = m.group(1)

    resp = tc.post(
        "/groups/batch-assign",
        data={
            "_csrf": tok,
            "room_ids": ["wr_pending_city", "wr_fleet_chat"],
            "target_code": "MSCSCS010",
            "status": "assigned",
            "note": "督导人工分配拉萨至成都",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    cli = client.StoreGroupsClient(export_path=exp_file)
    assert cli.resolve_group("wr_pending_city")["code"] == "MSCSCS010"
    assert cli.resolve_group("wr_fleet_chat")["code"] == "MSCSCS010"


def test_relations_xlsx_ingestion_dual_id_vip_and_test_drive_isolation(tmp_path: Path, monkeypatch):
    import openpyxl

    src = _seed_sample_sources(tmp_path)

    # 扩展 scrm_cache：新增企业车用车人企微、车主新电话、以及试驾车专员企微
    s = sqlite3.connect(str(src["scrm_cache"]))
    s.executescript(
        """
        INSERT INTO scrm_follow VALUES
            ('wm_rel_new_owner_phone', '13700137777', '', 0),
            ('wm_testdrive_staff', '13600136666', '', 0);
        INSERT INTO scrm_group_member VALUES
            ('wr_rel_owner_phone', 'wm_rel_new_owner_phone', 2),
            ('wr_rel_testdrive', 'wm_testdrive_staff', 2);
        """
    )
    s.commit()
    s.close()

    # 扩展 timeout.db：新增3个测试群（1. 仅凭关系表车主电话命中；2. 试驾车专员在拉萨群不得误投；3. 同城多店靠DMS交付迁移映射）
    t = sqlite3.connect(str(src["timeout"]))
    t.executescript(
        """
        INSERT INTO chat_store VALUES
            ('wr_rel_owner_phone', '云驰汽车拉萨体验中心', '西南战区', 'VIP交付群', 1, '2026-12-20', 'u10', '客服', '拉萨店', 5),
            ('wr_rel_testdrive', '云驰汽车拉萨体验中心', '西南战区', '拉萨普通群', 1, '2026-12-21', 'u11', '客服', '拉萨店', 4),
            ('wr_rel_dms_trans', '云驰武汉品牌体验中心', '华中战区', '武汉无车群', 1, '2026-12-22', 'u12', '客服', '武汉品牌店', 4);
        """
    )
    t.commit()
    t.close()

    # 构造 DMS 客户车辆关系 .xlsx
    rel_xlsx = tmp_path / "客户车辆关系20261228.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "客户车辆关系20261228"
    ws.append([
        "VIN", "车辆品牌", "售后车系", "车系名称", "车型名称", "销售车型", "车牌号",
        "用车人ID", "用车人姓名", "用车人电话", "所属门店编码", "所属门店名称",
        "交付门店编码", "交付门店名称", "车主姓名/企业名称", "车主电话", "车主ID",
        "数据类型", "VIP属性", "VIP等级", "异常车辆标签", "创建时间",
    ])
    # 1) 人车分离 + 新车主未脱敏电话 + S级VIP + 假车牌过滤 + 所属门店覆盖交付门店
    ws.append([
        "LDP29H00000009001", "云驰", "YC-7", "YC-7", "Max+", "YC-7 Max+", "036595",
        "14411500009001", "王司机", "137****0000", "MSCHUB009", "云驰汽车武汉龙阳用户中心",
        "MSCHUB007", "云驰武汉品牌体验中心", "某科技公司", "13700137777", "14411500009999",
        "客户", "战略合作伙伴", "S", "", "2026-12-10",
    ])
    # 2) DMS 交付迁移（4台车从 云驰武汉品牌体验中心 MSCHUB007 -> 所属门店 YC-SH01，用于解决武汉多店歧义）
    for idx in range(4):
        ws.append([
            f"LDP29H0000000910{idx}", "云驰", "YC-X5", "YC-X5", "Pro", "YC-X5 Pro", "",
            f"1441150000910{idx}", f"客户{idx}", "", "YC-SH01", "云驰汽车武汉光谷服务中心",
            "MSCHUB007", "云驰武汉品牌体验中心", f"客户{idx}", f"1350013500{idx}", f"1441150000910{idx}",
            "客户", "", "", "", "2026-12-11",
        ])
    # 3) 试驾车（试驾专员名下2台试驾车，挂在 YC-SH01；绝不能污染拉萨客户群 wr_rel_testdrive！）
    for idx in range(2):
        ws.append([
            f"LDP29H0000000920{idx}", "云驰", "YC-7", "YC-7", "试驾", "YC-7 试驾", f"鄂AF920{idx}D",
            "14411588888888", "试驾专员", "", "YC-SH01", "云驰汽车武汉光谷服务中心",
            "YC-SH01", "云驰汽车武汉光谷服务中心", "武汉光谷店", "13600136666", "14411588888888",
            "试驾车", "", "", "", "2026-12-12",
        ])
    wb.save(str(rel_xlsx))

    db_file = tmp_path / "groups_rel.sqlite3"
    exp_file = tmp_path / "store_groups_rel.json"
    conn = db.connect(db_file)
    try:
        res = engine.full_sync(
            conn,
            contacts_db=src["contacts"],
            reportdb_path=src["reportdb"],
            scrm_cache_path=src["scrm_cache"],
            timeout_db_path=src["timeout"],
            relations_xlsx_path=rel_xlsx,
            vehicles_csv_path=src["vehicles_csv"],
            users_csv_path=src["users_csv"],
        )
        s = res["summary"]
        assert s["vehicles_test_drive"] == 2
        assert s["owners_test_drive"] == 1
        assert s["owners_vip"] >= 2  # 用车人 + 车主均标记 S 级 VIP

        # 验证假车牌 036595 被过滤，所属门店 MSCHUB009 正确入库
        vrow = conn.execute(
            "SELECT plate, target_code, vip_level, user_id, owner_id FROM vehicle_attribution WHERE vin='LDP29H00000009001'"
        ).fetchone()
        assert vrow["plate"] == ""
        assert vrow["target_code"] == "MSCHUB009"
        assert vrow["vip_level"] == "S"
        assert vrow["user_id"] == "14411500009001"
        assert vrow["owner_id"] == "14411500009999"

        gmap = {r["room_id"]: dict(r) for r in conn.execute("SELECT * FROM group_assignments")}
        # 1) 关系表新增的车主未脱敏电话（哈希匹配）成功将 VIP 群归属至武汉龙阳 MSCHUB009
        assert gmap["wr_rel_owner_phone"]["target_code"] == "MSCHUB009"
        assert gmap["wr_rel_owner_phone"]["method"] == "vehicle_attr"
        # 2) 试驾车专员在拉萨群中被隔离，不把拉萨群误归武汉
        assert gmap["wr_rel_testdrive"]["status"] == "pending"
        # 3) 武汉品牌体验中心靠 DMS 官方交付→所属迁移（4:1 超过 60%）自动映射到 YC-SH01！
        assert gmap["wr_rel_dms_trans"]["target_code"] == "YC-SH01"
        m_row = conn.execute("SELECT source, target_code FROM store_mappings WHERE raw_name='云驰武汉品牌体验中心'").fetchone()
        assert m_row["target_code"] == "YC-SH01"
        assert m_row["source"] == "dms_transition"

        # 确认零明文手机号写入 DB 与 JSON
        export.export_payload(conn, exp_file)
        assert "13700137777" not in exp_file.read_text(encoding="utf-8")
        assert "13600136666" not in exp_file.read_text(encoding="utf-8")
    finally:
        conn.close()

    # 验证 /owners?vip_level=S 页面与 API
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()
    r = tc.get("/api/v1/owners?vip_level=S")
    assert r.status_code == 200
    body = r.get_json()
    assert body["total"] == 2
    assert body["stats"]["test_drive_vehicles"] == 2
    assert body["stats"]["by_vip"]["S"] == 2


def test_contacts_auto_sync_watcher_refreshes_on_new_store(tmp_path: Path, monkeypatch):
    """当兰芯联络人 store_directory.json 更新新增门店时，分群系统在下次请求时自动同步并刷新 store_groups.json。"""
    import time as _time

    c_export = tmp_path / "store_directory.json"
    c_export.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "云驰汽车武汉光谷服务中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "洪山区",
                        "status": "active",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(c_export))
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_AUTO_WATCH_CONTACTS", "1")

    db_file = tmp_path / "groups_watch.sqlite3"
    exp_file = tmp_path / "store_groups_watch.json"
    app = web.create_app(db_path=db_file, export_path=exp_file)
    app.extensions["contacts_auto_syncer"].min_check_interval = 0.0
    tc = app.test_client()

    r1 = tc.get("/api/v1/stores")
    assert r1.status_code == 200
    assert r1.get_json()["count"] == 1
    assert exp_file.is_file()

    # 模拟兰芯联络人新增 1 家门店并覆盖导出 store_directory.json（推进 mtime）
    _time.sleep(0.02)
    c_export.write_text(
        json.dumps(
            {
                "version": 2,
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "云驰汽车武汉光谷服务中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "洪山区",
                        "status": "active",
                    },
                    {
                        "code": "MSCSCS088",
                        "name": "云驰汽车重庆渝北用户中心",
                        "region": "西南区",
                        "province": "重庆市",
                        "city": "重庆市",
                        "district": "渝北区",
                        "status": "active",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    r2 = tc.get("/api/v1/stores")
    assert r2.status_code == 200
    body2 = r2.get_json()
    assert body2["count"] == 2
    codes = {s["code"] for s in body2["stores"]}
    assert "MSCSCS088" in codes

    # 同时验证 store_groups.json 已自动重导出，含新店与西南区分群
    exported = json.loads(exp_file.read_text(encoding="utf-8"))
    assert exported["store_count"] == 2
    xinan = next(seg for seg in exported["segments"] if seg["slug"] == "region-xinan")
    assert "MSCSCS088" in xinan["store_codes"]



def test_legacy_segment_descriptions_and_audit_human_readable(tmp_path: Path, monkeypatch):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_audit.sqlite3"
    exp_file = tmp_path / "store_groups_audit.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    # 模拟旧版 SQLite 中残留的内部同步/规则文案
    with conn:
        conn.execute("UPDATE segments SET description='供各业务系统统一引用，系统自动同步' WHERE slug='all-active'")
        conn.execute("UPDATE segments SET description='自动随联系人区域同步' WHERE slug='region-huazhong'")
        conn.execute("UPDATE segments SET description='云驰直营体系在网门店（与大区叠加）' WHERE slug='direct-stores'")
    conn.close()

    # 1) 重新打开 DB 时自动幂等清理
    conn2 = db.connect(db_file)
    descs = {r["slug"]: r["description"] for r in conn2.execute("SELECT slug, description FROM segments")}
    for bad in ("同步", "统一引用", "叠加", "联系人"):
        assert all(bad not in d for d in descs.values())
    assert descs["direct-stores"] == "直营体系在网售后门店"
    assert db.clean_legacy_segment_descriptions(conn2) == 0

    # 2) sync_contacts 同样幂等清理
    with conn2:
        conn2.execute("UPDATE segments SET description='自动随联系人区域同步' WHERE slug='region-huadong'")
    engine.sync_contacts(conn2, contacts_db=src["contacts"], reportdb_path=src["reportdb"])
    d_hd = conn2.execute("SELECT description FROM segments WHERE slug='region-huadong'").fetchone()["description"]
    assert d_hd == ""

    # 3) 写入各类审计记录，验证 /audit 对象列与摘要列完全中文化且无内部 ID / 英文枚举
    with conn2:
        conn2.execute(
            """
            INSERT INTO group_assignments(
                room_id, group_name, in_robot, raw_store, status, method, updated_at, updated_by
            ) VALUES ('wr_unnamed_999', '', 0, '云驰汽车拉萨体验中心', 'pending', 'pending', '2026-12-28 10:00:00', 'system')
            """
        )
    ops.set_store_mapping(conn2, raw_name="云驰汽车拉萨体验中心", status="non_store", actor="sup1", actor_role="supervisor")
    ops.set_store_mapping(conn2, raw_name="云驰汽车拉萨体验中心", status="pending", actor="sup1", actor_role="supervisor")
    ops.assign_group(conn2, room_id="wr_pending_city", status="non_store", actor="sup1", actor_role="supervisor")
    ops.assign_group(conn2, room_id="wr_unnamed_999", status="pending", actor="sup1", actor_role="supervisor")
    ops.batch_assign_groups(conn2, room_ids=["wr_pending_city", "wr_fleet_chat"], status="pending", actor="sup1", actor_role="supervisor")
    ops.create_segment(conn2, slug="seg-deadbeef", name="华中重点店", store_codes=["YC-SH01"], actor="sup1", actor_role="supervisor")
    ops.update_segment(conn2, slug="seg-deadbeef", name="华中核心店", store_codes=["YC-SH01", "MSCHUB009"], actor="sup1", actor_role="supervisor")
    ops.delete_segment(conn2, slug="seg-deadbeef", actor="sup1", actor_role="supervisor")
    conn2.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()
    audit_html = tc.get("/audit").get_data(as_text=True)

    assert "记录数据同步、门店归并确认、客户群指派与门店分群调整操作" not in audit_html
    assert "全量数据" in audit_html
    assert "拉萨客户群" in audit_html
    assert "未命名客户群" in audit_html
    assert "批量 2 个客户群" in audit_html
    assert "华中核心店" in audit_html
    assert "华中重点店" in audit_html
    assert "状态改为 非门店" in audit_html
    assert "状态改为 待人工分配" in audit_html
    assert "状态设为 待人工分配" in audit_html
    assert "已关联企微" in audit_html
    for forbidden in (
        "wr_pending_city",
        "wr_unnamed_999",
        "batch:2",
        "seg-deadbeef",
        "企微映射",
        "状态改为 pending",
        "状态改为 non_store",
        "状态改为 assigned",
        "状态改为 mapped",
        "状态设为 pending",
        "状态设为 non_store",
    ):
        assert forbidden not in audit_html, f"/audit leaked raw identifier/enum: {forbidden}"


def _extract_csrf(html: str) -> str:
    m = _re.search(r'name="_csrf" value="([^"]+)"', html)
    assert m is not None, "missing _csrf hidden input"
    return m.group(1)


@pytest.mark.parametrize("role", ["supervisor", "admin"])
def test_full_edit_permissions_for_supervisor_and_admin(tmp_path: Path, monkeypatch, role: str):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / f"groups_{role}.sqlite3"
    exp_file = tmp_path / f"store_groups_{role}.json"
    monkeypatch.setenv("LANXIN_CONTACTS_DB_PATH", str(src["contacts"]))
    monkeypatch.setenv("LANXIN_REPORTDB_PATH", str(src["reportdb"]))
    monkeypatch.setenv("LANXIN_SCRM_CACHE_DB_PATH", str(src["scrm_cache"]))
    monkeypatch.setenv("LANXIN_TIMEOUT_DB_PATH", str(src["timeout"]))
    monkeypatch.setenv("LANXIN_OWNER_VEHICLES_CSV", str(src["vehicles_csv"]))
    monkeypatch.setenv("LANXIN_OWNER_USERS_CSV", str(src["users_csv"]))
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", role)
    if role == "supervisor":
        monkeypatch.setenv("GROUPS_DEV_REGIONS", "华中区")
    else:
        monkeypatch.delenv("GROUPS_DEV_REGIONS", raising=False)

    conn = db.connect(db_file)
    engine.full_sync(conn)
    export.export_payload(conn, exp_file)
    conn.close()

    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 1) CSRF 错误文案已清洗（通过本区门店关联表单校验）
    bad_csrf = tc.post("/mappings/update", data={"_csrf": "bad-token"})
    assert bad_csrf.status_code == 400
    bad_txt = bad_csrf.get_data(as_text=True)
    assert "页面校验已过期，请刷新后重试" in bad_txt
    assert "CSRF" not in bad_txt

    # 2) 页面权限与全自动同步边界校验：所有角色均不渲染手动「立即同步」按钮，仅超管可见通知管理
    idx_html = tc.get("/").get_data(as_text=True)
    map_html = tc.get("/mappings").get_data(as_text=True)
    assert "立即同步" not in idx_html
    if role == "admin":
        assert "通知管理" in idx_html
    else:
        assert "通知管理" not in idx_html
    tok = _extract_csrf(map_html)

    # 3) 门店映射更新（本区域允许；督导跨区 403）
    r_map_form = tc.post(
        "/mappings/update",
        data={"_csrf": tok, "raw_name": "云驰汽车拉萨体验中心", "target_code": "YC-SH01", "status": "mapped"},
    )
    assert r_map_form.status_code == 302
    r_map_api = tc.post(
        "/api/v1/mappings",
        json={"raw_name": "云驰汽车拉萨体验中心", "target_code": "MSCHUB009", "status": "mapped"},
    )
    assert r_map_api.status_code == 200 and r_map_api.get_json()["ok"] is True
    if role == "supervisor":
        assert tc.post(
            "/api/v1/mappings",
            json={"raw_name": "云驰汽车拉萨体验中心", "target_code": "MSCSCS010", "status": "mapped"},
        ).status_code == 403

    # 4) 客户群单条指派 + 批量指派（本区域允许）
    r_grp_form = tc.post(
        "/groups/assign",
        data={"_csrf": tok, "room_id": "wr_pending_city", "target_code": "YC-SH01", "status": "assigned"},
    )
    assert r_grp_form.status_code == 302
    r_grp_api = tc.post(
        "/api/v1/groups/wr_pending_city/assign",
        json={"target_code": "MSCHUB009", "status": "assigned"},
    )
    assert r_grp_api.status_code == 200 and r_grp_api.get_json()["ok"] is True
    r_grp_batch = tc.post(
        "/groups/batch-assign",
        data={"_csrf": tok, "room_ids": ["wr_pending_city", "wr_fleet_chat"], "target_code": "YC-SH01", "status": "assigned"},
    )
    assert r_grp_batch.status_code == 302

    # 5) 门店分群增改删（表单，本区域门店）
    r_seg_create = tc.post(
        "/segments/create",
        data={"_csrf": tok, "slug": f"form-{role}", "name": f"表单分群-{role}", "color": "green", "store_codes": ["YC-SH01"]},
    )
    assert r_seg_create.status_code == 302
    r_seg_upd = tc.post(
        f"/segments/form-{role}/update",
        data={"_csrf": tok, "name": f"表单分群已改-{role}", "color": "orange", "store_codes": ["YC-SH01", "MSCHUB009"]},
    )
    assert r_seg_upd.status_code == 302
    r_seg_del = tc.post(f"/segments/form-{role}/delete", data={"_csrf": tok})
    assert r_seg_del.status_code == 302

    # 6) 门店分群增改删（REST API POST / PUT / DELETE）
    r_api_post = tc.post(
        "/api/v1/segments",
        json={"slug": f"api-{role}", "name": f"接口分群-{role}", "store_codes": ["YC-SH01"]},
    )
    assert r_api_post.status_code == 201
    r_api_put = tc.put(
        f"/api/v1/segments/api-{role}",
        json={"name": f"接口分群已改-{role}", "store_codes": ["YC-SH01", "MSCHUB009"]},
    )
    assert r_api_put.status_code == 200 and r_api_put.get_json()["segment"]["store_count"] == 2
    r_api_del = tc.delete(f"/api/v1/segments/api-{role}")
    assert r_api_del.status_code == 200 and r_api_del.get_json()["ok"] is True

    # 7) 全局车主数据上传与全量同步：仅 admin 允许，supervisor 一律 403
    if role == "admin":
        r_upload = tc.post(
            "/owners/upload",
            data={
                "_csrf": tok,
                "vehicles_csv": (io.BytesIO(src["vehicles_csv"].read_bytes()), "owner_vehicles.csv"),
                "users_csv": (io.BytesIO(src["users_csv"].read_bytes()), "owner_users.csv"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        assert r_upload.status_code == 200
        up_html = r_upload.get_data(as_text=True)
        assert "并完成数据更新" in up_html
        assert "已关联企微" in up_html
        assert "并完成清洗关联" not in up_html
        assert "企微映射" not in up_html

        # 浏览器手工同步表单已关闭（403），后台定时/令牌自动化 API（/api/v1/sync）保留可用
        r_sync_form = tc.post("/sync", data={"_csrf": tok, "next": "/"})
        assert r_sync_form.status_code == 403
        assert tc.post("/owners/sync-dms", data={"_csrf": tok}).status_code == 403
        r_sync_api = tc.post("/api/v1/sync")
        assert r_sync_api.status_code == 200 and r_sync_api.get_json()["ok"] is True
    else:
        assert tc.post("/owners/upload", data={"_csrf": tok}).status_code == 403
        assert tc.post("/owners/sync-dms", data={"_csrf": tok}).status_code == 403
        assert tc.post("/sync", data={"_csrf": tok}).status_code == 403
        assert tc.post("/api/v1/sync").status_code == 403


@pytest.mark.parametrize("role", ["readonly_admin", "user"])
def test_readonly_and_user_blocked_from_all_writes(tmp_path: Path, monkeypatch, role: str):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / f"groups_{role}.sqlite3"
    exp_file = tmp_path / f"store_groups_{role}.json"
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", role)

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 只读页面均可打开且 can_edit == False（不展示写操作入口、empty-row colspan 正确）
    idx_html = tc.get("/").get_data(as_text=True)
    assert "立即同步" not in idx_html
    map_html = tc.get("/mappings").get_data(as_text=True)
    assert "人工调整" not in map_html
    assert 'colspan="4"' in tc.get("/mappings?q=__no_such__").get_data(as_text=True)
    seg_html = tc.get("/segments").get_data(as_text=True)
    assert "新建门店分群" not in seg_html
    if role == "readonly_admin":
        own_html = tc.get("/owners").get_data(as_text=True)
        assert "导入车主数据" not in own_html
    else:
        assert tc.get("/owners").status_code == 403
        assert tc.get("/vehicles").status_code == 403

    # 全部写表单与写 API 均返回 403
    assert tc.post("/mappings/update", data={"raw_name": "x", "target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/groups/assign", data={"room_id": "wr_pending_city", "target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/groups/batch-assign", data={"room_ids": ["wr_pending_city"], "target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/segments/create", data={"slug": "x", "name": "x"}).status_code == 403
    assert tc.post("/segments/direct-stores/update", data={"name": "x"}).status_code == 403
    assert tc.post("/segments/direct-stores/delete").status_code == 403
    assert tc.post("/owners/upload").status_code == 403
    assert tc.post("/sync").status_code == 403
    assert tc.post("/api/v1/mappings", json={"raw_name": "x", "target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/api/v1/groups/wr_pending_city/assign", json={"target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/api/v1/groups/batch-assign", json={"room_ids": ["wr_pending_city"], "target_code": "YC-SH01"}).status_code == 403
    assert tc.post("/api/v1/segments", json={"slug": "x", "name": "x"}).status_code == 403
    assert tc.put("/api/v1/segments/direct-stores", json={"name": "x"}).status_code == 403
    assert tc.delete("/api/v1/segments/direct-stores").status_code == 403
    assert tc.post("/api/v1/sync").status_code == 403


def test_lanxin_auth_allowed_for_supervisor_and_admin(tmp_path: Path, monkeypatch):
    try:
        import lanxin_auth  # noqa: F401
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
        if sibling.is_dir():
            monkeypatch.syspath_prepend(str(sibling))
        else:
            pytest.skip("lanxin_auth not available in test environment")

    from lanxin_auth.core import Request as AuthRequest, Session as AuthSession

    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_auth.sqlite3"
    exp_file = tmp_path / "store_groups_auth.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    tokens = {
        "tok_admin_0123456789abcdef": ("alice", "admin"),
        "tok_super_0123456789abcdef": ("bob", "supervisor"),
        "tok_ro_0123456789abcdef012": ("carol", "readonly_admin"),
        "tok_user_0123456789abcdef0": ("dave", "user"),
    }
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "on")
    app = web.create_app(
        db_path=db_file,
        export_path=exp_file,
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://groups.example.com",
            "session_secret": "s" * 40,
            "service_tokens": tokens,
        },
    )
    auth = app.extensions["lanxin_auth"]
    assert auth.cfg.write_role == "supervisor"
    assert "/*" in auth.cfg.supervisor_write_paths

    supervisor_write_cases = [
        ("POST", "/mappings/update"),
        ("POST", "/groups/assign"),
        ("POST", "/groups/batch-assign"),
        ("POST", "/segments/create"),
        ("POST", "/segments/direct-stores/update"),
        ("POST", "/segments/direct-stores/delete"),
        ("POST", "/api/v1/mappings"),
        ("POST", "/api/v1/groups/wr_pending_city/assign"),
        ("POST", "/api/v1/groups/batch-assign"),
        ("POST", "/api/v1/segments"),
        ("PUT", "/api/v1/segments/test-seg"),
        ("DELETE", "/api/v1/segments/test-seg"),
    ]
    admin_only_write_cases = [
        ("POST", "/owners/upload"),
        ("POST", "/owners/sync-dms"),
        ("POST", "/sync"),
        ("POST", "/api/v1/sync"),
        ("POST", "/api/v1/owners/sync-from-dms"),
        ("POST", "/api/notifications/rules"),
    ]
    read_cases = [
        ("GET", "/"),
        ("GET", "/entities"),
        ("GET", "/mappings"),
        ("GET", "/groups"),
        ("GET", "/segments"),
        ("GET", "/audit"),
        ("GET", "/api/v1/stores"),
    ]

    for role in ("admin", "supervisor", "readonly_admin", "store", "user"):
        sess = AuthSession(sub=role, name=role, display=role, email="", role=role, exp=9999999999.0, ga=(role == "admin"))
        for method, path in read_cases:
            ok, _ = auth.allowed(AuthRequest(method, path, {}, {}, {}), sess)
            assert ok is True, f"{role} should be allowed on {method} {path}"
        expect_sup_write = role in ("admin", "supervisor")
        for method, path in supervisor_write_cases:
            ok, _ = auth.allowed(AuthRequest(method, path, {}, {}, {}), sess)
            assert ok is expect_sup_write, f"{role} expected {expect_sup_write} on {method} {path}"
        for method, path in admin_only_write_cases:
            ok, _ = auth.allowed(AuthRequest(method, path, {}, {}, {}), sess)
            assert ok is (role == "admin"), f"{role} expected {role == 'admin'} on {method} {path}"
        # /notifications GET 仅允许 admin 与 readonly_admin
        ok_n, _ = auth.allowed(AuthRequest("GET", "/notifications", {}, {}, {}), sess)
        assert ok_n is (role in ("admin", "readonly_admin")), f"{role} on GET /notifications"

    # 端到端通过 lanxin_auth before_request 中间件验证各角色读写行为
    tc = app.test_client()
    hdr_adm = {"Authorization": "Bearer tok_admin_0123456789abcdef"}
    adm_home = tc.get("/", headers=hdr_adm)
    assert adm_home.status_code == 200
    adm_html = adm_home.get_data(as_text=True)
    assert "立即同步" not in adm_html
    assert "通知管理" in adm_html
    r_post = tc.post("/api/v1/segments", json={"slug": "auth-admin", "name": "认证分群-admin", "store_codes": ["YC-SH01"]}, headers=hdr_adm)
    assert r_post.status_code == 201
    r_put = tc.put("/api/v1/segments/auth-admin", json={"name": "认证分群改-admin"}, headers=hdr_adm)
    assert r_put.status_code == 200
    r_del = tc.delete("/api/v1/segments/auth-admin", headers=hdr_adm)
    assert r_del.status_code == 200

    # 未绑定区域的 supervisor service-token 可读全国但禁止跨区/无区域写入且不展示立即同步
    hdr_sup = {"Authorization": "Bearer tok_super_0123456789abcdef"}
    assert tc.get("/", headers=hdr_sup).status_code == 200
    assert "立即同步" not in tc.get("/", headers=hdr_sup).get_data(as_text=True)
    assert tc.get("/notifications", headers=hdr_sup).status_code == 403
    assert tc.post("/api/v1/sync", headers=hdr_sup).status_code == 403

    for tok in ("tok_ro_0123456789abcdef012", "tok_user_0123456789abcdef0"):
        hdr = {"Authorization": f"Bearer {tok}"}
        assert tc.get("/", headers=hdr).status_code == 200
        assert "立即同步" not in tc.get("/", headers=hdr).get_data(as_text=True)
        assert tc.post("/api/v1/segments", json={"slug": "deny", "name": "deny"}, headers=hdr).status_code == 403
        assert tc.put("/api/v1/segments/direct-stores", json={"name": "deny"}, headers=hdr).status_code == 403
        assert tc.delete("/api/v1/segments/direct-stores", headers=hdr).status_code == 403

    # 验证 lanxin_auth userbar 服务端直接注入 <header class="ant-header"> 内部（ub-docked，不浮动）
    from lanxin_auth.userbar import inject as ub_inject, userbar_html as ub_html

    raw_page = tc.get("/", headers={"Authorization": "Bearer tok_super_0123456789abcdef"}).get_data(as_text=True)
    demo_sess = AuthSession(sub="u1", name="bob", display="Bob", email="", role="supervisor", exp=9999999999.0, via="session")
    bar = ub_html(demo_sess, auth.cfg, "on")
    injected = ub_inject(raw_page, bar)
    header_match = _re.search(r"<header class=\"ant-header\">.*?</header>", injected, _re.S)
    assert header_match is not None
    assert 'id="lanxin-userbar"' in header_match.group(0)
    assert "ub-docked" in header_match.group(0)


def test_groups_lanclaw_notifications_and_segment_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    db_file = tmp_path / "groups.sqlite3"
    exp_file = tmp_path / "store_groups.json"
    dir_file = tmp_path / "store_directory.json"
    dir_file.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "武汉光谷用户中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800138000", "open_id": "ou_sup_1"},
                        "service_managers": [{"name": "李店长", "phone": "13900139000", "open_id": "ou_mgr_1"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("GROUPS_NOTIFY_RULES_FILE", raising=False)
    monkeypatch.setenv("GROUPS_DB", str(db_file))
    monkeypatch.setenv("GROUPS_ADMIN_PHONES", "13700137000")
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(dir_file))

    conn = db.connect(db_file)
    engine.sync_contacts(conn, contacts_export=dir_file)
    conn.close()

    # 预先写入一条旧版「未归属门店客户群」历史规则，验证启动时自动幂等清理，绝不再展示或触发
    rules_file = db_file.parent / "lanclaw_notify_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "version": 1,
                "rules": [
                    {
                        "id": "groups_unassigned_alert",
                        "name": "未归属门店客户群认领提醒",
                        "enabled": True,
                        "is_builtin": True,
                        "trigger_type": "unassigned_group_detected",
                        "trigger_params": {"threshold": 1},
                        "delivery_mode": "both",
                        "msg_format": "card",
                        "recipient_roles": ["supervisor", "admin"],
                        "custom_recipients": [],
                        "title_template": "客户群待指派门店提醒（{待归属群数} 个）",
                        "body_template": "请指派未归属门店客户群",
                        "todo_summary_template": "指派未归属门店客户群（共{待归属群数}个）",
                    },
                    {
                        "id": "groups_unmapped_store_alert",
                        "name": "新增待关联门店记录提醒",
                        "enabled": True,
                        "is_builtin": True,
                        "trigger_type": "unmapped_store_detected",
                        "trigger_params": {"threshold": 1},
                        "delivery_mode": "both",
                        "msg_format": "card",
                        "recipient_roles": ["admin"],
                        "custom_recipients": [],
                        "title_template": "待关联门店名称确认提醒（{待归并数} 条）",
                        "body_template": "待关联数量：{待归并数} 条，示例：{示例门店名称}",
                        "todo_summary_template": "确认待关联门店名称（共{待归并数}条）",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    app = web.create_app(db_path=db_file, export_path=exp_file)
    client = app.test_client()

    # 磁盘旧规则已被自动清理
    cleaned_rules = json.loads(rules_file.read_text(encoding="utf-8")).get("rules") or []
    assert all(r.get("id") != "groups_unassigned_alert" for r in cleaned_rules)

    r_page = client.get("/notifications")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert "通知管理" in html
    assert "未归属门店客户群" not in html
    assert "指派未归属门店客户群" not in html
    assert "" not in html and "" not in html

    # 通知管理权限：只读管理员仅可读(200 GET / 403 POST)，督导/门店/用户全部 403，仅超管可读写
    monkeypatch.setenv("GROUPS_DEV_ROLE", "readonly_admin")
    assert client.get("/notifications").status_code == 200
    assert client.post("/api/notifications/rules", json={"name": "禁止"}).status_code == 403

    for blocked_role in ("supervisor", "store", "user"):
        monkeypatch.setenv("GROUPS_DEV_ROLE", blocked_role)
        assert client.get("/notifications").status_code == 403
        assert client.post("/api/notifications/rules", json={"name": "禁止"}).status_code == 403

    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    r_save = client.post(
        "/api/notifications/rules",
        json={
            "name": "门店分群变更通知与待办",
            "trigger_type": "segment_updated",
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["supervisor"],
            "title_template": "分群更新 · {分群名称}",
            "body_template": "操作人：{操作人}",
            "todo_summary_template": "核对分群变更：{分群名称}",
        },
    )
    assert r_save.status_code == 200

    monkeypatch.setenv("LANXIN_LANCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "test-hc-token")
    sent_payloads: list[dict] = []

    def fake_hc_open(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
        return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": "om_grp_1"}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)
    r_seg = client.post(
        "/api/v1/segments",
        json={"slug": "key-stores", "name": "核心体验中心", "store_codes": ["YC-SH01"]},
    )
    assert r_seg.status_code == 201
    seg_hits = [p for p in sent_payloads if p.get("biz_key") == "segment-update:核心体验中心" and p.get("channel") == "both"]
    assert seg_hits
    seg_p = seg_hits[0]
    expected_seg_url = "https://portal.example.invalid/segments/cohorts?entity_type=store&cohort_id=key-stores"
    expected_ent_url = "https://portal.example.invalid/segments/entities"
    assert seg_p.get("action_url") == expected_seg_url
    assert seg_p.get("action_label") == "查看门店分群"
    assert (seg_p.get("todo") or {}).get("origin_url") == expected_seg_url
    assert seg_p.get("buttons") == [
        {"label": "查看门店分群", "url": expected_seg_url, "type": "primary"},
        {"label": "查看实体管理", "url": expected_ent_url, "type": "default"},
    ]
    seg_card_actions = [el for el in ((seg_p.get("card") or {}).get("elements") or []) if el.get("tag") == "action"]
    assert seg_card_actions and len(seg_card_actions[0]["actions"]) == 2
    assert seg_card_actions[0]["actions"][0]["url"] == expected_seg_url
    assert seg_card_actions[0]["actions"][0]["multi_url"]["pc_url"] == expected_seg_url
    assert seg_card_actions[0]["actions"][0]["text"]["content"] == "查看门店分群"
    assert seg_card_actions[0]["actions"][0]["type"] == "primary"
    assert seg_card_actions[0]["actions"][1]["url"] == expected_ent_url
    assert seg_card_actions[0]["actions"][1]["text"]["content"] == "查看实体管理"
    assert seg_card_actions[0]["actions"][1]["type"] == "default"

    # 1) 仅有待分配客户群、无待关联门店时：绝不下发任何客户群维度通知或待办
    sent_payloads.clear()
    conn2 = db.connect(db_file)
    engine._dispatch_sync_notifications(conn2, {"groups_pending": 58, "raw_stores_pending": 0})
    assert sent_payloads == []

    # 2) 存在待关联原始门店时：仅下发门店关联层级通知/待办，并附带 /segments/mappings?status=pending 与 /segments/entities 双按钮
    engine._dispatch_sync_notifications(conn2, {"groups_pending": 58, "raw_stores_pending": 2})
    conn2.close()
    assert len(sent_payloads) >= 1
    assert all(p.get("rule_id") != "groups_unassigned_alert" for p in sent_payloads)
    store_hits = [p for p in sent_payloads if p.get("phone") == "13700137000" and "stores-pending:" in str(p.get("biz_key") or "")]
    assert store_hits
    hit = store_hits[0]
    expected_map_url = "https://portal.example.invalid/segments/mappings?status=pending"
    assert hit.get("action_url") == expected_map_url
    assert hit.get("action_label") == "前往门店关联"
    assert (hit.get("todo") or {}).get("origin_url") == expected_map_url
    assert hit.get("buttons") == [
        {"label": "前往门店关联", "url": expected_map_url, "type": "primary"},
        {"label": "查看实体管理", "url": expected_ent_url, "type": "default"},
    ]
    store_card_actions = [el for el in ((hit.get("card") or {}).get("elements") or []) if el.get("tag") == "action"]
    assert store_card_actions and len(store_card_actions[0]["actions"]) == 2
    assert store_card_actions[0]["actions"][0]["url"] == expected_map_url
    assert store_card_actions[0]["actions"][0]["multi_url"]["pc_url"] == expected_map_url
    assert store_card_actions[0]["actions"][0]["text"]["content"] == "前往门店关联"
    assert store_card_actions[0]["actions"][0]["type"] == "primary"
    assert store_card_actions[0]["actions"][1]["url"] == expected_ent_url
    assert store_card_actions[0]["actions"][1]["text"]["content"] == "查看实体管理"
    assert store_card_actions[0]["actions"][1]["type"] == "default"


def test_user_cohorts_builtin_custom_excel_csv_and_pii_strip(tmp_path: Path, monkeypatch):
    import openpyxl

    src = _seed_sample_sources(tmp_path)
    # 构造含创建时间（交付/建档日期）与 S 级 VIP 的客户车辆关系表
    rel_xlsx = tmp_path / "客户车辆关系_cohorts.xlsx"
    wb_rel = openpyxl.Workbook()
    ws_rel = wb_rel.active
    ws_rel.title = "客户车辆关系"
    ws_rel.append([
        "VIN", "售后车系", "车系名称", "车型名称", "车牌号",
        "用车人ID", "用车人姓名", "所属门店编码", "所属门店名称",
        "交付门店编码", "交付门店名称", "车主姓名", "车主电话", "车主ID",
        "数据类型", "VIP属性", "VIP等级", "创建时间",
    ])
    ws_rel.append([
        "LDP29H00000000001", "YC-7", "YC-7", "Max+", "鄂AF12345",
        "14411500000001", "张明远", "YC-SH01", "云驰汽车武汉光谷服务中心",
        "YC-SH01", "云驰汽车武汉光谷服务中心", "张明远", "13800138001", "14411500000001",
        "客户", "重点客户", "S", "2026-12-10 09:30:00",
    ])
    ws_rel.append([
        "LDP29H00000000002", "全新YC-7", "全新YC-7", "Pro", "川AD12345",
        "14411500000002", "李晓华", "MSCSCS010", "云驰汽车成都机场路用户中心",
        "MSCSCS010", "云驰汽车成都机场路用户中心", "李晓华", "13800138002", "14411500000002",
        "客户", "", "A", "2026-12-15",
    ])
    wb_rel.save(str(rel_xlsx))

    db_file = tmp_path / "groups_cohorts.sqlite3"
    exp_file = tmp_path / "store_groups_cohorts.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        relations_xlsx_path=rel_xlsx,
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 1) 列表 API 包含默认分群、VIP、企微在群与车系内置分群
    r_list = tc.get("/api/v1/user-cohorts")
    assert r_list.status_code == 200
    body_list = r_list.get_json()
    assert body_list["manage_url"] == "/segments/cohorts"
    ids = {c["id"] for c in body_list["cohorts"]}
    assert {"default-delivery", "builtin-vip-owners", "builtin-wechat-group-owners"} <= ids
    assert any(cid.startswith("builtin-series-") for cid in ids)

    # 2) 内置 VIP 分群记录自动携带 DMS 交付/创建日期（YYYY-MM-DD）及标准在网门店/区域
    r_vip = tc.get("/api/v1/user-cohorts/builtin-vip-owners/records")
    assert r_vip.status_code == 200
    vip_recs = {r["vin"]: r for r in r_vip.get_json()["records"]}
    assert vip_recs["LDP29H00000000001"]["delivery_date"] == "2026-12-10"
    assert vip_recs["LDP29H00000000001"]["store_code"] == "YC-SH01"
    assert vip_recs["LDP29H00000000001"]["region"] == "华中区"
    assert vip_recs["LDP29H00000000001"]["vip_level"] == "S"
    assert vip_recs["LDP29H00000000002"]["delivery_date"] == "2026-12-15"
    assert vip_recs["LDP29H00000000002"]["region"] == "西南区"

    # 3) 构造自定义用户名单 Excel（含业务列与手机号/姓名/身份证/银行卡列）
    custom_buf = io.BytesIO()
    wb_c = openpyxl.Workbook()
    ws_c = wb_c.active
    ws_c.title = "春季回访名单"
    ws_c.append(["VIN码", "活动日期", "活动批次", "客户分层", "手机号码", "车主姓名", "身份证号", "银行卡号"])
    ws_c.append(["LDP29H00000000001", "2026-12-20", "春季批次A", "重点回访", "13800138001", "张明远", "420100199001011234", "6222021001122334455"])
    ws_c.append(["LDP29H00000000002", "2026-12-21", "春季批次B", "常规回访", "13800138002", "李晓华", "510100199102022345", "6222021001122334466"])
    wb_c.save(custom_buf)
    custom_bytes = custom_buf.getvalue()

    # 3a) Inspect 接口自动识别表头、VIN、日期列：高危凭据列（银行卡号）剔除，手机号与 18 位身份证号强制脱敏，其余业务字段原样保留
    r_insp = tc.post(
        "/api/v1/user-cohorts/inspect",
        data={"custom_file": (io.BytesIO(custom_bytes), "spring_list.xlsx")},
        content_type="multipart/form-data",
    )
    assert r_insp.status_code == 200
    insp_raw_txt = r_insp.get_data(as_text=True)
    assert "13800138001" not in insp_raw_txt
    assert "420100199001011234" not in insp_raw_txt
    assert "6222021001122334455" not in insp_raw_txt
    insp = r_insp.get_json()["inspect"]
    assert insp["selected_sheet"] == "春季回访名单"
    assert insp["recommended_vin_column"] == "VIN码"
    assert insp["recommended_date_column"] == "活动日期"
    assert insp["matched_relation_vins"] == 2
    assert set(insp["skipped_pii_columns"]) == {"银行卡号"}
    assert "银行卡号" not in insp["columns"]
    assert "手机号码" in insp["columns"] and "车主姓名" in insp["columns"] and "身份证号" in insp["columns"]
    assert insp["sample_rows"][0]["手机号码"] == "138****8001"
    assert insp["sample_rows"][0]["身份证号"] == "420100********1234"
    assert insp["sample_rows"][0]["车主姓名"] == "张明远"
    assert insp["cross_analysis"]["matched_count"] == 2
    assert insp["cross_analysis"]["match_rate"] == 100.0

    # 3b) 创建自定义分群
    r_create = tc.post(
        "/api/v1/user-cohorts",
        data={
            "name": "春季专项回访",
            "description": "华中与西南重点客户春季回访",
            "custom_file": (io.BytesIO(custom_bytes), "spring_list.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert r_create.status_code == 201
    created = r_create.get_json()["cohort"]
    cid = created["id"]
    assert created["record_count"] == 2
    assert "活动批次" in created["custom_headers"]
    assert "银行卡号" not in created["custom_headers"]
    field_keys = {f["key"] for f in created["fields"]}
    assert "custom:活动批次" in field_keys
    assert "custom:客户分层" in field_keys
    assert any(df["value"] == "delivery_date" for df in created["date_fields"])

    # 验证明细记录：手机号与 18 位身份证号强制脱敏，其余业务字段（姓名/VIN/批次）完整不脱敏
    r_recs = tc.get(f"/api/v1/user-cohorts/{cid}/records")
    assert r_recs.status_code == 200
    recs_txt = r_recs.get_data(as_text=True)
    assert "13800138001" not in recs_txt
    assert "420100199001011234" not in recs_txt
    assert "6222021001122334455" not in recs_txt
    recs_by_vin = {r["vin"]: r for r in r_recs.get_json()["records"]}
    assert recs_by_vin["LDP29H00000000001"]["store_code"] == "YC-SH01"
    assert recs_by_vin["LDP29H00000000001"]["region"] == "华中区"
    assert recs_by_vin["LDP29H00000000001"]["customer_name"] == "张明远"
    assert recs_by_vin["LDP29H00000000001"]["phone"] == "138****8001"
    assert recs_by_vin["LDP29H00000000001"]["custom_fields"]["活动批次"] == "春季批次A"
    assert recs_by_vin["LDP29H00000000001"]["custom_fields"]["手机号码"] == "138****8001"
    assert recs_by_vin["LDP29H00000000001"]["custom_fields"]["身份证号"] == "420100********1234"
    assert recs_by_vin["LDP29H00000000001"]["owner_id"] == "14411500000001"
    assert recs_by_vin["LDP29H00000000001"]["vehicle_url"].endswith("/vehicles/LDP29H00000000001")

    # 按大区过滤
    r_reg = tc.get(f"/api/v1/user-cohorts/{cid}/records?region=西南区")
    assert r_reg.status_code == 200
    assert r_reg.get_json()["total"] == 1
    assert r_reg.get_json()["records"][0]["vin"] == "LDP29H00000000002"

    # 3c) 模板下载（.xlsx 且不含高危凭据列）
    r_tpl = tc.get(f"/api/v1/user-cohorts/{cid}/template.xlsx")
    assert r_tpl.status_code == 200
    wb_tpl = openpyxl.load_workbook(io.BytesIO(r_tpl.data))
    tpl_headers = [c.value for c in wb_tpl.active[1]]
    assert "VIN码" in tpl_headers and "活动批次" in tpl_headers
    assert "银行卡号" not in tpl_headers

    # 3d) CSV 导入更新并追加新业务列
    csv_buf = io.StringIO()
    cw = csv.writer(csv_buf)
    cw.writerow(["VIN码", "活动日期", "活动批次", "客户分层", "回访渠道", "银行卡号"])
    cw.writerow(["LDP29H00000000001", "2026-12-25", "春季批次C", "重点回访", "电话回访", "6222021001122334455"])
    r_imp = tc.post(
        f"/api/v1/user-cohorts/{cid}/import",
        data={
            "expand_template": "1",
            "custom_file": (io.BytesIO(csv_buf.getvalue().encode("utf-8-sig")), "spring_v2.csv"),
        },
        content_type="multipart/form-data",
    )
    assert r_imp.status_code == 200
    imp_body = r_imp.get_json()
    assert imp_body["cohort"]["record_count"] == 1
    assert "回访渠道" in imp_body["cohort"]["custom_headers"]
    assert "银行卡号" not in imp_body["cohort"]["custom_headers"]

    # 3e) 通过 JSON 接口同步更新默认交付底表（模拟 NSS 上游同步）
    r_def = tc.post(
        "/api/v1/user-cohorts/default-delivery/import",
        json={
            "source": "nss-sync",
            "delivery_headers": ["销售渠道", "订单状态"],
            "records": [
                {
                    "vin": "LDP29H00000000001",
                    "delivery_date": "2026-12-10",
                    "delivery_fields": {"销售渠道": "直营", "订单状态": "已交付"},
                }
            ],
        },
    )
    assert r_def.status_code == 200
    def_detail = r_def.get_json()["cohort"]
    assert def_detail["record_count"] == 1
    assert any(f["key"] == "delivery:销售渠道" for f in def_detail["fields"])

    # 3f) 编辑与删除（含内置分群删除保护）
    r_upd = tc.put(f"/api/v1/user-cohorts/{cid}", json={"name": "春季专项回访二期", "description": "已更新"})
    assert r_upd.status_code == 200
    assert r_upd.get_json()["cohort"]["name"] == "春季专项回访二期"

    assert tc.delete("/api/v1/user-cohorts/default-delivery").status_code == 400
    assert tc.delete(f"/api/v1/user-cohorts/{cid}").status_code == 200
    assert tc.get(f"/api/v1/user-cohorts/{cid}").status_code == 404

    # 3g) 审计页全部展示中文分群名，不暴露原始 cohort-... 标识
    audit_html = tc.get("/audit").get_data(as_text=True)
    assert "春季专项回访二期" in audit_html
    assert "已交付车辆明细（默认）" in audit_html
    assert cid not in audit_html


def test_user_cohorts_nss_migration_zero_data_loss(tmp_path: Path, monkeypatch):
    src = _seed_sample_sources(tmp_path)
    nss_dir = tmp_path / "nss_data"
    (nss_dir / "datasets").mkdir(parents=True)
    (nss_dir / "vehicles.json").write_text(
        json.dumps(
            {
                "source": "交付订单202612.xlsx",
                "imported_at": "2026-12-28 12:00:00",
                "delivery_headers": ["大客户属性", "交付城市", "车主姓名", "身份证号"],
                "vehicles": [
                    {
                        "vin": "LDP29H00000000001",
                        "delivery_date": "2026-12-10",
                        "series_name": "YC-7",
                        "store_code": "YC-SH01",
                        "store_name": "云驰汽车武汉光谷服务中心",
                        "delivery_fields": {"大客户属性": "个人", "交付城市": "武汉", "车主姓名": "张明远", "身份证号": "420100199001011234"},
                    },
                    {
                        "vin": "LDP29H00000000002",
                        "delivery_date": "2026-12-12",
                        "series_name": "全新YC-7",
                        "store_code": "MSCSCS010",
                        "store_name": "云驰汽车成都机场路用户中心",
                        "delivery_fields": {"大客户属性": "直营", "交付城市": "成都"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (nss_dir / "datasets.json").write_text(
        json.dumps(
            {
                "datasets": [
                    {
                        "id": "default-delivery",
                        "name": "车辆交付明细（默认）",
                        "is_default": True,
                        "template": {"columns": ["大客户属性", "交付城市", "车主姓名", "身份证号"]},
                    },
                    {
                        "id": "ds-winter-care",
                        "name": "冬季关怀专项名单",
                        "description": "原 NSS 自定义名单",
                        "data_file": "datasets/ds-winter-care.json",
                        "template": {
                            "vin_column": "VIN码",
                            "default_date_column": "进厂日期",
                            "date_columns": ["进厂日期"],
                            "columns": ["活动主题", "进厂日期", "手机号码"],
                        },
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (nss_dir / "datasets" / "ds-winter-care.json").write_text(
        json.dumps(
            {
                "source": "winter.xlsx",
                "imported_at": "2026-12-27 10:00:00",
                "custom_headers": ["活动主题", "进厂日期", "手机号码"],
                "records": [
                    {
                        "vin": "LDP29H00000000001",
                        "record_key": "LDP29H00000000001",
                        "delivery_date": "2026-12-20",
                        "store_code": "YC-SH01",
                        "custom_fields": {"活动主题": "冬季检测", "进厂日期": "2026-12-20", "手机号码": "13800138001"},
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("LANXIN_NSS_DATA_DIR", str(nss_dir))
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")

    db_file = tmp_path / "groups_mig.sqlite3"
    exp_file = tmp_path / "store_groups_mig.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    conn.close()

    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 首次访问自动平滑迁移全部 NSS 交付底表与自定义分群，0 数据丢失；手机号与 18 位身份证号强制脱敏，其余业务字段原样保留
    r_list = tc.get("/api/v1/user-cohorts")
    assert r_list.status_code == 200
    by_id = {c["id"]: c for c in r_list.get_json()["cohorts"]}
    assert by_id["default-delivery"]["record_count"] == 2
    assert by_id["default-delivery"]["name"] == "已交付车辆明细（默认）"
    assert by_id["ds-winter-care"]["record_count"] == 1
    assert "车主姓名" in by_id["default-delivery"]["delivery_headers"]
    assert "手机号码" in by_id["ds-winter-care"]["custom_headers"]

    r_wc = tc.get("/api/v1/user-cohorts/ds-winter-care/records")
    assert r_wc.status_code == 200
    wc_txt = r_wc.get_data(as_text=True)
    assert "13800138001" not in wc_txt
    wc_rec = r_wc.get_json()["records"][0]
    assert wc_rec["region"] == "华中区"
    assert wc_rec["custom_fields"]["活动主题"] == "冬季检测"
    assert wc_rec["custom_fields"]["手机号码"] == "138****8001"

    def_recs_resp = tc.get("/api/v1/user-cohorts/default-delivery/records")
    assert "420100199001011234" not in def_recs_resp.get_data(as_text=True)
    assert "420100********1234" in def_recs_resp.get_data(as_text=True)
    assert "张明远" in def_recs_resp.get_data(as_text=True)

    # 重复触发迁移幂等不重复、不覆盖丢数据
    r_again = tc.post("/api/v1/user-cohorts/migrate-nss", json={})
    assert r_again.status_code == 200
    assert r_again.get_json()["cohorts"] == 0
    assert tc.get("/api/v1/user-cohorts/ds-winter-care/records").get_json()["total"] == 1


def test_user_cohorts_web_forms_and_service_token_rbac(tmp_path: Path, monkeypatch):
    try:
        import lanxin_auth  # noqa: F401
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
        if sibling.is_dir():
            monkeypatch.syspath_prepend(str(sibling))
        else:
            pytest.skip("lanxin_auth not available in test environment")

    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_coh_auth.sqlite3"
    exp_file = tmp_path / "store_groups_coh_auth.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    conn.close()

    # 1) 验证 LANXIN_GROUPS_TOKEN + X-Lanxin-Token 在 lanxin_auth mode=on 下跨系统免登录鉴权读写
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "on")
    monkeypatch.setenv("LANXIN_GROUPS_TOKEN", "nss-cross-system-token-0123456789")
    app_on = web.create_app(
        db_path=db_file,
        export_path=exp_file,
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://groups.example.com",
            "session_secret": "s" * 40,
        },
    )
    tc_on = app_on.test_client()
    assert tc_on.get("/api/v1/user-cohorts").status_code == 401
    assert tc_on.get("/api/v1/user-cohorts", headers={"X-Lanxin-Token": "wrong-token"}).status_code == 401

    svc_hdr = {"X-Lanxin-Token": "nss-cross-system-token-0123456789"}
    assert tc_on.get("/api/v1/user-cohorts", headers=svc_hdr).status_code == 200
    r_imp = tc_on.post(
        "/api/v1/user-cohorts/default-delivery/import",
        json={"records": [{"vin": "LDP29H00000000001", "delivery_date": "2026-12-10"}]},
        headers=svc_hdr,
    )
    assert r_imp.status_code == 200 and r_imp.get_json()["cohort"]["record_count"] == 1

    # 2) 验证 Web 表单写权限（supervisor/admin 可操作，readonly_admin/user 均 403）
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.delenv("LANXIN_GROUPS_TOKEN", raising=False)
    app_off = web.create_app(db_path=db_file, export_path=exp_file)
    tc_off = app_off.test_client()

    csv_payload = "VIN码,交付日期,标签\nLDP29H00000000001,2026-12-18,测试标签\n".encode("utf-8-sig")
    for ro_role in ("readonly_admin", "store", "user"):
        monkeypatch.setenv("GROUPS_DEV_ROLE", ro_role)
        html_ro = tc_off.get("/cohorts").get_data(as_text=True)
        assert "按实体条件筛选建群" not in html_ro
        assert "上传数据集交叉分析" not in html_ro
        assert tc_off.post("/cohorts/create").status_code == 403
        assert tc_off.post("/cohorts/create-from-base").status_code == 403
        assert tc_off.post("/api/v1/user-cohorts/inspect").status_code == 403
        assert tc_off.post("/api/v1/user-cohorts/preview-filter", json={"entity_type": "person"}).status_code == 403
        assert tc_off.post("/api/v1/user-cohorts", json={"name": "禁止"}).status_code == 403
        assert tc_off.post("/api/v1/user-cohorts/default-delivery/import", json={"records": []}).status_code == 403
        assert tc_off.delete("/api/v1/user-cohorts/default-delivery").status_code == 403

    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    monkeypatch.setenv("GROUPS_DEV_REGIONS", "华中区")
    html_sup = tc_off.get("/cohorts").get_data(as_text=True)
    assert "按实体条件筛选建群" in html_sup
    assert "上传数据集交叉分析" in html_sup
    tok = _extract_csrf(html_sup)
    r_f_create = tc_off.post(
        "/cohorts/create",
        data={
            "_csrf": tok,
            "name": "表单创建分群",
            "custom_file": (io.BytesIO(csv_payload), "form_test.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_f_create.status_code == 200
    assert "表单创建分群" in r_f_create.get_data(as_text=True)
    new_cid = next(c["id"] for c in tc_off.get("/api/v1/user-cohorts").get_json()["cohorts"] if c["name"] == "表单创建分群")

    assert tc_off.post(
        f"/cohorts/{new_cid}/update",
        data={"_csrf": tok, "name": "表单分群已改", "description": "备注"},
    ).status_code == 302
    assert tc_off.post(f"/cohorts/{new_cid}/delete", data={"_csrf": tok}).status_code == 302
    assert tc_off.get(f"/api/v1/user-cohorts/{new_cid}").status_code == 404


def test_user_cohorts_records_compact_utf8_gzip_sparse_filter_and_stable_updated_at(tmp_path: Path, monkeypatch):
    import gzip as _gzip

    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_perf.sqlite3"
    exp_file = tmp_path / "store_groups_perf.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 导入含大量稀疏空列与中文业务列的默认分群记录
    sparse_records = [
        {
            "vin": f"LDP29H000000{idx:05d}",
            "delivery_date": "2026-12-10",
            "series_name": "全新YC-7",
            "store_code": "YC-SH01",
            "store_name": "云驰汽车武汉光谷服务中心",
            "delivery_fields": {
                "交付城市": "武汉市",
                "销售渠道": "直营",
                "大客户类型": "个人客户",
                "空字符串列": "",
                "空值列": None,
                "占位空列": "\\N",
                **{f"稀疏空白列{j}": "" for j in range(40)},
            },
        }
        for idx in range(1, 201)
    ]
    r_imp = tc.post(
        "/api/v1/user-cohorts/default-delivery/import",
        json={"records": sparse_records, "delivery_headers": ["交付城市", "销售渠道", "大客户类型", "空字符串列"]},
    )
    assert r_imp.status_code == 200

    # 1) GET /api/v1/user-cohorts 的 updated_at 在无变更时保持严格稳定
    u1 = {c["id"]: c["updated_at"] for c in tc.get("/api/v1/user-cohorts").get_json()["cohorts"]}
    u2 = {c["id"]: c["updated_at"] for c in tc.get("/api/v1/user-cohorts").get_json()["cohorts"]}
    assert u1 == u2 and u1["default-delivery"]

    # 2) 不带 gzip：UTF-8 直出（无 \uXXXX 转义）、过滤空/None 稀疏列、绝不重复输出 delivery_fields
    r_plain = tc.get("/api/v1/user-cohorts/default-delivery/records")
    assert r_plain.status_code == 200
    assert r_plain.headers.get("Content-Encoding") is None
    raw_text = r_plain.data.decode("utf-8")
    assert "云驰汽车武汉光谷服务中心" in raw_text
    assert "\\u731b\\u58eb" not in raw_text
    parsed_plain = json.loads(raw_text)
    assert parsed_plain["total"] == 200
    rec0 = parsed_plain["records"][0]
    assert "delivery_fields" not in rec0
    assert rec0["custom_fields"] == {"交付城市": "武汉市", "销售渠道": "直营", "大客户类型": "个人客户"}
    assert "空字符串列" not in rec0["custom_fields"]
    assert "空值列" not in rec0["custom_fields"]
    assert "占位空列" not in rec0["custom_fields"]

    # 3) 携带 Accept-Encoding: gzip 返回合法 gzip 压缩流且体积显著缩小，二次请求命中缓存内容一致
    r_gz = tc.get("/api/v1/user-cohorts/default-delivery/records", headers={"Accept-Encoding": "gzip"})
    assert r_gz.status_code == 200
    assert r_gz.headers.get("Content-Encoding") == "gzip"
    assert len(r_gz.data) < len(r_plain.data) * 0.2
    unpacked = json.loads(_gzip.decompress(r_gz.data).decode("utf-8"))
    assert unpacked["total"] == 200
    assert unpacked["records"][0]["custom_fields"] == rec0["custom_fields"]

    r_gz_cached = tc.get("/api/v1/user-cohorts/default-delivery/records", headers={"Accept-Encoding": "gzip"})
    assert r_gz_cached.status_code == 200
    assert r_gz_cached.data == r_gz.data

    # 4) 当数据真正更新后，缓存自动失效并返回最新数据
    r_imp2 = tc.post(
        "/api/v1/user-cohorts/default-delivery/import",
        json={"records": sparse_records[:5], "delivery_headers": ["交付城市", "销售渠道", "大客户类型"]},
    )
    assert r_imp2.status_code == 200
    r_gz_after = tc.get("/api/v1/user-cohorts/default-delivery/records", headers={"Accept-Encoding": "gzip"})
    assert json.loads(_gzip.decompress(r_gz_after.data).decode("utf-8"))["total"] == 5

    # 5) 详情接口同样支持 gzip 与 UTF-8 直出
    r_det_gz = tc.get("/api/v1/user-cohorts/default-delivery", headers={"Accept-Encoding": "gzip"})
    assert r_det_gz.status_code == 200
    assert r_det_gz.headers.get("Content-Encoding") == "gzip"
    det_body = json.loads(_gzip.decompress(r_det_gz.data).decode("utf-8"))
    assert det_body["cohort"]["record_count"] == 5


def test_actor_and_recipient_names_never_expose_phones(tmp_path: Path, monkeypatch):
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_names.sqlite3"
    exp_file = tmp_path / "store_groups_names.json"

    # 1) 构造 store_directory.json 与 casdoor.db 人员目录
    dir_file = tmp_path / "store_directory.json"
    dir_file.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "云驰汽车武汉光谷服务中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800138000", "open_id": "ou_sup_zhang"},
                        "service_managers": [{"name": "李店长", "phone": "13900139000", "open_id": "ou_mgr_li"}],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    casdoor_db = tmp_path / "casdoor.db"
    c = sqlite3.connect(str(casdoor_db))
    c.execute("CREATE TABLE user (name TEXT, display_name TEXT, phone TEXT)")
    c.execute("INSERT INTO user VALUES ('13700137000', '云朵企微管家', '13700137000')")
    c.commit()
    c.close()

    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(dir_file))
    monkeypatch.setenv("LANXIN_CASDOOR_DB_PATH", str(casdoor_db))
    monkeypatch.setenv("GROUPS_ADMIN_PHONES", "13700137000")
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    monkeypatch.setenv("GROUPS_DEV_USER", "13700137000")

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    # 模拟历史审计日志里遗留的手机号操作人（已知目录手机号 + 未知外部手机号）
    with conn:
        db.log_audit(conn, actor="13800138000", actor_role="supervisor", action="assign_group", target_type="group", target_key="wr_pending_city", summary="客户群「拉萨客户群」人工归属")
        db.log_audit(conn, actor="13700137000", actor_role="admin", action="update_segment", target_type="segment", target_key="direct-stores", summary="更新门店分群「直营门店」")
        db.log_audit(conn, actor="13599998888", actor_role="admin", action="sync_all", target_type="system", target_key="full_sync", summary="全量同步")
    conn.close()

    # 2) _load_directory_recipients 对管理员手机号反查真实姓名（云朵企微管家）
    recips = engine._load_directory_recipients()
    admin_recips = [r for r in recips if r["role"] == "admin"]
    assert admin_recips and admin_recips[0]["name"] == "云朵企微管家"

    # 3) 通过 Web API 执行写操作，自动记录解析后的真实姓名（云朵企微管家），而非手机号
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()
    r_seg = tc.post("/api/v1/segments", json={"slug": "name-check", "name": "姓名校验分群", "store_codes": ["YC-SH01"]})
    assert r_seg.status_code == 201

    audit_html = tc.get("/audit").get_data(as_text=True)
    assert "张督导" in audit_html
    assert "云朵企微管家" in audit_html
    assert "13800138000" not in audit_html
    assert "13700137000" not in audit_html
    assert "13599998888" not in audit_html
    assert 'class="ant-page-header-sub"' not in audit_html


def test_export_notifies_downstream_cleaner_with_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_notify.sqlite3"
    exp_file = tmp_path / "store_groups_notify.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )

    captured: list[tuple[str, str, bytes]] = []

    class _FakeResp:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=3.0):
        captured.append((req.full_url, req.get_header("Authorization") or "", req.data or b""))
        return _FakeResp()

    monkeypatch.setattr(export.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setenv("LANXIN_CLEANER_REFRESH_URL", "http://127.0.0.1:5001/api/internal/groups-refresh")
    monkeypatch.setenv("LANXIN_GROUPS_TOKEN", "tok-test-notify")
    monkeypatch.setenv("LANXIN_GROUPS_NOTIFY_CLEANER", "1")

    export.export_payload(conn, exp_file, notify_blocking=True)
    assert len(captured) == 1
    url, auth_hdr, raw_body = captured[0]
    assert url == "http://127.0.0.1:5001/api/internal/groups-refresh"
    assert auth_hdr == "Bearer tok-test-notify"
    assert json.loads(raw_body.decode("utf-8"))["source"] == "lanxin-groups"

    # 显式关闭时不发推送
    captured.clear()
    monkeypatch.setenv("LANXIN_GROUPS_NOTIFY_CLEANER", "0")
    export.export_payload(conn, exp_file, notify_blocking=True)
    assert captured == []
    conn.close()


def test_groups_redirect_and_authoritative_api_for_wechat_mgmt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        import lanxin_auth  # noqa: F401
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
        if sibling.is_dir():
            monkeypatch.syspath_prepend(str(sibling))
        else:
            pytest.skip("lanxin_auth not available in test environment")

    src = _seed_sample_sources(tmp_path)
    db_file = tmp_path / "groups_wechat_api.sqlite3"
    exp_file = tmp_path / "store_groups_wechat_api.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    export.export_payload(conn, exp_file)
    conn.close()

    svc_tok = "wechat-mgmt-groups-service-token-012345"
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "on")
    monkeypatch.setenv("LANXIN_GROUPS_TOKEN", svc_tok)
    monkeypatch.delenv("LANXIN_WECHAT_GROUPS_URL", raising=False)

    app = web.create_app(
        db_path=db_file,
        export_path=exp_file,
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://groups.example.com",
            "session_secret": "s" * 40,
        },
    )
    tc = app.test_client()
    hdr = {"Authorization": f"Bearer {svc_tok}"}

    # 1) GET /groups 302 跳转（本地直连、公网网关 Host/X-Forwarded-Host/X-Forwarded-Prefix、环境变量覆盖），完整透传 query string
    r_local = tc.get("/groups?status=pending&raw_store=abc", headers=hdr)
    assert r_local.status_code == 302
    assert r_local.headers["Location"] == "http://127.0.0.1:5001/group-assignments?status=pending&raw_store=abc"

    r_gw_host = tc.get("/groups?status=pending", headers={**hdr, "Host": "portal.example.invalid"})
    assert r_gw_host.status_code == 302
    assert r_gw_host.headers["Location"] == "https://portal.example.invalid/timeout/group-assignments?status=pending"

    r_gw_xfh = tc.get("/groups?status=pending", headers={**hdr, "X-Forwarded-Host": "portal.example.invalid"})
    assert r_gw_xfh.status_code == 302
    assert r_gw_xfh.headers["Location"] == "https://portal.example.invalid/timeout/group-assignments?status=pending"

    r_gw_pref = tc.get("/groups?status=pending", headers={**hdr, "X-Forwarded-Prefix": "/segments"})
    assert r_gw_pref.status_code == 302
    assert r_gw_pref.headers["Location"] == "https://portal.example.invalid/timeout/group-assignments?status=pending"

    monkeypatch.setenv("LANXIN_WECHAT_GROUPS_URL", "https://custom.example/group-assignments")
    r_env = tc.get("/groups?status=pending", headers=hdr)
    assert r_env.status_code == 302
    assert r_env.headers["Location"] == "https://custom.example/group-assignments?status=pending"
    monkeypatch.delenv("LANXIN_WECHAT_GROUPS_URL", raising=False)

    # 2) GET /api/v1/groups 返回兼容分页字段 + summary / stores / regions
    r_list = tc.get("/api/v1/groups?status=pending", headers=hdr)
    assert r_list.status_code == 200
    body_list = r_list.get_json()
    assert body_list["total"] >= 2
    assert isinstance(body_list["rows"], list)
    assert isinstance(body_list["summary"], dict) and body_list["summary"]["stores_active"] == 4
    assert isinstance(body_list["stores"], list) and len(body_list["stores"]) == 4
    assert body_list["regions"] == list(web.config.STANDARD_REGIONS)

    # 3) 单条指派 POST /api/v1/groups/<rid>/assign：Bearer LANXIN_GROUPS_TOKEN 放行、记录真实中文 actor 并同步导出
    r_one = tc.post(
        "/api/v1/groups/wr_pending_city/assign",
        json={"target_code": "MSCSCS010", "status": "assigned", "actor": "云朵企微管家", "actor_role": "admin"},
        headers=hdr,
    )
    assert r_one.status_code == 200 and r_one.get_json()["ok"] is True

    # 4) 批量指派 POST /api/v1/groups/batch-assign：正常批量写库、记录真实中文 actor 并同步导出
    r_batch = tc.post(
        "/api/v1/groups/batch-assign",
        json={
            "room_ids": ["wr_pending_city", "wr_fleet_chat"],
            "target_code": "YC-SH01",
            "status": "assigned",
            "note": "企业微信管理批量指派",
            "actor": "张督导",
            "actor_role": "supervisor",
        },
        headers=hdr,
    )
    assert r_batch.status_code == 200
    assert r_batch.get_json() == {"ok": True, "updated": 2}

    exported = json.loads(exp_file.read_text(encoding="utf-8"))
    assert exported["group_assignments"]["wr_pending_city"]["target_code"] == "YC-SH01"
    assert exported["group_assignments"]["wr_fleet_chat"]["target_code"] == "YC-SH01"

    # 5) 门店关联更新后，store_mappings 与 stores[].aliases 同步写入 store_groups.json
    r_map = tc.post(
        "/api/v1/mappings",
        json={"raw_name": "云驰汽车拉萨体验中心", "target_code": "MSCSCS010", "status": "mapped"},
        headers=hdr,
    )
    assert r_map.status_code == 200
    exported2 = json.loads(exp_file.read_text(encoding="utf-8"))
    assert exported2["store_mappings"]["云驰汽车拉萨体验中心"]["target_code"] == "MSCSCS010"
    cd_store = next(s for s in exported2["stores"] if s["code"] == "MSCSCS010")
    assert "云驰汽车拉萨体验中心" in cd_store["aliases"]

    # 6) 审计日志记录的均为真实中文姓名（云朵企微管家 / 张督导），而非服务账号名
    conn_chk = db.connect(db_file)
    try:
        audits = ops.list_audit(conn_chk, limit=10)
    finally:
        conn_chk.close()
    actors = [a["actor_display"] for a in audits]
    assert "云朵企微管家" in actors
    assert "张督导" in actors
    assert any(a["action"] == "batch_assign_groups" and a["actor_display"] == "张督导" for a in audits)


def _build_dms_three_tables(out_dir: Path) -> dict[str, Path]:
    import openpyxl

    out_dir.mkdir(parents=True, exist_ok=True)
    vf_path = out_dir / "owner_vehicle_files_latest.xlsx"
    ci_path = out_dir / "owner_customer_info_latest.xlsx"
    rel_path = out_dir / "owner_customer_vehicles_latest.xlsx"

    wb_vf = openpyxl.Workbook()
    ws_vf = wb_vf.active
    ws_vf.title = "车辆档案查询导出"
    ws_vf.append([
        "VIN", "车系", "售后车系", "车型", "基础车型名称", "车牌号",
        "车身颜色", "交付日期", "生产日期", "VIP属性", "VIP等级", "交付门店",
    ])
    # 1) 个人车主兼用车人（已交付 + S级VIP + 武汉光谷）
    ws_vf.append(["LDP29H00000010001", "全新YC-7", "YC-7", "360KM 四驱Ultra", "2026款PHEV Ultra", "鄂AF10001", "YAA0B3G", "2026-12-10 00:00:00.0", "2026-11-01", "战略合作伙伴", "S", "云驰汽车武汉光谷服务中心"])
    # 2) 人车分离（企业车主 + 个人用车人 + 异常标签 Beta车 + 慈溪展厅经门店关联到宁波海曙）
    ws_vf.append(["LDP29H00000010002", "YC-9", "YC-9", "增程版", "2024款增程版", "浙BD10002", "WBB0C1A", "2026-12-12 00:00:00.0", "2026-10-15", "核心供应商", "A", "云驰宁波慈溪展厅"])
    # 3) 复购多车车主（2台车）
    ws_vf.append(["LDP29H00000010003", "YC-7", "YC-7", "Pro", "2026款Pro", "川AD10003", "YAA0B3G", "2026-12-01 00:00:00.0", "2026-10-20", "", "", "云驰汽车成都机场路用户中心"])
    ws_vf.append(["LDP29H00000010004", "YC-X5", "YC-X5", "Max", "2026款Max", "川AD10004", "KCC0D2B", "2026-12-18 00:00:00.0", "2026-11-20", "", "B", "云驰汽车成都机场路用户中心"])
    # 4) 试驾车 + 质检车（非客户车辆隔离）
    ws_vf.append(["LDP29H00000010005", "YC-7", "YC-7", "试驾版", "2026款试驾版", "鄂AF10005", "YAA0B3G", "2026-11-05 00:00:00.0", "2026-10-01", "", "", "云驰汽车武汉龙阳用户中心"])
    ws_vf.append(["LDP29H00000010006", "YC-9", "YC-9", "质检车", "2024款质检", "", "WBB0C1A", "", "2026-09-01", "", "", "工厂自提虚拟店"])
    # 5) 5 台集团大客户车队
    for i in range(5):
        ws_vf.append([f"LDP29H0000002000{i}", "YC-7", "YC-7", "标准版", "2026款标准版", f"鄂AF2000{i}", "YAA0B3G", f"2026-12-0{i + 1} 00:00:00.0", "2026-10-10", "", "", "云驰汽车武汉光谷服务中心"])
    # 6) 无客户库存车（未交付）
    ws_vf.append(["LDP29H00000099999", "YC-X5", "YC-X5", "Ultra", "2026款Ultra", "", "KCC0D2B", "", "2026-12-25", "", "", "云驰汽车武汉光谷服务中心"])
    wb_vf.save(str(vf_path))

    wb_ci = openpyxl.Workbook()
    ws_ci = wb_ci.active
    ws_ci.title = "客户档案"
    ws_ci.append(["客户编号", "客户姓名", "联系电话", "客户类型", "性别", "客户属性", "证件类型", "客户地址"])
    # 含重复导出行（首行缺性别，次行补齐）与含详细街道门牌的地址（需清洗为仅省市）
    ws_ci.append(["DMS_CUST_01", "张明远", "138****8001", "个人", "", "云驰客户", "身份证", "湖北省武汉市洪山区光谷大道888号3栋201室"])
    ws_ci.append(["DMS_CUST_01", "张明远", "138****8001", "个人", "男", "云驰客户", "身份证", "湖北省武汉市洪山区光谷大道888号3栋201室"])
    ws_ci.append(["DMS_CORP_02", "宁波海曙商贸有限公司", "139****8002", "企业", "", "云驰客户", "企业信用代码", "浙江省宁波市海曙区中山西路100号"])
    ws_ci.append(["DMS_DRV_02", "李晓华", "137****8002", "个人", "女", "云驰客户", "身份证", "浙江省宁波市"])
    ws_ci.append(["DMS_UNLINKED_99", "赵无车", "136****8099", "个人", "男", "云驰客户", "护照", "北京市朝阳区建国路99号"])
    wb_ci.save(str(ci_path))

    wb_rel = openpyxl.Workbook()
    ws_rel = wb_rel.active
    ws_rel.title = "客户车辆关系"
    ws_rel.append([
        "VIN", "车辆品牌", "售后车系", "车系名称", "车型名称", "销售车型", "车牌号",
        "用车人ID", "用车人姓名", "用车人电话", "所属门店编码", "所属门店名称",
        "交付门店编码", "交付门店名称", "车主姓名/企业名称", "车主电话", "车主ID",
        "数据类型", "VIP属性", "VIP等级", "异常车辆标签", "创建时间",
    ])
    ws_rel.append(["LDP29H00000010001", "云驰", "YC-7", "全新YC-7", "360KM 四驱Ultra", "YC-7 四驱Ultra", "鄂AF10001", "DMS_CUST_01", "张明远", "138****8001", "YC-SH01", "云驰汽车武汉光谷服务中心", "YC-SH01", "云驰汽车武汉光谷服务中心", "张明远", "13800138002", "DMS_CUST_01", "客户", "战略合作伙伴", "S", "", "2026-12-10"])
    ws_rel.append(["LDP29H00000010002", "云驰", "YC-9", "YC-9", "增程版", "YC-9 增程版", "浙BD10002", "DMS_DRV_02", "李晓华", "137****8002", "MSCZJS_OLD", "云驰宁波慈溪展厅", "MSCZJS_OLD", "云驰宁波慈溪展厅", "宁波海曙商贸有限公司", "13900139002", "DMS_CORP_02", "客户", "核心供应商", "A", "Beta车", "2026-12-12"])
    ws_rel.append(["LDP29H00000010003", "云驰", "YC-7", "YC-7", "Pro", "YC-7 Pro", "川AD10003", "DMS_MULTI_03", "王复购", "135****8003", "MSCSCS010", "云驰汽车成都机场路用户中心", "MSCSCS010", "云驰汽车成都机场路用户中心", "王复购", "13500135003", "DMS_MULTI_03", "客户", "", "", "", "2026-12-01"])
    ws_rel.append(["LDP29H00000010004", "云驰", "YC-X5", "YC-X5", "Max", "YC-X5 Max", "川AD10004", "DMS_MULTI_03", "王复购", "135****8003", "MSCSCS010", "云驰汽车成都机场路用户中心", "MSCSCS010", "云驰汽车成都机场路用户中心", "王复购", "13500135003", "DMS_MULTI_03", "客户", "", "B", "", "2026-12-18"])
    ws_rel.append(["LDP29H00000010005", "云驰", "YC-7", "YC-7", "试驾版", "YC-7 试驾", "鄂AF10005", "DMS_TD_05", "试驾专员", "136****8005", "MSCHUB009", "云驰汽车武汉龙阳用户中心", "MSCHUB009", "云驰汽车武汉龙阳用户中心", "武汉龙阳体验中心", "13600136005", "DMS_TD_05", "试驾车", "", "", "", "2026-11-05"])
    ws_rel.append(["LDP29H00000010006", "云驰", "YC-9", "YC-9", "质检车", "", "", "", "", "", "MSXN001", "工厂自提虚拟店", "MSXN001", "工厂自提虚拟店", "", "", "", "质检", "", "", "全损车", "2026-09-01"])
    for i in range(5):
        ws_rel.append([f"LDP29H0000002000{i}", "云驰", "YC-7", "YC-7", "标准版", "YC-7 标准版", f"鄂AF2000{i}", "DMS_FLEET_04", "某集团物流有限公司", "139****9999", "YC-SH01", "云驰汽车武汉光谷服务中心", "YC-SH01", "云驰汽车武汉光谷服务中心", "某集团物流有限公司", "13900139999", "DMS_FLEET_04", "客户", "", "", "", f"2026-12-0{i + 1}"])
    ws_rel.append(["LDP29H00000099999", "云驰", "YC-X5", "YC-X5", "Ultra", "YC-X5 Ultra", "", "", "", "", "", "", "YC-SH01", "云驰汽车武汉光谷服务中心", "", "", "", "", "", "", "", "2026-12-25"])
    wb_rel.save(str(rel_path))

    return {"vehicle_files": vf_path, "customer_info": ci_path, "customer_vehicles": rel_path}


def test_dms_three_table_full_reset_schema_detail_export_and_webhook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        import lanxin_auth  # noqa: F401
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
        if sibling.is_dir():
            monkeypatch.syspath_prepend(str(sibling))
        else:
            pytest.skip("lanxin_auth not available in test environment")

    src = _seed_sample_sources(tmp_path)
    dms_files = _build_dms_three_tables(tmp_path / "dms_3tables")

    db_file = tmp_path / "groups_dms3.sqlite3"
    exp_file = tmp_path / "store_groups_dms3.json"

    # 1) 先用旧版历史 CSV 灌入脏数据（模拟生产旧库残留）
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicles_csv_path=src["vehicles_csv"],
        users_csv_path=src["users_csv"],
    )
    assert conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE owner_id='14411500000001'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM vehicle_attribution WHERE vin='LDP29H00000000001'").fetchone()[0] == 1
    conn.close()

    # 2) 配置 LANXIN_GROUPS_TOKEN 在 lanxin_auth mode=on 下通过 POST /api/v1/owners/sync-from-dms 触发全量重刷
    monkeypatch.setenv("LANXIN_CONTACTS_DB_PATH", str(src["contacts"]))
    monkeypatch.setenv("LANXIN_REPORTDB_PATH", str(src["reportdb"]))
    monkeypatch.setenv("LANXIN_SCRM_CACHE_DB_PATH", str(src["scrm_cache"]))
    monkeypatch.setenv("LANXIN_TIMEOUT_DB_PATH", str(src["timeout"]))
    # 故意保留旧 CSV 环境变量，验证全量重刷严格跳过旧 CSV！
    monkeypatch.setenv("LANXIN_OWNER_VEHICLES_CSV", str(src["vehicles_csv"]))
    monkeypatch.setenv("LANXIN_OWNER_USERS_CSV", str(src["users_csv"]))
    svc_tok = "dms-weekly-owners-sync-token-0123456789"
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "on")
    monkeypatch.setenv("LANXIN_GROUPS_TOKEN", svc_tok)

    app_on = web.create_app(
        db_path=db_file,
        export_path=exp_file,
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://groups.example.com",
            "session_secret": "s" * 40,
            "service_tokens": {
                "tok_ro_0123456789abcdef012": ("carol", "readonly_admin"),
                "tok_usr_0123456789abcdef01": ("dave", "user"),
            },
        },
    )
    tc_on = app_on.test_client()

    # 未认证 -> 401；只读角色/普通用户 -> 403
    assert tc_on.post("/api/v1/owners/sync-from-dms", json={}).status_code == 401
    assert tc_on.post("/api/v1/owners/sync-from-dms", json={}, headers={"Authorization": "Bearer tok_ro_0123456789abcdef012"}).status_code == 403
    assert tc_on.post("/api/v1/owners/sync-from-dms", json={}, headers={"Authorization": "Bearer tok_usr_0123456789abcdef01"}).status_code == 403

    # 合法 LANXIN_GROUPS_TOKEN -> 200 全量重刷
    r_sync = tc_on.post(
        "/api/v1/owners/sync-from-dms",
        json={
            "source": "dms_weekly_cron",
            "reset": True,
            "files": {
                "vehicle_files": str(dms_files["vehicle_files"]),
                "customer_info": str(dms_files["customer_info"]),
                "customer_vehicles": str(dms_files["customer_vehicles"]),
            },
        },
        headers={"Authorization": f"Bearer {svc_tok}"},
    )
    assert r_sync.status_code == 200
    sync_body = r_sync.get_json()
    assert sync_body["ok"] is True
    assert sync_body["reset"] is True
    assert sync_body["files_used"] == {"vehicle_files": True, "customer_info": True, "customer_vehicles": True}

    # 3) 验证旧 CSV 脏数据已彻底清除，且新三表全字段精确落库
    conn2 = db.connect(db_file)
    try:
        assert conn2.execute("SELECT COUNT(*) FROM owner_profiles WHERE owner_id='14411500000001'").fetchone()[0] == 0
        assert conn2.execute("SELECT COUNT(*) FROM vehicle_attribution WHERE vin='LDP29H00000000001'").fetchone()[0] == 0

        # 车辆总数 = 12 台（含 1 台库存无客户车、1 台试驾车、1 台质检车、5 台大客户车）
        assert conn2.execute("SELECT COUNT(*) FROM vehicle_attribution").fetchone()[0] == 12
        # 车主总数 = 7 人（CUST_01, CORP_02, DRV_02, MULTI_03, FLEET_04, TD_05, UNLINKED_99）
        assert conn2.execute("SELECT COUNT(*) FROM owner_profiles").fetchone()[0] == 7

        # 人车分离双边关系均写入 owner_vehicles
        ov_rows = {
            (r["owner_id"], r["vin"]): r["role"]
            for r in conn2.execute("SELECT owner_id, vin, role FROM owner_vehicles")
        }
        assert ov_rows[("DMS_CUST_01", "LDP29H00000010001")] == "owner_user"
        assert ov_rows[("DMS_CORP_02", "LDP29H00000010002")] == "owner"
        assert ov_rows[("DMS_DRV_02", "LDP29H00000010002")] == "user"

        # 慈溪旧展厅经标准同城规则自动关联至宁波海曙（MSCZJS005 / 华东区）
        v2 = conn2.execute("SELECT target_code, abnormal_tag, body_color, production_date, delivery_date FROM vehicle_attribution WHERE vin='LDP29H00000010002'").fetchone()
        assert v2["target_code"] == "MSCZJS005"
        assert v2["abnormal_tag"] == "Beta车"
        assert v2["body_color"] == "WBB0C1A"
        assert v2["production_date"] == "2026-10-15"
        assert v2["delivery_date"] == "2026-12-12"

        # 车主档案全部核心信息原样未脱敏入库（完整姓名、完整 11 位手机号、完整客户地址，同时保留省市与 phone_hash）
        p1 = conn2.execute("SELECT * FROM owner_profiles WHERE owner_id='DMS_CUST_01'").fetchone()
        assert p1["customer_name"] == "张明远"
        assert p1["phone"] == "13800138002"
        assert p1["address"] == "湖北省武汉市洪山区光谷大道888号3栋201室"
        assert p1["customer_type"] == "个人"
        assert p1["gender"] == "男"  # 重复行合并补齐
        assert p1["id_type"] == "身份证"
        assert p1["city_region"] == "湖北省武汉市"
        # 13800138002 命中 scrm_cache -> 已关联企微 + 关联服务群
        assert p1["ewid_source"] == "phone_match"
        assert p1["linked_group_count"] >= 1

        p_corp = conn2.execute("SELECT * FROM owner_profiles WHERE owner_id='DMS_CORP_02'").fetchone()
        assert p_corp["customer_name"] == "宁波海曙商贸有限公司"
        assert p_corp["phone"] == "13900139002"
        assert p_corp["address"] == "浙江省宁波市海曙区中山西路100号"

        p_fleet = conn2.execute("SELECT * FROM owner_profiles WHERE owner_id='DMS_FLEET_04'").fetchone()
        assert p_fleet["owner_type"] == "fleet"
        assert p_fleet["customer_type"] == "企业"  # 未在客户信息表中，按企业关键词与大客户自动推断
        assert p_fleet["customer_name"] == "某集团物流有限公司"
        assert p_fleet["phone"] == "13900139999"

        # 仅存在于客户信息表的客户，DMS 原表若自带 * 则原样保留 DMS 原值，绝不做二次打码，完整地址原样入库
        p_unlinked = conn2.execute("SELECT * FROM owner_profiles WHERE owner_id='DMS_UNLINKED_99'").fetchone()
        assert p_unlinked["owner_type"] == "unlinked"
        assert p_unlinked["customer_name"] == "赵无车"
        assert p_unlinked["phone"] == "136****8099"
        assert p_unlinked["address"] == "北京市朝阳区建国路99号"
        assert p_unlinked["city_region"] == "北京市"

        # 车辆档案表同样完整保存未脱敏车主/用车人姓名与电话
        v1 = conn2.execute("SELECT owner_name, user_name, owner_phone, user_phone FROM vehicle_attribution WHERE vin='LDP29H00000010001'").fetchone()
        assert v1["owner_name"] == "张明远"
        assert v1["user_name"] == "张明远"
        assert v1["owner_phone"] == "13800138002"
    finally:
        conn2.close()

    # 4) 验证 /api/v1/owners 多维筛选（含按完整姓名/手机号/详细地址检索）、/api/v1/owners/<id> 完整未脱敏档案与 CSV 导出
    hdr = {"Authorization": f"Bearer {svc_tok}"}
    r_corp = tc_on.get("/api/v1/owners?customer_type=企业", headers=hdr)
    assert r_corp.status_code == 200
    corp_ids = {r["owner_id"] for r in r_corp.get_json()["rows"]}
    assert {"DMS_CORP_02", "DMS_FLEET_04", "DMS_TD_05"} <= corp_ids

    r_role_owner = tc_on.get("/api/v1/owners?role=owner", headers=hdr)
    assert r_role_owner.status_code == 200
    assert [r["owner_id"] for r in r_role_owner.get_json()["rows"]] == ["DMS_CORP_02"]

    r_role_user = tc_on.get("/api/v1/owners?role=user", headers=hdr)
    assert r_role_user.status_code == 200
    assert [r["owner_id"] for r in r_role_user.get_json()["rows"]] == ["DMS_DRV_02"]

    # 按车牌/完整姓名/完整手机号/详细地址检索
    r_q_plate = tc_on.get("/api/v1/owners?q=浙BD10002", headers=hdr)
    assert r_q_plate.status_code == 200
    assert {r["owner_id"] for r in r_q_plate.get_json()["rows"]} == {"DMS_CORP_02", "DMS_DRV_02"}
    assert [r["owner_id"] for r in tc_on.get("/api/v1/owners?q=13800138002", headers=hdr).get_json()["rows"]] == ["DMS_CUST_01"]
    assert [r["owner_id"] for r in tc_on.get("/api/v1/owners?q=光谷大道888", headers=hdr).get_json()["rows"]] == ["DMS_CUST_01"]
    assert [r["owner_id"] for r in tc_on.get("/api/v1/owners?q=宁波海曙商贸", headers=hdr).get_json()["rows"]] == ["DMS_CORP_02"]

    # 详情 API：手机号脱敏，姓名/地址/车牌/VIN 保持完整不脱敏，且不暴露 room_id
    r_det = tc_on.get("/api/v1/owners/DMS_CUST_01", headers=hdr)
    assert r_det.status_code == 200
    det_txt = r_det.get_data(as_text=True)
    assert "13800138002" not in det_txt
    det = r_det.get_json()["owner"]
    assert det["owner_id"] == "DMS_CUST_01"
    assert det["customer_name"] == "张明远"
    assert det["phone"] == "138****8002"
    assert det["phone_masked"] == "138****8002"
    assert det["address"] == "湖北省武汉市洪山区光谷大道888号3栋201室"
    assert det["city_region"] == "湖北省武汉市"
    assert det["gender"] == "男"
    assert len(det["vehicles"]) == 1
    v_det = det["vehicles"][0]
    assert v_det["vin"] == "LDP29H00000010001"
    assert v_det["plate"] == "鄂AF10001"
    assert v_det["owner_name"] == "张明远"
    assert v_det["owner_phone"] == "138****8002"
    assert v_det["user_name"] == "张明远"
    assert v_det["body_color"] == "YAA0B3G"
    assert v_det["base_model"] == "2026款PHEV Ultra"
    assert v_det["sale_model"] == "YC-7 四驱Ultra"
    assert v_det["production_date"] == "2026-11-01"
    assert v_det["delivery_date"] == "2026-12-10"
    assert v_det["role_label"] == "车主兼用车人"
    assert len(det["linked_groups"]) >= 1
    assert "room_id" not in det["linked_groups"][0]
    assert "wr_phone_match" not in det_txt

    assert tc_on.get("/api/v1/owners/NO_SUCH_OWNER", headers=hdr).status_code == 404

    # CSV 导出：UTF-8 BOM、手机号脱敏、姓名/地址/车牌/VIN 完整保留，零「脱敏/未脱敏」自白文案
    r_csv = tc_on.get("/owners/export.csv?customer_type=个人", headers=hdr)
    assert r_csv.status_code == 200
    csv_txt = r_csv.data.decode("utf-8-sig")
    assert "客户编号,客户姓名,联系电话,客户地址,所在省市" in csv_txt
    assert "DMS_CUST_01" in csv_txt
    assert "张明远" in csv_txt
    assert "138****8002" in csv_txt
    assert "13800138002" not in csv_txt
    assert "湖北省武汉市洪山区光谷大道888号3栋201室" in csv_txt
    assert "鄂AF10001" in csv_txt
    assert "LDP29H00000010001" in csv_txt
    assert "DMS_CORP_02" not in csv_txt
    assert "脱敏" not in csv_txt

    # /owners 页面渲染 + /owners/upload 三表上传 + /owners/sync-dms 表单
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    monkeypatch.setenv("LANXIN_DMS_DATA_DIR", str(tmp_path / "dms_3tables"))
    app_off = web.create_app(db_path=db_file, export_path=exp_file)
    tc_off = app_off.test_client()
    own_html = tc_off.get("/owners").get_data(as_text=True)
    assert "专属档案" in own_html
    assert 'href="/owners/DMS_CUST_01"' in own_html
    assert 'href="/vehicles/LDP29H00000010001"' in own_html
    assert "同步 DMS" not in own_html
    assert "导出明细" in own_html
    assert "张明远" in own_html
    assert "138****8002" in own_html
    assert "13800138002" not in own_html
    assert "湖北省武汉市洪山区光谷大道888号3栋201室" in own_html
    assert "宁波海曙商贸有限公司" in own_html
    for forbidden in ("已脱敏", "未脱敏", "脱敏版", "已授权完整视图", "QT_USERID", "room_id"):
        assert forbidden not in own_html

    tok = _extract_csrf(own_html)
    r_form_sync = tc_off.post("/owners/sync-dms", data={"_csrf": tok})
    assert r_form_sync.status_code == 403

    r_form_up = tc_off.post(
        "/owners/upload",
        data={
            "_csrf": tok,
            "vehicle_files_xlsx": (io.BytesIO(dms_files["vehicle_files"].read_bytes()), "车辆档案.xlsx"),
            "customer_info_xlsx": (io.BytesIO(dms_files["customer_info"].read_bytes()), "客户信息.xlsx"),
            "relations_xlsx": (io.BytesIO(dms_files["customer_vehicles"].read_bytes()), "客户车辆关系.xlsx"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_form_up.status_code == 200
    assert "车辆档案表" in r_form_up.get_data(as_text=True)


def test_idempotent_v4_to_v5_sqlite_schema_migration(tmp_path: Path) -> None:
    """验证生产既有 v4 SQLite 库打开时幂等无损升级至 v5，自动补齐三表字段与 owner_vehicles 关系表。"""
    legacy_db = tmp_path / "legacy_v4.sqlite3"
    raw = sqlite3.connect(str(legacy_db))
    raw.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '4');
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
            province TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            seq INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE owner_profiles (
            owner_id TEXT PRIMARY KEY, name_masked TEXT NOT NULL DEFAULT '',
            phone_masked TEXT NOT NULL DEFAULT '', phone_hash TEXT NOT NULL DEFAULT '',
            csv_ewid TEXT NOT NULL DEFAULT '', external_userids_json TEXT NOT NULL DEFAULT '[]',
            ewid_source TEXT NOT NULL DEFAULT 'none', in_user_csv INTEGER NOT NULL DEFAULT 0,
            vehicle_count INTEGER NOT NULL DEFAULT 0, owner_type TEXT NOT NULL DEFAULT 'personal',
            vip_level TEXT NOT NULL DEFAULT '', vip_attr TEXT NOT NULL DEFAULT '',
            series_json TEXT NOT NULL DEFAULT '[]', channels_json TEXT NOT NULL DEFAULT '[]',
            primary_store_code TEXT, primary_store_name TEXT NOT NULL DEFAULT '',
            primary_region TEXT NOT NULL DEFAULT '', linked_group_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE vehicle_attribution (
            vin TEXT PRIMARY KEY, plate TEXT NOT NULL DEFAULT '',
            user_phone_hash TEXT NOT NULL DEFAULT '', owner_phone_hash TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
            sales_channel TEXT NOT NULL DEFAULT '', own_store_code TEXT NOT NULL DEFAULT '',
            delivery_store_code TEXT NOT NULL DEFAULT '', data_type TEXT NOT NULL DEFAULT '',
            vip_level TEXT NOT NULL DEFAULT '', vip_attr TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '', target_code TEXT,
            source TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO owner_profiles(owner_id, name_masked) VALUES ('OLD_1', '张*');
        """
    )
    raw.commit()
    raw.close()

    conn = db.connect(legacy_db)
    try:
        assert db.get_meta(conn, "schema_version") == db.SCHEMA_VERSION
        op_cols = {r[1] for r in conn.execute("PRAGMA table_info(owner_profiles)")}
        va_cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_attribution)")}
        uc_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohorts)")}
        ucr_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohort_records)")}
        assert {"customer_name", "phone", "address", "customer_type", "gender", "customer_attr", "id_type", "city_region", "relation_roles_json", "linked_groups_json"} <= op_cols
        assert {"owner_name", "user_name", "owner_phone", "user_phone", "brand", "aftersales_series", "base_model", "sale_model", "body_color", "production_date", "abnormal_tag"} <= va_cols
        assert {"entity_type", "cohort_mode", "filter_rules_json"} <= uc_cols
        assert {"owner_id", "customer_name"} <= ucr_cols
        ucr_idx = {r[1] for r in conn.execute("PRAGMA index_list(user_cohort_records)")}
        assert "idx_ucr_cohort_owner" in ucr_idx
        ov_tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='owner_vehicles'").fetchone()
        assert ov_tbl is not None
        assert conn.execute("SELECT customer_name FROM owner_profiles WHERE owner_id='OLD_1'").fetchone()[0] == "张*"
    finally:
        conn.close()


def test_nginx_sub_filter_no_double_prefix_phone_guard_and_owner_default_sort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回归校验：
    1) 模拟网关 Nginx sub_filter 重写后，/owners 与 /cohorts 等页面绝不出现 /segments/segments/ 双前缀；
    2) normalize_phone 严格过滤含 * 脱敏串与已知占位假号；人车分离时车主电话哈希不串给独立用车人；
    3) /api/v1/owners 默认按 latest_delivery_date DESC, vehicle_count DESC 排序。
    """
    # 1) 手机号严格校验：拒绝含 * 脱敏号与占位假号
    for invalid_phone in (
        "999****9999",
        "138****8001",
        "188****8888",
        "13800138000",
        "18888888888",
        "19999999999",
        "13900000000",
        "12345678901",
        "12345",
    ):
        assert owners.normalize_phone(invalid_phone) == "", f"should reject {invalid_phone}"
        assert owners.hash_phone(invalid_phone) == ""
    assert owners.normalize_phone("13800138002") == "13800138002"
    assert owners.hash_phone("13800138002") != ""

    # 2) 用三表数据验证人车分离不串号 + 默认按最近交付日期倒序排序
    src = _seed_sample_sources(tmp_path)
    dms_files = _build_dms_three_tables(tmp_path / "dms_subfilter")
    db_file = tmp_path / "groups_sf.sqlite3"
    exp_file = tmp_path / "store_groups_sf.json"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    # 人车分离车 LDP29H00000010002：车主 DMS_CORP_02 有明文电话 13900139002，用车人 DMS_DRV_02 仅有脱敏电话 -> user_phone_hash 必须为空，绝不串号！
    v_split = conn.execute(
        "SELECT owner_phone_hash, user_phone_hash FROM vehicle_attribution WHERE vin='LDP29H00000010002'"
    ).fetchone()
    assert v_split["owner_phone_hash"] != ""
    assert v_split["user_phone_hash"] == ""
    drv = conn.execute(
        "SELECT phone_hash, ewid_source FROM owner_profiles WHERE owner_id='DMS_DRV_02'"
    ).fetchone()
    assert drv["phone_hash"] == ""
    assert drv["ewid_source"] == "none"
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 3) 默认排序：最新交付日期 2026-12-18 (DMS_MULTI_03) 排在第一位，而非高群数账号
    r_owners = tc.get("/api/v1/owners")
    assert r_owners.status_code == 200
    rows = r_owners.get_json()["rows"]
    assert rows[0]["owner_id"] == "DMS_MULTI_03"
    assert rows[0]["latest_delivery_date"] == "2026-12-18"
    # 交付日期非递增排序校验
    dates = [r["latest_delivery_date"] for r in rows]
    assert dates == sorted(dates, reverse=True)

    # 4) 模拟生产网关 Nginx sub_filter 全部规则，校验渲染页面零 /segments/segments/ 双前缀
    def _apply_nginx_sub_filter(html: str) -> str:
        rules = [
            ('href="/', 'href="/segments/'),
            ('src="/', 'src="/segments/'),
            ('srcset="/', 'srcset="/segments/'),
            ('action="/', 'action="/segments/'),
            ('data-ds-back="/', 'data-ds-back="/segments/'),
            ("href='/", "href='/segments/"),
            ("src='/", "src='/segments/"),
            ("srcset='/", "srcset='/segments/"),
            ("action='/", "action='/segments/"),
            ('"/api/', '"/segments/api/'),
            ("'/api/", "'/segments/api/"),
        ]
        out = html
        for old, new in rules:
            out = out.replace(old, new)
        return out

    own_html = tc.get("/owners").get_data(as_text=True)
    assert 'href="/owners/DMS_CUST_01"' in own_html
    assert "appBase() + '/api/" not in own_html
    own_rewritten = _apply_nginx_sub_filter(own_html)
    assert 'href="/segments/owners/DMS_CUST_01"' in own_rewritten
    assert "/segments/segments/" not in own_rewritten

    coh_html = tc.get("/cohorts").get_data(as_text=True)
    assert "fetch('/api/v1/user-cohorts/inspect'" in coh_html
    assert "fetch('/api/v1/user-cohorts/preview-filter'" in coh_html
    assert "appBase() + '/api/" not in coh_html
    coh_rewritten = _apply_nginx_sub_filter(coh_html)
    assert "fetch('/segments/api/v1/user-cohorts/inspect'" in coh_rewritten
    assert "fetch('/segments/api/v1/user-cohorts/preview-filter'" in coh_rewritten
    assert "/segments/segments/" not in coh_rewritten

    for route in ("/", "/stores", "/stores/YC-SH01", "/mappings", "/cohorts?entity_type=store", "/vehicles", "/owners/DMS_CUST_01", "/vehicles/LDP29H00000010001", "/audit"):
        rw = _apply_nginx_sub_filter(tc.get(route).get_data(as_text=True))
        assert "/segments/segments/api/" not in rw
        assert "/segments/segments/stores/" not in rw


def test_vehicles_base_table_and_dedicated_owner_vehicle_profile_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证车辆档案底表（/vehicles + CSV + API）、车主专属页（/owners/<id> + /owners/by-vin/<vin>）与车辆专属页（/vehicles/<vin>）。"""
    src = _seed_sample_sources(tmp_path)
    dms_files = _build_dms_three_tables(tmp_path / "dms_profiles")
    db_file = tmp_path / "groups_profiles.sqlite3"
    exp_file = tmp_path / "store_groups_profiles.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 1) 车辆实体页 /vehicles（KPI、三实体切换器、多维筛选、VIN/车主/门店直链）
    v_html = tc.get("/vehicles").get_data(as_text=True)
    assert "车 · 车辆实体" in v_html
    assert "人 · 车主实体" in v_html
    assert "店 · 门店实体" in v_html
    assert "分群管理" in v_html
    assert "实体管理" in v_html
    assert 'href="/vehicles/LDP29H00000010001"' in v_html
    assert 'href="/owners/DMS_CUST_01"' in v_html
    assert 'href="/owners/DMS_CORP_02"' in v_html
    assert 'href="/owners/DMS_DRV_02"' in v_html
    assert "" not in v_html and "" not in v_html
    assert 'class="ant-page-header-sub"' not in v_html

    # 2) /api/v1/vehicles 多维筛选 + CSV 导出
    r_vapi = tc.get("/api/v1/vehicles?region=华东区&vip_level=A&delivered=1")
    assert r_vapi.status_code == 200
    vbody = r_vapi.get_json()
    assert vbody["total"] == 1
    assert vbody["rows"][0]["vin"] == "LDP29H00000010002"
    assert vbody["rows"][0]["owner_name"] == "宁波海曙商贸有限公司"
    assert vbody["rows"][0]["user_name"] == "李晓华"
    assert vbody["stats"]["total"] == 12
    assert vbody["stats"]["test_drive"] == 2
    assert vbody["stats"]["unassigned"] == 2

    r_vcsv = tc.get("/vehicles/export.csv?region=华东区")
    assert r_vcsv.status_code == 200
    vcsv = r_vcsv.data.decode("utf-8-sig")
    assert "VIN,车牌号,车辆品牌,售后车系" in vcsv
    assert "LDP29H00000010002" in vcsv
    assert "宁波海曙商贸有限公司" in vcsv
    assert "李晓华" in vcsv
    assert "脱敏" not in vcsv

    # 3) 车辆专属页 /vehicles/<vin>（已知车 + 人车分离 + 服务群直链无裸 wr... + 未知车 HTTP 200 干净壳页）
    vd_html = tc.get("/vehicles/LDP29H00000010002").get_data(as_text=True)
    assert "LDP29H00000010002" in vd_html
    assert "宁波海曙商贸有限公司" in vd_html
    assert "李晓华" in vd_html
    assert 'href="/owners/DMS_CORP_02"' in vd_html
    assert 'href="/owners/DMS_DRV_02"' in vd_html
    assert "Beta车" in vd_html
    assert "/cohorts?entity_type=vehicle&amp;cohort_id=base-vehicle-files" in vd_html

    vd_gw = tc.get("/vehicles/LDP29H00000010001", headers={"X-Forwarded-Host": "portal.example.invalid"}).get_data(as_text=True)
    assert "https://portal.example.invalid/timeout/group/wr_phone_match" in vd_gw
    vd_visible = _re.sub(r"<[^>]+>", " ", _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", vd_gw, flags=_re.S | _re.I))
    assert "wr_phone_match" not in vd_visible
    assert "张明远" in vd_visible

    r_vd_unk = tc.get("/vehicles/LDP29H0000UNKNOWN")
    assert r_vd_unk.status_code == 200
    unk_v_html = r_vd_unk.get_data(as_text=True)
    assert "LDP29H0000UNKNOWN" in unk_v_html
    assert "当前车辆暂未收录至车辆实体档案" in unk_v_html

    r_vapi_unk = tc.get("/api/v1/vehicles/LDP29H0000UNKNOWN")
    assert r_vapi_unk.status_code == 200
    assert r_vapi_unk.get_json()["ok"] is True
    assert r_vapi_unk.get_json()["found_in_base"] is False
    assert r_vapi_unk.get_json()["vehicle"]["vin"] == "LDP29H0000UNKNOWN"

    r_vapi_ok = tc.get("/api/v1/vehicles/LDP29H00000010001")
    assert r_vapi_ok.status_code == 200
    vapi_ok = r_vapi_ok.get_json()
    assert vapi_ok["ok"] is True and vapi_ok["found_in_base"] is True
    assert "wr_phone_match" not in r_vapi_ok.get_data(as_text=True)

    # 4) 车主专属页 /owners/<owner_id>（手机号脱敏 + 姓名/地址/车辆完整 + 服务群直链无裸 wr... + 人/车分群标签 + 未知客户兜底）
    od_html = tc.get("/owners/DMS_CUST_01", headers={"X-Forwarded-Host": "portal.example.invalid"}).get_data(as_text=True)
    assert "张明远" in od_html
    assert "138****8002" in od_html
    assert "13800138002" not in od_html
    assert "湖北省武汉市洪山区光谷大道888号3栋201室" in od_html
    assert 'href="/vehicles/LDP29H00000010001"' in od_html
    assert "https://portal.example.invalid/timeout/group/wr_phone_match" in od_html
    assert "cohort_id=base-person-owners" in od_html
    assert "cohort_id=builtin-person-vip" in od_html
    assert "cohort_id=builtin-person-wechat" in od_html
    assert "cohort_id=base-vehicle-files" in od_html
    od_visible = _re.sub(r"<[^>]+>", " ", _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", od_html, flags=_re.S | _re.I))
    assert "wr_phone_match" not in od_visible

    r_od_unk = tc.get("/owners/NO_SUCH_OWNER_999")
    assert r_od_unk.status_code == 200
    assert "NO_SUCH_OWNER_999" in r_od_unk.get_data(as_text=True)
    assert "暂未收录至车主实体档案" in r_od_unk.get_data(as_text=True)

    # 5) /owners/by-vin/<vin> 302 跳转（有车主跳车主专属页，无车主跳车辆专属页）
    r_bv_ok = tc.get("/owners/by-vin/LDP29H00000010001")
    assert r_bv_ok.status_code == 302
    assert r_bv_ok.headers["Location"].endswith("/owners/DMS_CUST_01")

    r_bv_unassigned = tc.get("/owners/by-vin/LDP29H00000099999")
    assert r_bv_unassigned.status_code == 302
    assert r_bv_unassigned.headers["Location"].endswith("/vehicles/LDP29H00000099999")


def test_dual_entity_cohorts_base_filter_upload_cross_analysis_and_api_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证严格二分类（人/车）用户分群、双底表直接可用、底表筛选建群与人/车上传数据集交叉分析完整契约。"""
    import openpyxl

    src = _seed_sample_sources(tmp_path)
    dms_files = _build_dms_three_tables(tmp_path / "dms_dual_cohorts")
    db_file = tmp_path / "groups_dual.sqlite3"
    exp_file = tmp_path / "store_groups_dual.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 1) GET /api/v1/user-cohorts 契约校验（全量 + 按 entity_type=person/vehicle 严格过滤 + 非法实体 400）
    r_all = tc.get("/api/v1/user-cohorts")
    assert r_all.status_code == 200
    body_all = r_all.get_json()
    assert body_all["ok"] is True
    assert set(body_all["entities_summary"].keys()) == {"person", "vehicle", "store"}
    assert body_all["entities_summary"]["person"]["base_count"] == 7
    assert body_all["entities_summary"]["vehicle"]["base_count"] == 12
    assert body_all["entities_summary"]["store"]["base_count"] == 4
    assert tc.get("/api/v1/user-cohorts?entity_type=invalid_ent").status_code == 400

    p_cohorts = tc.get("/api/v1/user-cohorts?entity_type=person").get_json()["cohorts"]
    v_cohorts = tc.get("/api/v1/user-cohorts?entity_type=vehicle").get_json()["cohorts"]
    assert all(c["entity_type"] == "person" and c["entity_label"] == "人" and c["id_field"] == "owner_id" and c["id_label"] == "客户编号" for c in p_cohorts)
    assert all(c["entity_type"] == "vehicle" and c["entity_label"] == "车" and c["id_field"] == "vin" and c["id_label"] == "VIN" for c in v_cohorts)

    p_by_id = {c["id"]: c for c in p_cohorts}
    v_by_id = {c["id"]: c for c in v_cohorts}
    assert {"base-person-owners", "builtin-person-vip", "builtin-person-wechat", "builtin-person-multi", "builtin-person-fleet"} <= set(p_by_id)
    assert p_by_id["base-person-owners"]["is_base"] is True and p_by_id["base-person-owners"]["cohort_mode"] == "base"
    assert p_by_id["builtin-person-multi"]["record_count"] == 1
    assert p_by_id["builtin-person-fleet"]["record_count"] == 1

    assert {"base-vehicle-files", "default-delivery", "builtin-vip-owners", "builtin-wechat-group-owners"} <= set(v_by_id)
    assert v_by_id["base-vehicle-files"]["is_base"] is True and v_by_id["base-vehicle-files"]["record_count"] == 12
    assert v_by_id["default-delivery"]["is_default"] is True and v_by_id["default-delivery"]["name"] == "已交付车辆明细（默认）"
    assert v_by_id["builtin-vip-owners"]["name"] == "VIP 车辆"
    assert v_by_id["builtin-wechat-group-owners"]["name"] == "企微在群车辆"

    required_cohort_keys = {
        "id", "name", "entity_type", "entity_label", "id_field", "id_label",
        "cohort_mode", "is_base", "is_default", "record_count", "fields",
        "date_fields", "cross_analysis", "updated_at",
    }
    for c in p_cohorts + v_cohorts:
        assert required_cohort_keys <= set(c.keys())

    # 2) GET /api/v1/user-cohorts/<id>/records 契约（人记录自动带代表车信息 + 公网网关直链）
    gw_hdr = {"X-Forwarded-Host": "portal.example.invalid"}
    r_p_recs = tc.get("/api/v1/user-cohorts/base-person-owners/records", headers=gw_hdr)
    assert r_p_recs.status_code == 200
    p_recs_by_id = {r["owner_id"]: r for r in r_p_recs.get_json()["records"]}
    cust1 = p_recs_by_id["DMS_CUST_01"]
    required_rec_keys = {
        "entity_type", "record_key", "owner_id", "customer_name", "phone", "vin", "plate",
        "delivery_date", "series_name", "aftersales_series", "model", "vip_level",
        "owner_type", "customer_type", "store_code", "store_name", "region",
        "in_group", "custom_fields", "owner_url", "vehicle_url",
    }
    assert required_rec_keys <= set(cust1.keys())
    assert cust1["entity_type"] == "person"
    assert cust1["vin"] == "LDP29H00000010001"
    assert cust1["plate"] == "鄂AF10001"
    assert cust1["delivery_date"] == "2026-12-10"
    assert cust1["owner_url"] == "https://portal.example.invalid/segments/owners/DMS_CUST_01"
    assert cust1["vehicle_url"] == "https://portal.example.invalid/segments/vehicles/LDP29H00000010001"

    r_v_recs = tc.get("/api/v1/user-cohorts/base-vehicle-files/records", headers=gw_hdr)
    assert r_v_recs.status_code == 200
    v_recs_by_vin = {r["vin"]: r for r in r_v_recs.get_json()["records"]}
    v1 = v_recs_by_vin["LDP29H00000010001"]
    assert required_rec_keys <= set(v1.keys())
    assert v1["entity_type"] == "vehicle"
    assert v1["owner_id"] == "DMS_CUST_01"
    assert v1["customer_name"] == "张明远"
    assert v1["owner_url"] == "https://portal.example.invalid/segments/owners/DMS_CUST_01"
    assert v1["vehicle_url"] == "https://portal.example.invalid/segments/vehicles/LDP29H00000010001"

    # 3) 底表动态筛选建群（cohort_mode='filter'）：预览 + API 创建 + Web 表单创建 + 动态更新筛选
    r_prev_p = tc.post(
        "/api/v1/user-cohorts/preview-filter",
        json={"entity_type": "person", "filters": {"region": "华中区", "vip_level": "S", "in_group": "1"}},
    )
    assert r_prev_p.status_code == 200
    prev_p = r_prev_p.get_json()["preview"]
    assert prev_p["record_count"] == 1
    assert prev_p["sample_records"][0]["owner_id"] == "DMS_CUST_01"
    assert prev_p["cross_analysis"]["in_group_count"] == 1

    r_fc_api = tc.post(
        "/api/v1/user-cohorts",
        json={
            "name": "华中VIP在群车主",
            "description": "底表动态筛选分群",
            "entity_type": "person",
            "cohort_mode": "filter",
            "filters": {"region": "华中区", "vip_level": "S", "in_group": "1"},
        },
    )
    assert r_fc_api.status_code == 201
    fc_id = r_fc_api.get_json()["cohort"]["id"]
    assert r_fc_api.get_json()["cohort"]["cohort_mode"] == "filter"
    assert r_fc_api.get_json()["cohort"]["record_count"] == 1

    # 动态筛选分群命中标签自动出现在车主专属页上
    od_html = tc.get("/owners/DMS_CUST_01").get_data(as_text=True)
    assert "华中VIP在群车主" in od_html

    # 更新筛选条件后实时重算命中数
    r_fc_upd = tc.put(
        f"/api/v1/user-cohorts/{fc_id}",
        json={"filters": {"region": "华中区"}},
    )
    assert r_fc_upd.status_code == 200
    assert r_fc_upd.get_json()["cohort"]["record_count"] >= 2

    # 表单创建车底表筛选分群
    tok = _extract_csrf(tc.get("/cohorts?entity_type=vehicle").get_data(as_text=True))
    r_fc_form = tc.post(
        "/cohorts/create-from-base",
        data={
            "_csrf": tok,
            "entity_type": "vehicle",
            "name": "已交付YC-7客户车",
            "series": "YC-7",
            "data_type": "客户",
            "delivered": "1",
        },
        follow_redirects=True,
    )
    assert r_fc_form.status_code == 200
    fc_form_html = r_fc_form.get_data(as_text=True)
    assert "已交付YC-7客户车" in fc_form_html
    assert "条件筛选" in fc_form_html

    # 4) 上传数据集交叉分析（人实体：按客户编号 + 按手机号反查 owner_id；验证不剥离客户编号/姓名/电话，仅剥离身份证）
    p_buf = io.BytesIO()
    wb_p = openpyxl.Workbook()
    ws_p = wb_p.active
    ws_p.title = "活动报名车主"
    ws_p.append(["客户编号", "客户姓名", "活动分组", "意向级别", "身份证号"])
    ws_p.append(["DMS_CUST_01", "张明远", "越野体验营", "高意向", "420100199001011234"])
    ws_p.append(["DMS_CORP_02", "宁波海曙商贸有限公司", "越野体验营", "高意向", "330200199202022345"])
    ws_p.append(["DMS_NOT_EXIST_888", "未知外部客", "线上直播", "中意向", "110100199303033456"])
    wb_p.save(p_buf)

    r_pinsp = tc.post(
        "/api/v1/user-cohorts/inspect",
        data={
            "entity_type": "person",
            "custom_file": (io.BytesIO(p_buf.getvalue()), "camp_owners.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert r_pinsp.status_code == 200
    pinsp = r_pinsp.get_json()["inspect"]
    assert pinsp["entity_type"] == "person"
    assert pinsp["recommended_id_column"] == "客户编号"
    assert pinsp["unique_id_count"] == 3
    assert pinsp["matched_base_count"] == 2
    assert pinsp["unmatched_base_count"] == 1
    assert pinsp["match_rate"] == 66.7
    assert "客户编号" in pinsp["columns"] and "客户姓名" in pinsp["columns"]
    assert "420100199001011234" not in r_pinsp.get_data(as_text=True)
    assert "420100********1234" in r_pinsp.get_data(as_text=True)
    ca_p = pinsp["cross_analysis"]
    assert ca_p["matched_count"] == 2 and ca_p["unmatched_count"] == 1
    assert ca_p["linked_vehicles_total"] == 2
    assert any(c["column"] == "活动分组" for c in ca_p["custom_columns"])

    r_pcreate = tc.post(
        "/api/v1/user-cohorts",
        data={
            "entity_type": "person",
            "name": "春季越野体验营车主",
            "custom_file": (io.BytesIO(p_buf.getvalue()), "camp_owners.xlsx"),
        },
        content_type="multipart/form-data",
    )
    assert r_pcreate.status_code == 201
    pc_id = r_pcreate.get_json()["cohort"]["id"]
    pc_recs = {r["owner_id"]: r for r in tc.get(f"/api/v1/user-cohorts/{pc_id}/records").get_json()["records"]}
    assert pc_recs["DMS_CUST_01"]["vin"] == "LDP29H00000010001"
    assert pc_recs["DMS_CUST_01"]["custom_fields"]["活动分组"] == "越野体验营"
    assert "420100199001011234" not in tc.get(f"/api/v1/user-cohorts/{pc_id}/records").get_data(as_text=True)

    # 按手机号反查人底表 owner_id
    phone_csv = "联系电话,来源渠道\n13800138002,社群裂变\n13900139002,门店邀约\n".encode("utf-8-sig")
    r_ph_create = tc.post(
        "/api/v1/user-cohorts",
        data={
            "entity_type": "person",
            "name": "手机号匹配活动名单",
            "custom_file": (io.BytesIO(phone_csv), "phone_list.csv"),
        },
        content_type="multipart/form-data",
    )
    assert r_ph_create.status_code == 201
    ph_cohort = r_ph_create.get_json()["cohort"]
    assert ph_cohort["cross_analysis"]["matched_count"] == 2
    assert ph_cohort["cross_analysis"]["match_rate"] == 100.0
    ph_ids = {r["owner_id"] for r in tc.get(f"/api/v1/user-cohorts/{ph_cohort['id']}/records").get_json()["records"]}
    assert ph_ids == {"DMS_CUST_01", "DMS_CORP_02"}

    # 上传车实体交叉分析（含未命中 VIN + 扩展列分布）
    veh_csv = "VIN码,保养活动,参与渠道\nLDP29H00000010001,春季健诊,企微\nLDP29H00000010002,春季健诊,电话\nLDP29H0000NOTFOUND,春季健诊,企微\n".encode("utf-8-sig")
    r_vcreate = tc.post(
        "/api/v1/user-cohorts",
        data={
            "entity_type": "vehicle",
            "name": "春季健诊车单",
            "custom_file": (io.BytesIO(veh_csv), "veh_check.csv"),
        },
        content_type="multipart/form-data",
    )
    assert r_vcreate.status_code == 201
    v_coh = r_vcreate.get_json()["cohort"]
    assert v_coh["entity_type"] == "vehicle"
    assert v_coh["cross_analysis"]["uploaded_total"] == 3
    assert v_coh["cross_analysis"]["matched_count"] == 2
    assert v_coh["cross_analysis"]["unmatched_count"] == 1
    assert v_coh["cross_analysis"]["linked_owners_count"] == 2
    assert any(c["column"] == "保养活动" for c in v_coh["cross_analysis"]["custom_columns"])

    # 验证 /cohorts 前端页面完整渲染人/车交叉分析与直链
    coh_p_html = tc.get(f"/cohorts?entity_type=person&cohort_id={pc_id}").get_data(as_text=True)
    assert "实体交叉分析" in coh_p_html
    assert "越野体验营" in coh_p_html
    assert 'href="/owners/DMS_CUST_01"' in coh_p_html
    assert 'href="/vehicles/LDP29H00000010001"' in coh_p_html
    coh_v_html = tc.get(f"/cohorts?entity_type=vehicle&cohort_id={v_coh['id']}").get_data(as_text=True)
    assert "春季健诊车单" in coh_v_html
    assert 'href="/vehicles/LDP29H00000010001"' in coh_v_html
    assert 'href="/owners/DMS_CUST_01"' in coh_v_html


def test_idempotent_v6_to_v7_migration_with_existing_cohort_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回归校验：模拟生产真实 v6 SQLite（已存在旧版 user_cohorts 与无 owner_id 列的 user_cohort_records），
    验证 db.connect() 幂等无损升至 v7、补齐列与索引 idx_ucr_cohort_owner，且 /healthz 与 /api/v1/user-cohorts 均 200。"""
    legacy_v6 = tmp_path / "legacy_v6.sqlite3"
    raw = sqlite3.connect(str(legacy_v6))
    raw.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '6');
        CREATE TABLE user_cohorts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'custom',
            description TEXT NOT NULL DEFAULT '',
            is_default INTEGER NOT NULL DEFAULT 0,
            template_json TEXT NOT NULL DEFAULT '{}',
            source_name TEXT NOT NULL DEFAULT '',
            relation_source TEXT NOT NULL DEFAULT '',
            stats_json TEXT NOT NULL DEFAULT '{}',
            record_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE user_cohort_records (
            cohort_id TEXT NOT NULL REFERENCES user_cohorts(id) ON DELETE CASCADE,
            record_key TEXT NOT NULL,
            vin TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '',
            plate TEXT NOT NULL DEFAULT '',
            series_name TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            data_type TEXT NOT NULL DEFAULT '',
            is_test_drive INTEGER NOT NULL DEFAULT 0,
            store_code TEXT NOT NULL DEFAULT '',
            store_name TEXT NOT NULL DEFAULT '',
            delivery_store_code TEXT NOT NULL DEFAULT '',
            delivery_store TEXT NOT NULL DEFAULT '',
            region TEXT NOT NULL DEFAULT '',
            custom_fields_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (cohort_id, record_key)
        );
        INSERT INTO user_cohorts(id, name, kind, is_default, record_count)
        VALUES ('default-delivery', '车辆交付明细（默认）', 'builtin', 1, 1);
        INSERT INTO user_cohort_records(cohort_id, record_key, vin, delivery_date, series_name)
        VALUES ('default-delivery', 'LDP29H00000088888', 'LDP29H00000088888', '2026-12-10', 'YC-7');
        """
    )
    raw.commit()
    raw.close()

    conn = db.connect(legacy_v6)
    try:
        assert db.get_meta(conn, "schema_version") == db.SCHEMA_VERSION
        uc_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohorts)")}
        ucr_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohort_records)")}
        assert {"entity_type", "cohort_mode", "filter_rules_json"} <= uc_cols
        assert {"owner_id", "customer_name"} <= ucr_cols
        idx_names = {r[1] for r in conn.execute("PRAGMA index_list(user_cohort_records)")}
        assert "idx_ucr_cohort_owner" in idx_names
        # 既有记录零丢失且默认交付分群自动规范化
        row = conn.execute("SELECT entity_type, cohort_mode FROM user_cohorts WHERE id='default-delivery'").fetchone()
        assert row["entity_type"] == "vehicle"
        assert row["cohort_mode"] == "builtin"
        assert conn.execute("SELECT COUNT(*) FROM user_cohort_records WHERE vin='LDP29H00000088888'").fetchone()[0] == 1
    finally:
        conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    app = web.create_app(db_path=legacy_v6, export_path=tmp_path / "exp_v6.json")
    tc = app.test_client()
    assert tc.get("/healthz").status_code == 200
    r_coh = tc.get("/api/v1/user-cohorts?entity_type=vehicle")
    assert r_coh.status_code == 200
    by_id = {c["id"]: c for c in r_coh.get_json()["cohorts"]}
    assert by_id["default-delivery"]["name"] == "已交付车辆明细（默认）"
    assert by_id["default-delivery"]["record_count"] == 1


def test_unified_privacy_masking_phones_and_id_cards_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """全出口统一脱敏核验：仅手机号与 18 位身份证号强制脱敏，其余业务字段（姓名/VIN/车牌/地址/客户编号等）100% 原样不脱敏。"""
    import openpyxl

    from lanxin_groups import privacy as m_privacy

    # 1) 验证优先接入共享基座 lanxin_auth.privacy 且口径严格一致
    assert m_privacy.mask_phone("13812345678") == "138****5678"
    assert m_privacy.mask_phone("+86 138-1234-5678") == "138****5678"
    assert m_privacy.mask_phone("138****5678") == "138****5678"
    assert m_privacy.mask_id_card("42010119900101123x") in ("420101********123X", "420101********123x")
    assert m_privacy.mask_sensitive_text("VIN LDP29H00000010001 车主张明远 13812345678 证42010119900101123X").startswith(
        "VIN LDP29H00000010001 车主张明远 138****5678 证420101********123"
    )

    src = _seed_sample_sources(tmp_path)
    dms_files = _build_dms_three_tables(tmp_path / "dms_privacy")
    db_file = tmp_path / "groups_privacy.sqlite3"
    exp_file = tmp_path / "store_groups_privacy.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=src["contacts"],
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    # 注入含内嵌 11 位手机号与 18 位身份证号的地址、异常标签及含预约手机号的原始门店名（全合成数据）
    with conn:
        conn.execute(
            """
            UPDATE owner_profiles
            SET phone = '13824681357',
                address = '湖北省武汉市洪山区光谷大道888号 联系13987654321 证42010119900101123X',
                primary_store_name = '云驰武汉示范服务中心（进店请预约13824689901）',
                abnormal_tags_json = '["核实电话13766665555"]'
            WHERE owner_id = 'DMS_CUST_01'
            """
        )
        conn.execute(
            """
            UPDATE vehicle_attribution
            SET owner_phone = '13824681357',
                user_phone = '13824681357',
                target_code = NULL,
                own_store_code = '',
                own_store_name = '云驰大连示例服务中心（进店时请预约13824689902）',
                delivery_store_code = '',
                delivery_store_name = '云驰沈阳示例交付中心（预约13824689903）',
                abnormal_tag = '备注13766665555 证42010119900101123X'
            WHERE vin = 'LDP29H00000010001'
            """
        )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 2) 上传含明文手机号（含 1 条未命中底表的手机号）、18 位身份证号与银行卡号的人/车自定义数据集
    p_csv = (
        "联系电话,客户姓名,身份证号,活动备注,银行卡号\n"
        "13824681357,张明远,42010119900101123X,回访联系13511112222,6222021001122334455\n"
        "13644445555,外部未入库客,33020119920202123x,待建档,6222021001122334466\n"
    ).encode("utf-8-sig")
    r_p_insp = tc.post(
        "/api/v1/user-cohorts/inspect",
        data={"entity_type": "person", "custom_file": (io.BytesIO(p_csv), "p_priv.csv")},
        content_type="multipart/form-data",
    )
    assert r_p_insp.status_code == 200
    r_p_create = tc.post(
        "/api/v1/user-cohorts",
        data={"entity_type": "person", "name": "隐私核验人分群", "custom_file": (io.BytesIO(p_csv), "p_priv.csv")},
        content_type="multipart/form-data",
    )
    assert r_p_create.status_code == 201
    p_cid = r_p_create.get_json()["cohort"]["id"]
    # 确认明文手机号入库前已完成底表 owner_id 匹配（13824681357 -> DMS_CUST_01）
    assert r_p_create.get_json()["cohort"]["cross_analysis"]["matched_count"] == 1

    v_buf = io.BytesIO()
    wb_v = openpyxl.Workbook()
    ws_v = wb_v.active
    ws_v.append(["VIN码", "车主姓名", "联系电话", "证件号", "备注"])
    ws_v.append(["LDP29H00000010001", "张明远", "13824681357", "42010119900101123X", "致电13511112222"])
    wb_v.save(v_buf)
    r_v_create = tc.post(
        "/api/v1/user-cohorts",
        data={"entity_type": "vehicle", "name": "隐私核验车分群", "custom_file": (io.BytesIO(v_buf.getvalue()), "v_priv.xlsx")},
        content_type="multipart/form-data",
    )
    assert r_v_create.status_code == 201
    v_cid = r_v_create.get_json()["cohort"]["id"]

    r_prev = tc.post(
        "/api/v1/user-cohorts/preview-filter",
        json={"entity_type": "person", "filters": {"region": "华中区"}},
    )
    assert r_prev.status_code == 200

    # 3) 全量出口响应体逐一扫描：0 明文 11 位手机号、0 明文 18 位身份证号、0 自白脱敏文案，同时完整保留非敏感业务字段
    raw_secrets = (
        "13824681357",
        "13824689901",
        "13824689902",
        "13824689903",
        "13987654321",
        "13766665555",
        "13511112222",
        "13644445555",
        "13900139002",
        "13500135003",
        "13900139999",
        "42010119900101123X",
        "33020119920202123x",
        "6222021001122334455",
    )
    endpoints = [
        ("GET", "/owners", "张明远", "138****9901"),
        ("GET", "/owners/DMS_CUST_01", "湖北省武汉市洪山区光谷大道888号", "420101********123"),
        ("GET", "/owners/export.csv", "鄂AF10001", "138****9901"),
        ("GET", "/api/v1/owners", "DMS_CUST_01", "138****9901"),
        ("GET", "/api/v1/owners/DMS_CUST_01", "LDP29H00000010001", "138****9902"),
        ("GET", "/vehicles", "LDP29H00000010001", "138****9902"),
        ("GET", "/vehicles/LDP29H00000010001", "云驰大连示例服务中心", "138****9903"),
        ("GET", "/vehicles/export.csv", "云驰大连示例服务中心（进店时请预约138****9902）", "138****9903"),
        ("GET", "/api/v1/vehicles", "LDP29H00000010001", "138****9902"),
        ("GET", "/api/v1/vehicles/LDP29H00000010001", "张明远", "138****9903"),
        ("GET", "/api/v1/user-cohorts/base-person-owners/records?limit=50", "张明远", "138****9903"),
        ("GET", "/api/v1/user-cohorts/base-vehicle-files/records?limit=50", "云驰大连示例服务中心（进店时请预约138****9902）", "138****9903"),
        ("GET", f"/cohorts?entity_type=person&cohort_id={p_cid}", "张明远", "138****1357"),
        ("GET", f"/cohorts?entity_type=vehicle&cohort_id={v_cid}", "LDP29H00000010001", "138****1357"),
        ("GET", "/api/v1/user-cohorts", "隐私核验人分群", ""),
        ("GET", f"/api/v1/user-cohorts/{p_cid}", "隐私核验人分群", ""),
        ("GET", f"/api/v1/user-cohorts/{p_cid}/records", "DMS_CUST_01", "136****5555"),
        ("GET", f"/api/v1/user-cohorts/{v_cid}/records", "LDP29H00000010001", "420101********123"),
    ]
    for method, path, must_keep, must_mask in endpoints:
        resp = tc.open(path, method=method)
        assert resp.status_code == 200, f"{method} {path} returned {resp.status_code}"
        body_txt = resp.data.decode("utf-8-sig") if path.endswith(".csv") else resp.get_data(as_text=True)
        for secret in raw_secrets:
            assert secret not in body_txt, f"{path} leaked raw sensitive value {secret}"
        assert must_keep in body_txt, f"{path} over-masked business field {must_keep}"
        if must_mask:
            assert must_mask in body_txt, f"{path} missing masked token {must_mask}"
        for confession in ("已脱敏", "未脱敏", "手机号已脱敏", "脱敏版"):
            assert confession not in body_txt, f"{path} leaked confession copy {confession}"

    for aux_txt in (r_p_insp.get_data(as_text=True), r_prev.get_data(as_text=True)):
        for secret in raw_secrets:
            assert secret not in aux_txt
        assert "138****1357" in aux_txt
        assert "张明远" in aux_txt


def test_idempotent_v7_to_v8_migration_preserves_cohorts_and_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """回归校验：模拟生产真实 v7 SQLite（canonical_stores 8 列、user_cohorts 旧 CHECK 仅含 person/vehicle、含既有 records 与自定义 segments），
    验证 db.connect() 幂等无损升至 v8（0 条 user_cohort_records 被外键级联误删），补齐 17 项门店列与索引，支持 store/manual 写入。"""
    legacy_v7 = tmp_path / "legacy_v7.sqlite3"
    raw = sqlite3.connect(str(legacy_v7))
    raw.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '7');
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
            province TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            seq INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO canonical_stores VALUES ('YC-SH01', '武汉001旗舰店', '华中区', '湖北省', '武汉市', '洪山区', 'active', 1, '2026-12-01');
        CREATE TABLE segments (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'custom',
            description TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT 'blue',
            is_system INTEGER NOT NULL DEFAULT 0, sort_order INTEGER NOT NULL DEFAULT 100,
            created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE segment_stores (
            segment_slug TEXT NOT NULL REFERENCES segments(slug) ON DELETE CASCADE,
            store_code TEXT NOT NULL REFERENCES canonical_stores(code) ON DELETE CASCADE,
            added_at TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (segment_slug, store_code)
        );
        INSERT INTO segments(slug, name, category, is_system) VALUES ('legacy-key-stores', '重点门店旧群', 'custom', 0);
        INSERT INTO segment_stores(segment_slug, store_code) VALUES ('legacy-key-stores', 'YC-SH01');
        CREATE TABLE user_cohorts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('builtin', 'custom')),
            entity_type TEXT NOT NULL DEFAULT 'vehicle' CHECK (entity_type IN ('person', 'vehicle')),
            cohort_mode TEXT NOT NULL DEFAULT 'upload' CHECK (cohort_mode IN ('base', 'builtin', 'filter', 'upload')),
            filter_rules_json TEXT NOT NULL DEFAULT '{}',
            description TEXT NOT NULL DEFAULT '',
            is_default INTEGER NOT NULL DEFAULT 0,
            template_json TEXT NOT NULL DEFAULT '{}',
            source_name TEXT NOT NULL DEFAULT '',
            relation_source TEXT NOT NULL DEFAULT '',
            stats_json TEXT NOT NULL DEFAULT '{}',
            record_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE user_cohort_records (
            cohort_id TEXT NOT NULL REFERENCES user_cohorts(id) ON DELETE CASCADE,
            record_key TEXT NOT NULL,
            owner_id TEXT NOT NULL DEFAULT '',
            customer_name TEXT NOT NULL DEFAULT '',
            vin TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '',
            plate TEXT NOT NULL DEFAULT '',
            series_name TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            data_type TEXT NOT NULL DEFAULT '',
            is_test_drive INTEGER NOT NULL DEFAULT 0,
            store_code TEXT NOT NULL DEFAULT '',
            store_name TEXT NOT NULL DEFAULT '',
            delivery_store_code TEXT NOT NULL DEFAULT '',
            delivery_store TEXT NOT NULL DEFAULT '',
            region TEXT NOT NULL DEFAULT '',
            custom_fields_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (cohort_id, record_key)
        );
        INSERT INTO user_cohorts(id, name, kind, entity_type, cohort_mode, is_default, record_count)
        VALUES ('default-delivery', '已交付车辆明细（默认）', 'builtin', 'vehicle', 'builtin', 1, 1);
        INSERT INTO user_cohort_records(cohort_id, record_key, vin, delivery_date, series_name)
        VALUES ('default-delivery', 'LDP29H00000077777', 'LDP29H00000077777', '2026-12-10', 'YC-7');
        """
    )
    raw.commit()
    raw.close()

    conn = db.connect(legacy_v7)
    try:
        assert db.get_meta(conn, "schema_version") == db.SCHEMA_VERSION
        cs_cols = {r[1] for r in conn.execute("PRAGMA table_info(canonical_stores)")}
        for col in (
            "full_name", "legacy_code", "legacy_name", "store_type", "store_func",
            "address", "email", "joined_at", "supervisor_name", "service_managers_json",
            "feishu_ready", "tech_support", "tech_director", "tech_region",
            "note", "retired_at", "retired_reason",
        ):
            assert col in cs_cols
        ucr_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohort_records)")}
        assert {"store_type", "store_func"} <= ucr_cols

        # 外键级联保护：原有 user_cohort_records 零丢失
        rec_row = conn.execute(
            "SELECT vin FROM user_cohort_records WHERE cohort_id='default-delivery' AND record_key='LDP29H00000077777'"
        ).fetchone()
        assert rec_row is not None and rec_row["vin"] == "LDP29H00000077777"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # 自动将旧 segments 自定义分群镜像同步至 user_cohorts(entity_type='store', cohort_mode='manual')
        from lanxin_groups import cohorts as _cohorts

        store_cohorts = _cohorts.list_cohorts(conn, entity_type="store")
        by_id = {c["id"]: c for c in store_cohorts}
        assert "base-store-directory" in by_id
        assert "legacy-key-stores" in by_id
        assert by_id["legacy-key-stores"]["cohort_mode"] == "manual"
        assert by_id["legacy-key-stores"]["store_codes"] == ["YC-SH01"]
    finally:
        conn.close()

    # 幂等重开无异常
    conn2 = db.connect(legacy_v7)
    assert db.get_meta(conn2, "schema_version") == db.SCHEMA_VERSION
    conn2.close()


def _seed_v2_contacts_db(path: Path) -> Path:
    """构造含 Schema v2 20 字段 + 联络人/飞书就绪 + 退网门店的合成 contacts.sqlite3。"""
    c = sqlite3.connect(str(path))
    c.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO meta VALUES ('export_version', '22');
        CREATE TABLE stores (
            code TEXT PRIMARY KEY, name TEXT, region TEXT, province TEXT, city TEXT, district TEXT,
            status TEXT, seq INTEGER,
            full_name TEXT DEFAULT '', legacy_code TEXT DEFAULT '', legacy_name TEXT DEFAULT '',
            store_type TEXT DEFAULT '', store_func TEXT DEFAULT '',
            address TEXT DEFAULT '', email TEXT DEFAULT '', joined_at TEXT DEFAULT '',
            tech_support TEXT DEFAULT '', tech_director TEXT DEFAULT '', tech_region TEXT DEFAULT '',
            note TEXT DEFAULT '', retired_at TEXT DEFAULT '', retired_reason TEXT DEFAULT ''
        );
        CREATE TABLE store_contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, store_code TEXT, role TEXT, slot INTEGER,
            name TEXT, phone TEXT, open_id TEXT
        );
        INSERT INTO stores VALUES (
            'YC-SH01', '武汉001旗舰店', '华中区', '湖北省', '武汉市', '洪山区', 'active', 1,
            '云驰汽车武汉光谷旗舰用户中心', 'OLDHUB002', '武汉光谷旧旗舰店',
            '直营店', '用户中心', '湖北省武汉市洪山区光谷大道100号 预约13824689955', 'wh001@example.com', '2024-06-15',
            '陈工', '周大区', '华中技术片区', '直营标杆店 备电13824689956', '', ''
        );
        INSERT INTO stores VALUES (
            'MSCZJS005', '宁波江北店', '华东区', '浙江省', '宁波市', '江北区', 'active', 2,
            '云驰汽车宁波江北授权交付服务中心', 'OLDZJS005', '宁波慈溪老店',
            '代理店', '交付服务中心', '浙江省宁波市江北区大庆北路88号', 'nb005@example.com', '2025-02-18',
            '林工', '吴大区', '华东技术片区', '', '', ''
        );
        INSERT INTO stores VALUES (
            'MSCSCS001', '成都机场路店', '西南区', '四川省', '成都市', '武侯区', 'active', 3,
            '云驰汽车成都武侯交付服务中心', '', '',
            '代理店', '交付服务中心', '四川省成都市武侯区机场路66号', 'cd001@example.com', '2025-08-01',
            '赵工', '孙大区', '西南技术片区', '', '', ''
        );
        INSERT INTO stores VALUES (
            'MSCOUT999', '北京老退网店', '华北区', '北京市', '北京市', '朝阳区', 'retired', 99,
            '云驰北京朝阳旧授权店', 'OLDBJ999', '北京旧店',
            '代理店', '服务中心', '北京市朝阳区旧址1号', '', '2023-10-01',
            '', '', '', '', '2026-09-30', '迁址退网'
        );
        INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id) VALUES
            ('YC-SH01', 'supervisor', 1, '张督导', '13924681001', 'ou_sup_hz'),
            ('YC-SH01', 'service_manager', 1, '李售后', '13924681002', 'ou_mgr_wh1'),
            ('YC-SH01', 'service_manager', 2, '王顾问', '13924681003', ''),
            ('MSCZJS005', 'supervisor', 1, '刘督导', '13924681004', 'ou_sup_hd'),
            ('MSCZJS005', 'service_manager', 1, '郑售后', '13924681005', ''),
            ('MSCSCS001', 'supervisor', 1, '何督导', '13924681006', '');
        """
    )
    c.commit()
    c.close()
    return path


def test_store_v2_sync_legacy_mapping_31_field_profile_and_three_entity_cohorts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全面验证 v8 门店 31 字段底表、v2 联络人同步、原门店名自动关联（不覆盖人工）、
    门店总档案 7 系统切换栏、全站门店直链、三实体分群 3 种建群方式（手动/筛选/上传）及 export 兼容。"""
    src = _seed_sample_sources(tmp_path)
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_v2.sqlite3")
    dms_files = _build_dms_three_tables(tmp_path / "dms_v8")
    db_file = tmp_path / "groups_v8.sqlite3"
    exp_file = tmp_path / "store_groups_v8.json"

    conn = db.connect(db_file)
    # 预置 1 条人工映射，验证 contacts_legacy 绝不覆盖 source='manual'
    engine.sync_contacts(conn, contacts_db=v2_contacts)
    ops.set_store_mapping(
        conn,
        raw_name="宁波慈溪老店",
        target_code="MSCSCS001",
        status="mapped",
        note="人工指定迁转",
        actor="admin",
    )
    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )

    # 1) 验证自动联动 1（contacts_legacy）与人工映射保护
    mp_auto = conn.execute("SELECT * FROM store_mappings WHERE raw_name='武汉光谷旧旗舰店'").fetchone()
    assert mp_auto is not None
    assert mp_auto["target_code"] == "YC-SH01"
    assert mp_auto["source"] == "contacts_legacy"
    assert mp_auto["status"] == "mapped"
    mp_manual = conn.execute("SELECT * FROM store_mappings WHERE raw_name='宁波慈溪老店'").fetchone()
    assert mp_manual["source"] == "manual" and mp_manual["target_code"] == "MSCSCS001"

    # 2) 验证自动联动 2（直营/代理/功能/区域预置门店分群）
    segs_map = {s["slug"]: s for s in ops.list_segments(conn)}
    assert segs_map["direct-stores"]["store_codes"] == ["YC-SH01"]
    assert set(segs_map["agency-stores"]["store_codes"]) == {"MSCZJS005", "MSCSCS001"}
    assert segs_map["func-user-center"]["store_codes"] == ["YC-SH01"]
    assert set(segs_map["func-delivery-center"]["store_codes"]) == {"MSCZJS005", "MSCSCS001"}
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 3) 验证门店实体页 /stores、/stores/export.csv、/api/v1/stores 与隐私脱敏（0 员工手机号、0 地址内嵌明文手机号）
    st_html = tc.get("/stores").get_data(as_text=True)
    assert "店 · 门店实体" in st_html
    assert "武汉001旗舰店" in st_html
    assert "直营店" in st_html and "用户中心" in st_html
    assert "张督导" in st_html and "李售后" in st_html
    assert 'href="/stores/YC-SH01"' in st_html
    assert "13924681001" not in st_html and "13824689955" not in st_html

    r_scsv = tc.get("/stores/export.csv?status=all")
    assert r_scsv.status_code == 200
    scsv = r_scsv.data.decode("utf-8-sig")
    assert "门店编码,门店简称,门店全称,营业状态,门店类型,门店功能" in scsv
    assert "138****9955" in scsv and "138****9956" in scsv
    assert "13824689955" not in scsv and "13824689956" not in scsv and "13924681001" not in scsv
    assert "北京老退网店" in scsv and "已退网" in scsv

    # 4) 验证门店总档案页 /stores/<code>（在网店 + 已退网店 + 未知门店 HTTP 200 兜底 + 7 系统切换栏 + 无 wr...）
    gw_hdr = {"X-Forwarded-Host": "portal.example.invalid"}
    sd_html = tc.get("/stores/YC-SH01", headers=gw_hdr).get_data(as_text=True)
    assert "云驰汽车武汉光谷旗舰用户中心" in sd_html
    assert "138****9955" in sd_html and "13824689955" not in sd_html
    assert "13924681001" not in sd_html
    assert "张督导" in sd_html and "李售后、王顾问" in sd_html
    assert "陈工" in sd_html and "周大区" in sd_html and "华中技术片区" in sd_html
    for sys_url in (
        "https://portal.example.invalid/segments/stores/YC-SH01",
        "https://portal.example.invalid/contacts/stores/YC-SH01",
        "https://portal.example.invalid/timeout/stores/YC-SH01",
        "https://portal.example.invalid/report/stores/YC-SH01",
        "https://portal.example.invalid/nss/stores/YC-SH01",
        "https://portal.example.invalid/accident/stores/YC-SH01",
        "https://portal.example.invalid/vip/stores/YC-SH01",
    ):
        assert sys_url in sd_html
    sd_visible = _re.sub(r"<[^>]+>", " ", _re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", sd_html, flags=_re.S | _re.I))
    assert "wr_phone_match" not in sd_visible
    assert 'href="/vehicles/LDP29H00000010001"' in sd_html
    assert 'href="/owners/DMS_CUST_01"' in sd_html

    # 已退网店与未知门店码均返回 HTTP 200 且保留 7 系统切换栏
    r_ret = tc.get("/stores/MSCOUT999", headers=gw_hdr)
    assert r_ret.status_code == 200
    ret_html = r_ret.get_data(as_text=True)
    assert "已退网" in ret_html and "迁址退网" in ret_html
    assert "https://portal.example.invalid/contacts/stores/MSCOUT999" in ret_html

    r_unk = tc.get("/stores/UNKNOWN999", headers=gw_hdr)
    assert r_unk.status_code == 200
    unk_html = r_unk.get_data(as_text=True)
    assert "UNKNOWN999" in unk_html and "暂未收录至门店实体档案" in unk_html
    assert "https://portal.example.invalid/contacts/stores/UNKNOWN999" in unk_html

    # 全站门店名直链闭环校验
    assert 'href="/stores/YC-SH01"' in tc.get("/owners").get_data(as_text=True)
    assert 'href="/stores/YC-SH01"' in tc.get("/owners/DMS_CUST_01").get_data(as_text=True)
    assert 'href="/stores/YC-SH01"' in tc.get("/vehicles").get_data(as_text=True)
    assert 'href="/stores/YC-SH01"' in tc.get("/vehicles/LDP29H00000010001").get_data(as_text=True)
    assert 'href="/stores/YC-SH01"' in tc.get("/mappings").get_data(as_text=True)

    # 5) 门店实体 3 种自定义建群方式（手动勾选 / 底表 31 字段筛选 / 上传交叉分析）+ 向下兼容 export/segments
    # 5a) 手动勾选建群（Web 表单 + API）
    coh_page = tc.get("/cohorts?entity_type=store")
    assert coh_page.status_code == 200
    csrf_tok = _extract_csrf(coh_page.get_data(as_text=True))
    r_man_form = tc.post(
        "/cohorts/create-manual-store",
        data={
            "_csrf": csrf_tok,
            "name": "华中西南重点督导店",
            "color": "purple",
            "description": "手动勾选示例",
            "store_codes": ["YC-SH01", "MSCSCS001"],
        },
    )
    assert r_man_form.status_code == 302
    assert "/cohorts?entity_type=store" in r_man_form.headers["Location"]

    # 5b) 底表条件筛选建群（preview-filter + POST /api/v1/user-cohorts）
    r_st_prev = tc.post(
        "/api/v1/user-cohorts/preview-filter",
        json={"entity_type": "store", "filters": {"store_type": "直营店", "min_vehicles": "1", "supervisor_name": "张督导"}},
    )
    assert r_st_prev.status_code == 200
    st_prev = r_st_prev.get_json()["preview"]
    assert st_prev["record_count"] == 1
    assert st_prev["sample_records"][0]["store_code"] == "YC-SH01"
    assert st_prev["cross_analysis"]["total_vehicles"] >= 1

    r_st_flt = tc.post(
        "/api/v1/user-cohorts",
        json={
            "name": "直营高产门店",
            "entity_type": "store",
            "cohort_mode": "filter",
            "filters": {"store_type": "直营店", "min_vehicles": "1"},
        },
    )
    assert r_st_flt.status_code == 201
    flt_id = r_st_flt.get_json()["cohort"]["id"]
    r_flt_recs = tc.get(f"/api/v1/user-cohorts/{flt_id}/records", headers=gw_hdr)
    assert r_flt_recs.status_code == 200
    flt_rec = r_flt_recs.get_json()["records"][0]
    assert flt_rec["store_code"] == "YC-SH01"
    assert flt_rec["store_type"] == "直营店"
    assert flt_rec["store_func"] == "用户中心"
    assert flt_rec["supervisor_name"] == "张督导"
    assert flt_rec["store_url"] == "https://portal.example.invalid/segments/stores/YC-SH01"
    assert len(flt_rec["cross_links"]) == 7

    # 5c) 上传门店表交叉分析（仅传旧门店名称 + 未命中门店 + 敏感手机号/身份证备注，验证映射归一与隐私脱敏）
    store_csv = (
        "门店名称,巡检批次,整改备注\n"
        "武汉光谷旧旗舰店,2026Q4,联系人13824687777 证42010119900101123X\n"
        "宁波江北店,2026Q4,达标\n"
        "未知测试外店,2026Q4,待核查\n"
    ).encode("utf-8-sig")
    r_st_insp = tc.post(
        "/api/v1/user-cohorts/inspect",
        data={"entity_type": "store", "custom_file": (io.BytesIO(store_csv), "stores_inspect.csv")},
        content_type="multipart/form-data",
    )
    assert r_st_insp.status_code == 200
    insp_s = r_st_insp.get_json()["inspect"]
    assert insp_s["matched_base_count"] == 2
    assert insp_s["unmatched_base_count"] == 1
    assert "13824687777" not in r_st_insp.get_data(as_text=True)
    assert "42010119900101123X" not in r_st_insp.get_data(as_text=True)

    r_st_up = tc.post(
        "/api/v1/user-cohorts",
        data={"entity_type": "store", "name": "Q4巡检门店名单", "custom_file": (io.BytesIO(store_csv), "stores_inspect.csv")},
        content_type="multipart/form-data",
    )
    assert r_st_up.status_code == 201
    up_id = r_st_up.get_json()["cohort"]["id"]
    up_ca = r_st_up.get_json()["cohort"]["cross_analysis"]
    assert up_ca["matched_count"] == 2 and up_ca["unmatched_count"] == 1
    r_up_recs = tc.get(f"/api/v1/user-cohorts/{up_id}/records", headers=gw_hdr)
    assert r_up_recs.status_code == 200
    up_txt = r_up_recs.get_data(as_text=True)
    assert "13824687777" not in up_txt and "42010119900101123X" not in up_txt
    assert "138****7777" in up_txt and "420101********123" in up_txt
    up_codes = {r["store_code"] for r in r_up_recs.get_json()["records"] if r["store_code"]}
    assert up_codes == {"YC-SH01", "MSCZJS005"}

    # 5d) 验证 /api/v1/segments 与 /api/v1/export（store_groups.json）100% 向下兼容输出全部手动/筛选/上传门店分群及扩展字段
    r_segs_api = tc.get("/api/v1/segments")
    assert r_segs_api.status_code == 200
    segs_api_by_slug = {s["slug"]: s for s in r_segs_api.get_json()["segments"]}
    assert flt_id in segs_api_by_slug and segs_api_by_slug[flt_id]["store_codes"] == ["YC-SH01"]
    assert up_id in segs_api_by_slug and set(segs_api_by_slug[up_id]["store_codes"]) == {"YC-SH01", "MSCZJS005"}

    r_exp = tc.get("/api/v1/export")
    assert r_exp.status_code == 200
    exp_body = r_exp.get_json()
    exp_stores = {s["code"]: s for s in exp_body["stores"]}
    assert exp_stores["YC-SH01"]["store_type"] == "直营店"
    assert exp_stores["YC-SH01"]["store_func"] == "用户中心"
    assert exp_stores["YC-SH01"]["supervisor_name"] == "张督导"
    assert "138****9955" in exp_stores["YC-SH01"]["address"]
    assert "13824689955" not in r_exp.get_data(as_text=True)
    assert flt_id in exp_stores["YC-SH01"]["segments"]
    assert up_id in exp_stores["YC-SH01"]["segments"]

    # 5e) 门店分群模板下载
    r_tpl = tc.get("/api/v1/user-cohorts/base-store-directory/template.xlsx")
    assert r_tpl.status_code == 200
    assert r_tpl.data[:2] == b"PK"


def test_store_email_phone_masking_across_all_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 隐私回归：门店邮箱形如 138xxxxxxxx@163.com 含 11 位手机号时，
    必须在 store_groups.json、/api/v1/export、/stores/export.csv、/stores、/stores/<code>、
    /api/v1/stores、/api/v1/stores/<code> 及所有门店分群记录中全部脱敏，且普通/12位非手机号邮箱保持原样。"""
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_email.sqlite3")
    c = sqlite3.connect(str(v2_contacts))
    c.execute("UPDATE stores SET email = '13899887766@163.com' WHERE code = 'YC-SH01'")
    c.execute("UPDATE stores SET email = '13911223344@qq.com' WHERE code = 'MSCZJS005'")
    c.execute("UPDATE stores SET email = '202601011234@qq.com' WHERE code = 'MSCSCS001'")
    c.commit()
    c.close()

    db_file = tmp_path / "groups_email.sqlite3"
    exp_file = tmp_path / "store_groups_email.json"
    conn = db.connect(db_file)
    engine.sync_contacts(conn, contacts_db=v2_contacts)
    export.export_payload(conn, exp_file)

    # 1) store_groups.json 磁盘快照脱敏
    exp_text = exp_file.read_text(encoding="utf-8")
    assert "13899887766" not in exp_text
    assert "13911223344" not in exp_text
    assert "138****7766@163.com" in exp_text
    assert "139****3344@qq.com" in exp_text
    assert "202601011234@qq.com" in exp_text
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 2) 全量门店 Web / CSV / JSON / 门店分群接口 0 泄漏校验
    for url in (
        "/api/v1/export",
        "/stores/export.csv?status=all",
        "/stores",
        "/stores/YC-SH01",
        "/api/v1/stores?status=all",
        "/api/v1/stores/YC-SH01",
        "/api/v1/user-cohorts/base-store-directory/records",
        "/api/v1/user-cohorts/direct-stores/records",
    ):
        resp = tc.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        body = resp.data.decode("utf-8-sig")
        assert "13899887766" not in body, f"{url} leaked raw mobile phone in email"
        assert "13911223344" not in body, f"{url} leaked raw mobile phone in email"
        if url not in ("/stores",):
            assert "138****7766@163.com" in body, f"{url} missing masked email"


def test_v7_to_v8_direct_stores_shadow_cleanup_and_builtin_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 功能回归（复现生产 v7→v8 升级启动先于联络人同步场景）：
    1. 旧库存在 segments(slug='direct-stores', is_system=0)（仅 1 家）与自定义分群 legacy-key-stores；
    2. 升级 v8 启动服务先镜像出 user_cohorts(id='direct-stores', cohort_mode='manual', record_count=1) 影子行；
    3. 后续 sync_contacts 将 direct-stores 升为 is_system=1（3 家直营店）时自动清除影子行及其明细，
       且保留真实自定义分群 legacy-key-stores；
    4. 即使已有影子行残留在旧库中未重跑同步，ensure_cohorts_ready 与内置优先解析也能自动清理并确保
       列表/详情/明细 3 处数量 100% 一致（均为 3 家）。"""
    from lanxin_groups import cohorts as _cohorts

    # 构造含 3 家直营店 + 1 家代理店的 v2 contacts 库
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_direct3.sqlite3")
    cc = sqlite3.connect(str(v2_contacts))
    cc.execute(
        """
        INSERT INTO stores VALUES (
            'MSCD002', '上海直营二店', '华东区', '上海市', '上海市', '浦东新区', 'active', 4,
            '云驰上海浦东直营中心', '', '', '直营店', '用户中心',
            '上海市浦东新区1号', 'sh002@example.com', '2025-05-01', '', '', '', '', '', ''
        )
        """
    )
    cc.execute(
        """
        INSERT INTO stores VALUES (
            'MSCD003', '深圳直营三店', '华南区', '广东省', '深圳市', '南山区', 'active', 5,
            '云驰深圳南山直营中心', '', '', '直营店', '用户中心',
            '深圳市南山区2号', 'sz003@example.com', '2025-06-01', '', '', '', '', '', ''
        )
        """
    )
    cc.commit()
    cc.close()

    # 构造生产升级前 v7 SQLite：direct-stores 为 is_system=0 且仅含 1 家门店
    legacy_v7 = tmp_path / "prod_v7_direct_shadow.sqlite3"
    raw = sqlite3.connect(str(legacy_v7))
    raw.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta VALUES ('schema_version', '7');
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL DEFAULT '',
            province TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            seq INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO canonical_stores VALUES ('YC-SH01', '武汉001旗舰店', '华中区', '湖北省', '武汉市', '洪山区', 'active', 1, '2026-12-01');
        CREATE TABLE segments (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'custom',
            description TEXT NOT NULL DEFAULT '', color TEXT NOT NULL DEFAULT 'blue',
            is_system INTEGER NOT NULL DEFAULT 0, sort_order INTEGER NOT NULL DEFAULT 100,
            created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '', updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE segment_stores (
            segment_slug TEXT NOT NULL REFERENCES segments(slug) ON DELETE CASCADE,
            store_code TEXT NOT NULL REFERENCES canonical_stores(code) ON DELETE CASCADE,
            added_at TEXT NOT NULL DEFAULT '', added_by TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (segment_slug, store_code)
        );
        INSERT INTO segments(slug, name, category, is_system) VALUES ('direct-stores', '直营门店', 'custom', 0);
        INSERT INTO segment_stores(segment_slug, store_code) VALUES ('direct-stores', 'YC-SH01');
        INSERT INTO segments(slug, name, category, is_system) VALUES ('legacy-key-stores', '重点关注店', 'custom', 0);
        INSERT INTO segment_stores(segment_slug, store_code) VALUES ('legacy-key-stores', 'YC-SH01');
        CREATE TABLE user_cohorts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('builtin', 'custom')),
            entity_type TEXT NOT NULL DEFAULT 'vehicle' CHECK (entity_type IN ('person', 'vehicle')),
            cohort_mode TEXT NOT NULL DEFAULT 'upload' CHECK (cohort_mode IN ('base', 'builtin', 'filter', 'upload')),
            filter_rules_json TEXT NOT NULL DEFAULT '{}',
            description TEXT NOT NULL DEFAULT '',
            is_default INTEGER NOT NULL DEFAULT 0,
            template_json TEXT NOT NULL DEFAULT '{}',
            source_name TEXT NOT NULL DEFAULT '',
            relation_source TEXT NOT NULL DEFAULT '',
            stats_json TEXT NOT NULL DEFAULT '{}',
            record_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE user_cohort_records (
            cohort_id TEXT NOT NULL REFERENCES user_cohorts(id) ON DELETE CASCADE,
            record_key TEXT NOT NULL,
            owner_id TEXT NOT NULL DEFAULT '',
            customer_name TEXT NOT NULL DEFAULT '',
            vin TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '',
            plate TEXT NOT NULL DEFAULT '',
            series_name TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            data_type TEXT NOT NULL DEFAULT '',
            is_test_drive INTEGER NOT NULL DEFAULT 0,
            store_code TEXT NOT NULL DEFAULT '',
            store_name TEXT NOT NULL DEFAULT '',
            delivery_store_code TEXT NOT NULL DEFAULT '',
            delivery_store TEXT NOT NULL DEFAULT '',
            region TEXT NOT NULL DEFAULT '',
            custom_fields_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (cohort_id, record_key)
        );
        """
    )
    raw.commit()
    raw.close()

    # Phase 1: 升级 v8 并先于同步触发 ensure_cohorts_ready（产生 direct-stores 旧 manual 影子行）
    conn = db.connect(legacy_v7)
    _cohorts.ensure_cohorts_ready(conn)
    assert conn.execute("SELECT cohort_mode, record_count FROM user_cohorts WHERE id='direct-stores'").fetchone() is not None
    assert conn.execute("SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id='direct-stores'").fetchone()[0] == 1

    # Phase 2: 执行 v2 联络人同步，direct-stores 升格为 is_system=1（3 家直营店），自动清理影子行
    engine.sync_contacts(conn, contacts_db=v2_contacts)
    seg_row = conn.execute("SELECT is_system FROM segments WHERE slug='direct-stores'").fetchone()
    assert seg_row is not None and int(seg_row["is_system"]) == 1
    assert conn.execute("SELECT 1 FROM user_cohorts WHERE id='direct-stores'").fetchone() is None
    assert conn.execute("SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id='direct-stores'").fetchone()[0] == 0
    # 真实自定义分群不受影响
    assert conn.execute("SELECT 1 FROM user_cohorts WHERE id='legacy-key-stores'").fetchone() is not None

    list_by_id = {c["id"]: c for c in _cohorts.list_cohorts(conn, entity_type="store")}
    assert list_by_id["direct-stores"]["record_count"] == 3
    assert set(list_by_id["direct-stores"]["store_codes"]) == {"YC-SH01", "MSCD002", "MSCD003"}
    recs_after_sync = _cohorts.get_cohort_records(conn, "direct-stores")
    assert recs_after_sync["total"] == 3
    assert {r["store_code"] for r in recs_after_sync["records"]} == {"YC-SH01", "MSCD002", "MSCD003"}
    detail_after_sync = _cohorts.get_cohort_detail(conn, "direct-stores")
    assert detail_after_sync["record_count"] == 3

    # Phase 3: 模拟已污染生产库（segments.direct-stores 已为 is_system=1 但残留 1 行 manual 影子行），不重跑同步直接查 API
    with conn:
        conn.execute(
            """
            INSERT INTO user_cohorts(id, name, kind, entity_type, cohort_mode, record_count)
            VALUES ('direct-stores', '直营门店', 'custom', 'store', 'manual', 1)
            """
        )
        conn.execute(
            """
            INSERT INTO user_cohort_records(cohort_id, record_key, store_code, store_name, region)
            VALUES ('direct-stores', 'YC-SH01', 'YC-SH01', '武汉001旗舰店', '华中区')
            """
        )
    vk_before = _cohorts.get_cohort_version_key(conn, "direct-stores")
    assert vk_before is not None and vk_before[2] == 3
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    app = web.create_app(db_path=legacy_v7, export_path=tmp_path / "exp_shadow.json")
    tc = app.test_client()

    r_recs = tc.get("/api/v1/user-cohorts/direct-stores/records")
    assert r_recs.status_code == 200
    body_recs = r_recs.get_json()
    assert body_recs["total"] == 3
    assert {r["store_code"] for r in body_recs["records"]} == {"YC-SH01", "MSCD002", "MSCD003"}

    r_det = tc.get("/api/v1/user-cohorts/direct-stores")
    assert r_det.status_code == 200
    assert r_det.get_json()["cohort"]["record_count"] == 3

    # 确认影子行已被自动清除
    conn_chk = db.connect(legacy_v7)
    assert conn_chk.execute("SELECT 1 FROM user_cohorts WHERE id='direct-stores'").fetchone() is None
    assert conn_chk.execute("SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id='direct-stores'").fetchone()[0] == 0
    assert conn_chk.execute("SELECT 1 FROM user_cohorts WHERE id='legacy-key-stores'").fetchone() is not None
    conn_chk.close()


def test_import_order_group_links_persists_links_filters_staff_unionid_and_prioritizes_store(tmp_path, monkeypatch):
    import openpyxl

    # 构造隔离测试环境：2 家在网门店、3 位车主、3 台车、3 个企微客户群、scrm_cache（含客户微信与员工微信）
    contacts_json = tmp_path / "store_directory.json"
    contacts_json.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {
                        "code": "S_WH",
                        "name": "武汉云驰光谷用户中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "status": "active",
                    },
                    {
                        "code": "S_SH",
                        "name": "上海云驰浦东用户中心",
                        "region": "华东区",
                        "province": "上海市",
                        "city": "上海市",
                        "status": "active",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    timeout_db = tmp_path / "timeout.db"
    tconn = sqlite3.connect(str(timeout_db))
    tconn.executescript(
        """
        CREATE TABLE chat_store (
            room_id TEXT PRIMARY KEY,
            store TEXT, raw_store TEXT, theater TEXT, group_name TEXT,
            create_time TEXT, in_robot INTEGER, owner_id TEXT, owner_name TEXT,
            owner_dept TEXT, member_count INTEGER
        );
        CREATE TABLE timeout_event (store TEXT);
        CREATE TABLE employee (userid TEXT PRIMARY KEY, name TEXT);
        INSERT INTO chat_store VALUES
            ('wr_order_1', '上海云驰浦东用户中心', '上海云驰浦东用户中心', '华东区', '100001张三服务群', '2026-12-01 10:00:00', 1, 'emp1', '销售甲', '', 6),
            ('wr_order_2', '武汉云驰光谷用户中心', '武汉云驰光谷用户中心', '华中区', '100002李四服务群', '2026-12-02 10:00:00', 1, 'emp1', '销售甲', '', 5),
            ('wr_order_3', '武汉云驰光谷用户中心', '武汉云驰光谷用户中心', '华中区', '100003王五服务群', '2026-12-03 10:00:00', 0, 'emp2', '销售乙', '', 4);
        INSERT INTO employee VALUES ('emp1', '销售甲');
        """
    )
    tconn.commit()
    tconn.close()

    scrm_db = tmp_path / "scrm_cache.sqlite3"
    sconn = sqlite3.connect(str(scrm_db))
    sconn.executescript(
        """
        CREATE TABLE scrm_follow (
            external_userid TEXT, userid TEXT, name TEXT, type INTEGER, gender INTEGER,
            unionid TEXT, corp_name TEXT, remark TEXT, remark_mobiles TEXT, is_del INTEGER
        );
        CREATE TABLE scrm_group_member (chat_id TEXT, userid TEXT, type INTEGER);
        INSERT INTO scrm_follow VALUES
            ('wm_cust_1', 'emp1', '张三微信', 1, 1, 'u_cust_1', '', '', '', 0),
            ('wm_staff_multi', 'emp1', '师杰', 1, 1, 'u_staff_multi', '', '', '', 0),
            ('wm_staff_kw', 'emp2', '云驰直营店-小王', 1, 1, 'u_staff_kw', '', '', '', 0);
        INSERT INTO scrm_group_member VALUES
            ('wr_order_1', 'wm_cust_1', 2),
            ('wr_order_2', 'wm_staff_multi', 2),
            ('wr_order_3', 'wm_staff_multi', 2),
            ('wr_order_3', 'wm_staff_kw', 2);
        """
    )
    sconn.commit()
    sconn.close()

    db_file = tmp_path / "groups_ogl.sqlite3"
    conn = db.connect(db_file)
    engine.sync_contacts(conn, contacts_export=contacts_json)
    now = "2026-12-30 12:00:00"
    with conn:
        conn.executemany(
            "INSERT INTO owner_profiles(owner_id, customer_name, owner_type, customer_type, vehicle_count, updated_at) VALUES (?, ?, 'personal', '个人', 1, ?)",
            [("O1", "张三", now), ("O2", "李四", now), ("O3", "王五", now)],
        )
        conn.executemany(
            "INSERT INTO vehicle_attribution(vin, owner_id, user_id, target_code, delivery_date, data_type, updated_at) VALUES (?, ?, ?, ?, '2026-12-01', '客户', ?)",
            [
                ("LDP_VIN_001", "O1", "O1", "S_WH", now),
                ("LDP_VIN_002", "O2", "O2", "S_WH", now),
                ("LDP_VIN_003", "O3", "O3", "S_SH", now),
            ],
        )
        conn.executemany(
            "INSERT INTO owner_vehicles(owner_id, vin, role, is_non_customer, updated_at) VALUES (?, ?, 'owner_user', 0, ?)",
            [("O1", "LDP_VIN_001", now), ("O2", "LDP_VIN_002", now), ("O3", "LDP_VIN_003", now)],
        )

    # 初始同步：3 个群均无关联车架号与车主，wr_order_1 按原始店归上海
    engine.sync_mappings_and_groups(conn, timeout_db_path=timeout_db, scrm_cache_path=scrm_db)
    g1_before = conn.execute("SELECT target_code, linked_vins_json, linked_owners_json FROM group_assignments WHERE room_id='wr_order_1'").fetchone()
    assert g1_before["target_code"] == "S_SH"
    assert json.loads(g1_before["linked_vins_json"]) == []

    # 构造 Excel（含 1 位真实客户 unionid + 2 行重复员工 unionid + 1 位带门店关键词员工 unionid）
    xlsx_path = tmp_path / "order_links.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["订单号", "订单vin", "车主id", "群id", "客户微信unionid", "群创建时间"])
    ws.append(["100001", "LDP_VIN_001", "O1", "wr_order_1", "u_cust_1", "2026/12/01 10:00:00"])
    ws.append(["100002", "LDP_VIN_002", "O2", "wr_order_2", "u_staff_multi", "2026/12/02 10:00:00"])
    ws.append(["100003", "LDP_VIN_003", "O3", "wr_order_3", "u_staff_kw", "2026/12/03 10:00:00"])
    ws.append(["100004", "LDP_VIN_004", "O4", "wr_order_4", "u_staff_multi", "2026/12/04 10:00:00"])
    wb.save(xlsx_path)

    res = engine.import_order_group_links(
        conn,
        xlsx_path,
        actor="测试管理员",
        actor_role="admin",
        timeout_db_path=timeout_db,
        scrm_cache_path=scrm_db,
    )
    assert res["rows_imported"] == 4
    assert res["matched_groups"] == 3
    assert res["groups_newly_linked_vin"] == 3
    assert res["owners_newly_linked_group"] == 3
    # 仅 O1 的真实单客户 unionid 补齐企微账号，重复员工号与门店关键词员工号均被过滤
    assert res["owners_newly_linked_ewid"] == 1

    # wr_order_1 按订单车架号直连从上海纠偏为武汉光谷
    g1_after = conn.execute("SELECT target_code, method, linked_vins_json, linked_owners_json FROM group_assignments WHERE room_id='wr_order_1'").fetchone()
    assert g1_after["target_code"] == "S_WH"
    assert g1_after["method"] == "vehicle_attr"
    assert [x["vin"] for x in json.loads(g1_after["linked_vins_json"])] == ["LDP_VIN_001"]
    assert json.loads(g1_after["linked_owners_json"]) == ["O1"]

    o1 = conn.execute("SELECT linked_group_count, ewid_source, external_userids_json FROM owner_profiles WHERE owner_id='O1'").fetchone()
    o2 = conn.execute("SELECT linked_group_count, ewid_source FROM owner_profiles WHERE owner_id='O2'").fetchone()
    o3 = conn.execute("SELECT linked_group_count, ewid_source FROM owner_profiles WHERE owner_id='O3'").fetchone()
    assert o1["linked_group_count"] == 1 and o1["ewid_source"] == "order_group"
    assert json.loads(o1["external_userids_json"]) == ["wm_cust_1"]
    assert o2["linked_group_count"] == 1 and o2["ewid_source"] == "none"
    assert o3["linked_group_count"] == 1 and o3["ewid_source"] == "none"
    assert ops.owner_stats(conn)["ewid_linked"] == 1

    # 再次全量同步不丢失已导入的订单群关联
    engine.sync_mappings_and_groups(conn, timeout_db_path=timeout_db, scrm_cache_path=scrm_db)
    o1_again = conn.execute("SELECT linked_group_count, ewid_source FROM owner_profiles WHERE owner_id='O1'").fetchone()
    assert o1_again["linked_group_count"] == 1 and o1_again["ewid_source"] == "order_group"
    conn.close()

    # 测试 REST API 权限与上传接口
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("LANXIN_TIMEOUT_DB_PATH", str(timeout_db))
    monkeypatch.setenv("LANXIN_SCRM_CACHE_DB_PATH", str(scrm_db))
    monkeypatch.setenv("GROUPS_DEV_ROLE", "readonly_admin")
    app = web.create_app(db_path=db_file, export_path=tmp_path / "exp_ogl.json")
    tc = app.test_client()
    r403 = tc.post(
        "/api/v1/groups/import-order-links",
        data={"file": (io.BytesIO(xlsx_path.read_bytes()), "order_links.xlsx")},
        content_type="multipart/form-data",
    )
    assert r403.status_code == 403

    monkeypatch.setenv("GROUPS_DEV_ROLE", "supervisor")
    assert tc.post(
        "/api/v1/groups/import-order-links",
        data={"file": (io.BytesIO(xlsx_path.read_bytes()), "order_links.xlsx")},
        content_type="multipart/form-data",
    ).status_code == 403

    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    r200 = tc.post(
        "/api/v1/groups/import-order-links",
        data={"file": (io.BytesIO(xlsx_path.read_bytes()), "order_links.xlsx")},
        content_type="multipart/form-data",
    )
    assert r200.status_code == 200
    body = r200.get_json()
    assert body["ok"] is True
    assert body["result"]["rows_imported"] == 4


def test_import_group_member_owner_csv_links_cleanly_and_blocks_staff_pollution(tmp_path):
    contacts_json = tmp_path / "store_directory.json"
    contacts_json.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {"code": "S_ZZ", "name": "郑州威佳云驰用户中心", "region": "华中区", "province": "河南省", "city": "郑州市", "status": "active"},
                    {"code": "S_SH", "name": "上海云驰浦东用户中心", "region": "华东区", "province": "上海市", "city": "上海市", "status": "active"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    timeout_db = tmp_path / "timeout.db"
    tconn = sqlite3.connect(str(timeout_db))
    tconn.executescript(
        """
        CREATE TABLE chat_store (
            room_id TEXT PRIMARY KEY,
            store TEXT, raw_store TEXT, theater TEXT, group_name TEXT,
            create_time TEXT, in_robot INTEGER, owner_id TEXT, owner_name TEXT,
            owner_dept TEXT, member_count INTEGER
        );
        CREATE TABLE timeout_event (store TEXT);
        INSERT INTO chat_store VALUES
            ('wr_m1', '上海云驰浦东用户中心', '上海云驰浦东用户中心', '华东区', '009792余小国先生YC-X5专属服务群TR037971', '2026-12-01 10:00:00', 1, 'e1', '销售', '', 6),
            ('wr_m2', '郑州威佳云驰用户中心', '郑州威佳云驰用户中心', '华中区', '817张翀云驰专属服务群SM009683', '2026-12-02 10:00:00', 1, 'e1', '销售', '', 5),
            ('wr_m3', '郑州威佳云驰用户中心', '郑州威佳云驰用户中心', '华中区', 'YC-7张翀专属服务群SM009683', '2026-12-03 10:00:00', 1, 'e1', '销售', '', 5),
            ('wr_m4', '郑州威佳云驰用户中心', '郑州威佳云驰用户中心', '华中区', '张翀老师YC-7-009683', '2026-12-04 10:00:00', 0, 'e1', '销售', '', 4),
            ('wr_m5', '上海云驰浦东用户中心', '上海云驰浦东用户中心', '华东区', 'YC-9泽总云驰专属群PM002219', '2026-12-05 10:00:00', 1, 'e1', '销售', '', 4);
        """
    )
    tconn.commit()
    tconn.close()

    db_file = tmp_path / "groups_gmol.sqlite3"
    conn = db.connect(db_file)
    engine.sync_contacts(conn, contacts_export=contacts_json)
    now = "2026-12-30 12:00:00"
    with conn:
        conn.executemany(
            "INSERT INTO owner_profiles(owner_id, customer_name, owner_type, customer_type, vehicle_count, updated_at) VALUES (?, ?, 'personal', '个人', 1, ?)",
            [
                ("O_YU", "余小国", now),
                ("O_ZC", "张翀", now),
                ("O_STAFF", "猛男座驾", now),
                ("O_FRIEND", "黄静", now),
            ],
        )
        conn.executemany(
            "INSERT INTO vehicle_attribution(vin, owner_id, user_id, target_code, delivery_date, data_type, updated_at) VALUES (?, ?, ?, ?, '2026-12-01', '客户', ?)",
            [
                ("LDP22H967TR037971", "O_YU", "O_YU", "S_ZZ", now),
                ("LDP29H920SM009683", "O_ZC", "O_ZC", "S_ZZ", now),
                ("LDP29H920SM005572", "O_STAFF", "O_STAFF", "S_SH", now),
                ("LDP29H920RM003798", "O_FRIEND", "O_FRIEND", "S_SH", now),
            ],
        )
        conn.executemany(
            "INSERT INTO owner_vehicles(owner_id, vin, role, is_non_customer, updated_at) VALUES (?, ?, 'owner_user', 0, ?)",
            [
                ("O_YU", "LDP22H967TR037971", now),
                ("O_ZC", "LDP29H920SM009683", now),
                ("O_STAFF", "LDP29H920SM005572", now),
                ("O_FRIEND", "LDP29H920RM003798", now),
            ],
        )

    engine.sync_mappings_and_groups(conn, timeout_db_path=timeout_db)

    csv_path = tmp_path / "group_member_owners.csv"
    csv_path.write_text(
        "\n".join(
            [
                "群名称,群id,车主id,,,",
                "009792余小国先生YC-X5专属服务群TR037971,wr_m1,O_YU,,,",
                # O_STAFF 出现在 4 个无关群里，应被跨群员工规则全部过滤
                "009792余小国先生YC-X5专属服务群TR037971,wr_m1,O_STAFF,,,",
                "817张翀云驰专属服务群SM009683,wr_m2,O_STAFF,,,",
                "YC-7张翀专属服务群SM009683,wr_m3,O_STAFF,,,",
                "YC-9泽总云驰专属群PM002219,wr_m5,O_STAFF,,,",
                # O_ZC 出现在 3 个群，但 3 个群名均命中其 VIN 尾号/姓名，应全部保留
                "817张翀云驰专属服务群SM009683,wr_m2,O_ZC,,,",
                "YC-7张翀专属服务群SM009683,wr_m3,O_ZC,,,",
                "张翀老师YC-7-009683,wr_m4,O_ZC,,,",
                # O_FRIEND 虽仅出现 1 次，但群名显式标注 PM002219 与其 RM003798 冲突，应跳过
                "YC-9泽总云驰专属群PM002219,wr_m5,O_FRIEND,,,",
            ]
        ),
        encoding="utf-8-sig",
    )

    res = engine.import_order_group_links(conn, csv_path, actor="测试管理员", timeout_db_path=timeout_db)
    assert res["mode"] == "group_member_owner"
    assert res["rows_imported"] == 9
    assert res["groups_newly_linked_vin"] == 4
    assert res["owners_newly_linked_group"] == 2  # O_YU 与 O_ZC；O_STAFF 与 O_FRIEND 均未污染

    g1 = conn.execute("SELECT target_code, linked_vins_json, linked_owners_json FROM group_assignments WHERE room_id='wr_m1'").fetchone()
    assert g1["target_code"] == "S_ZZ"  # 车辆归属优先从上海纠偏为郑州
    assert [x["vin"] for x in json.loads(g1["linked_vins_json"])] == ["LDP22H967TR037971"]
    assert json.loads(g1["linked_owners_json"]) == ["O_YU"]

    g5 = conn.execute("SELECT linked_vins_json, linked_owners_json FROM group_assignments WHERE room_id='wr_m5'").fetchone()
    assert json.loads(g5["linked_vins_json"]) == []
    assert json.loads(g5["linked_owners_json"]) == []

    o_zc = conn.execute("SELECT linked_group_count FROM owner_profiles WHERE owner_id='O_ZC'").fetchone()
    o_staff = conn.execute("SELECT linked_group_count FROM owner_profiles WHERE owner_id='O_STAFF'").fetchone()
    o_friend = conn.execute("SELECT linked_group_count FROM owner_profiles WHERE owner_id='O_FRIEND'").fetchone()
    assert o_zc["linked_group_count"] == 3
    assert o_staff["linked_group_count"] == 0
    assert o_friend["linked_group_count"] == 0
    conn.close()


def test_entity_management_routes_three_entities_and_layout_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校验「实体管理」升级（/entities + 三预置实体切换 + 顶栏 .ds-nav 高亮 + 1360px/24px/56px 统一版式 + 零冗余胶囊/四不写）。"""
    import re as _re

    src = _seed_sample_sources(tmp_path)
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_ent.sqlite3")
    dms_files = _build_dms_three_tables(tmp_path / "dms_ent")
    db_file = tmp_path / "groups_ent.sqlite3"
    exp_file = tmp_path / "store_groups_ent.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    for url, expect_heading in (
        ("/entities", "实体管理 · 门店档案"),
        ("/entities?entity=store", "实体管理 · 门店档案"),
        ("/entities?entity=person", "实体管理 · 车主档案"),
        ("/entities?entity=vehicle", "实体管理 · 车辆档案"),
        ("/stores", "实体管理 · 门店档案"),
        ("/owners", "实体管理 · 车主档案"),
        ("/vehicles", "实体管理 · 车辆档案"),
    ):
        resp = tc.get(url)
        assert resp.status_code == 200, f"{url} returned {resp.status_code}"
        html = resp.get_data(as_text=True)
        assert expect_heading in html
        assert "店 · 门店实体" in html and "主键：门店编码" in html
        assert "人 · 车主实体" in html and "主键：客户编号" in html
        assert "车 · 车辆实体" in html and "主键：VIN" in html
        assert 'class="mg-entity-tab-heading"' in html
        assert "flex-wrap: wrap; align-items: center; gap: 6px 8px;" in html
        assert ".mg-entity-tab-heading { display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; flex: none; }" in html
        nav_m = _re.search(r'<nav class="ds-nav"[^>]*>(.*?)</nav>', html, _re.S)
        assert nav_m is not None
        assert 'href="/entities" class="cur"' in nav_m.group(1)
        assert "实体管理" in nav_m.group(1)
        assert "档案底表" not in html
        assert "mg-role-pill" not in html
        assert "--ds-page-max: 1360px;" in html
        assert "--ds-page-pad: 24px;" in html
        assert "--ant-header-height: 56px;" in html
        assert 'class="ant-page-header-sub"' not in html
        assert "" not in html and "" not in html


def test_dms_sync_110_standard_stores_sole_authority_and_mapping_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校验「店」实体唯一权威数据源约束：
    1. DMS 中出现的新原始门店绝不在 canonical_stores 衍生非联络人标准门店；
    2. 新出现的未匹配 DMS 原始门店自动进入 store_mappings 待关联池（保留 raw_code）；
    3. 在门店关联中人工指派至标准店后，立即回填车辆/车主归属并汇总至标准门店 vehicle_count/owner_count/aliases，
       再次 full_sync 后映射持久化不回退。"""
    import openpyxl

    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_auth.sqlite3")
    dms_dir = tmp_path / "dms_auth"
    dms_dir.mkdir(parents=True, exist_ok=True)

    vf_path = dms_dir / "vehicle_files.xlsx"
    wb_vf = openpyxl.Workbook()
    ws_vf = wb_vf.active
    ws_vf.append(["VIN", "车牌号", "品牌", "售后车系", "车系", "车型", "基础车型", "销售车型", "颜色", "生产日期", "销售渠道", "车辆性质", "所属门店编码", "所属门店", "交付门店编码", "交付门店", "交付日期"])
    ws_vf.append(["LDP29H00000088001", "鄂A88001", "云驰", "YC-9", "YC-9", "YC-9增程版", "YC-9", "YC-9", "黑", "2026-01-01", "直营", "客户", "YC-SH01", "武汉001旗舰店", "YC-SH01", "武汉001旗舰店", "2026-02-01"])
    ws_vf.append(["LDP29H00000088002", "浙B88002", "云驰", "YC-7", "YC-7", "YC-7版", "YC-7", "YC-7", "灰", "2026-01-05", "代理", "客户", "DMSNEW888", "DMS新开测试授权店", "DMSNEW888", "DMS新开测试授权店", "2026-02-10"])
    wb_vf.save(vf_path)

    ci_path = dms_dir / "customer_info.xlsx"
    wb_ci = openpyxl.Workbook()
    ws_ci = wb_ci.active
    ws_ci.append(["客户编号", "客户姓名", "联系电话", "客户类型", "性别", "省市", "客户地址"])
    ws_ci.append(["CUST_8801", "王测试", "13800088001", "个人", "男", "湖北省武汉市", "光谷大道1号"])
    ws_ci.append(["CUST_8802", "李测试", "13800088002", "个人", "女", "浙江省宁波市", "大庆北路2号"])
    wb_ci.save(ci_path)

    rel_path = dms_dir / "relations.xlsx"
    wb_rel = openpyxl.Workbook()
    ws_rel = wb_rel.active
    ws_rel.append(["VIN", "车主ID", "车主姓名", "车主电话", "用车人ID", "用车人姓名", "用车人电话", "数据类型", "所属门店编码", "所属门店名称", "交付门店编码", "交付门店名称", "交付日期"])
    ws_rel.append(["LDP29H00000088001", "CUST_8801", "王测试", "13800088001", "CUST_8801", "王测试", "13800088001", "客户车辆", "YC-SH01", "武汉001旗舰店", "YC-SH01", "武汉001旗舰店", "2026-02-01"])
    ws_rel.append(["LDP29H00000088002", "CUST_8802", "李测试", "13800088002", "CUST_8802", "李测试", "13800088002", "客户车辆", "DMSNEW888", "DMS新开测试授权店", "DMSNEW888", "DMS新开测试授权店", "2026-02-10"])
    wb_rel.save(rel_path)

    db_file = tmp_path / "groups_110auth.sqlite3"
    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        vehicle_files_xlsx_path=vf_path,
        customer_info_xlsx_path=ci_path,
        relations_xlsx_path=rel_path,
        reset_from_dms=True,
    )

    all_store_codes = {r["code"] for r in conn.execute("SELECT code FROM canonical_stores")}
    assert all_store_codes == {"YC-SH01", "MSCZJS005", "MSCSCS001", "MSCOUT999"}
    assert "DMSNEW888" not in all_store_codes

    mp = conn.execute("SELECT * FROM store_mappings WHERE raw_name = 'DMS新开测试授权店'").fetchone()
    assert mp is not None
    assert mp["status"] == "pending"
    assert mp["raw_code"] == "DMSNEW888"
    v2_before = conn.execute("SELECT target_code FROM vehicle_attribution WHERE vin = 'LDP29H00000088002'").fetchone()
    assert v2_before["target_code"] is None

    ops.set_store_mapping(conn, raw_name="DMS新开测试授权店", target_code="MSCZJS005", status="mapped", actor="管理员")
    v2_after = conn.execute("SELECT target_code FROM vehicle_attribution WHERE vin = 'LDP29H00000088002'").fetchone()
    assert v2_after["target_code"] == "MSCZJS005"
    o2_after = conn.execute("SELECT primary_store_code FROM owner_profiles WHERE owner_id = 'CUST_8802'").fetchone()
    assert o2_after["primary_store_code"] == "MSCZJS005"
    st_map = {s["code"]: s for s in ops.list_stores(conn, status="active")}
    assert st_map["MSCZJS005"]["vehicle_count"] == 1
    assert st_map["MSCZJS005"]["owner_count"] == 1
    assert "DMS新开测试授权店" in st_map["MSCZJS005"]["aliases"]

    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        vehicle_files_xlsx_path=vf_path,
        customer_info_xlsx_path=ci_path,
        relations_xlsx_path=rel_path,
        reset_from_dms=True,
    )
    assert conn.execute("SELECT target_code FROM vehicle_attribution WHERE vin = 'LDP29H00000088002'").fetchone()["target_code"] == "MSCZJS005"
    assert {r["code"] for r in conn.execute("SELECT code FROM canonical_stores")} == {"YC-SH01", "MSCZJS005", "MSCSCS001", "MSCOUT999"}
    conn.close()


def test_five_role_rbac_supervisor_region_scope_store_isolation_and_user_summary_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全面验证 Stage 2 五级权限（admin / readonly_admin / supervisor / store / user）与真实 lanxin_auth policy 联动。"""
    try:
        from lanxin_auth import policy as auth_policy
        from lanxin_auth.core import Authenticator
    except ImportError:
        sibling = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
        if sibling.is_dir():
            monkeypatch.syspath_prepend(str(sibling))
            from lanxin_auth import policy as auth_policy
            from lanxin_auth.core import Authenticator
        else:
            pytest.skip("lanxin_auth not available")

    src = _seed_sample_sources(tmp_path)
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_rbac5.sqlite3")
    dms_files = _build_dms_three_tables(tmp_path / "dms_rbac5")
    db_file = tmp_path / "groups_rbac5.sqlite3"
    exp_file = tmp_path / "store_groups_rbac5.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    ops.set_store_mapping(conn, raw_name="待分配历史门店A", status="pending", actor="admin")
    ops.set_store_mapping(conn, raw_name="华东已映射旧店B", target_code="MSCZJS005", status="mapped", actor="admin")
    ops.create_segment(conn, slug="east-only-seg", name="华东专属分群", store_codes=["MSCZJS005"], actor="admin")
    export.export_payload(conn, exp_file)
    conn.close()

    pol_file = tmp_path / "permissions-policy.json"
    auth_policy.save_account_binding(str(pol_file), "sup_hz", regions=["华中区"])
    auth_policy.save_account_binding(
        str(pol_file), "store_wh", store_codes=["YC-SH01"], use_template_apps=False, custom_apps=["groups"]
    )
    auth_policy.save_account_binding(
        str(pol_file), "store_empty", store_codes=[], use_template_apps=False, custom_apps=["groups"]
    )
    auth_policy.save_account_binding(
        str(pol_file), "user_special", use_template_apps=False, custom_apps=["groups"]
    )

    secret = "s" * 48
    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "on")
    app = web.create_app(
        db_path=db_file,
        export_path=exp_file,
        auth_overrides={
            "mode": "on",
            "issuer": "https://sso.example.com",
            "client_id": "cid",
            "client_secret": "csec",
            "base_url": "https://groups.example.com",
            "session_secret": secret,
            "policy_file": str(pol_file),
            "cookie_secure": False,
        },
    )
    auth: Authenticator = app.extensions["lanxin_auth"]

    def _cookie_client(username: str, display: str, role: str, *, ga: bool = False, gr: bool = False):
        now_ts = int(auth.cfg.clock())
        tok = auth._sign({
            "app": auth.cfg.app_name,
            "sub": f"sub-{username}",
            "name": username,
            "dn": display,
            "em": "",
            "role": role,
            "ga": ga,
            "gr": gr,
            "ap": [],
            "iat": now_ts - 5,
            "exp": now_ts + 3600,
        })
        c = app.test_client()
        c.set_cookie(auth.cfg.cookie_name, tok, domain="localhost")
        return c

    same_origin = {"Origin": "https://groups.example.com", "Accept": "application/json"}

    # 1) 模板系统准入拦截：未特批的 store / user 无法进入 groups（403）
    c_store_def = _cookie_client("store_default", "默认门店账号", "store")
    assert c_store_def.get("/entities", headers={"Accept": "application/json"}).status_code == 403
    c_user_def = _cookie_client("user_default", "默认普通用户", "user")
    assert c_user_def.get("/entities", headers={"Accept": "application/json"}).status_code == 403

    # 2) supervisor（华中区）：全国可读，仅华中区可写，跨区/系统分群/通知管理/全局同步全 403
    c_sup = _cookie_client("sup_hz", "华中督导", "supervisor")
    assert c_sup.get("/entities").status_code == 200
    assert c_sup.get("/owners").status_code == 200
    assert c_sup.get("/vehicles").status_code == 200
    assert c_sup.get("/notifications").status_code == 403
    assert c_sup.get("/api/notifications/rules", headers=same_origin).status_code == 403
    assert "通知管理" not in c_sup.get("/entities").get_data(as_text=True)
    assert c_sup.post("/api/v1/sync", headers=same_origin).status_code == 403
    assert c_sup.post("/api/v1/owners/sync-from-dms", json={}, headers=same_origin).status_code == 403
    assert c_sup.post("/api/v1/user-cohorts/migrate-nss", json={}, headers=same_origin).status_code == 403

    sup_map_html = c_sup.get("/mappings").get_data(as_text=True)
    assert "非本区只读" in sup_map_html
    m_json = json.loads(
        sup_map_html.split('<script id="mg-active-stores-json" type="application/json">', 1)[1].split("</script>", 1)[0]
    )
    assert {s["code"] for s in m_json} == {"YC-SH01"}

    assert c_sup.post(
        "/api/v1/mappings",
        json={"raw_name": "待分配历史门店A", "target_code": "MSCZJS005", "status": "mapped"},
        headers=same_origin,
    ).status_code == 403
    assert c_sup.post(
        "/api/v1/mappings",
        json={"raw_name": "华东已映射旧店B", "target_code": "YC-SH01", "status": "mapped"},
        headers=same_origin,
    ).status_code == 403
    assert c_sup.post(
        "/api/v1/mappings",
        json={"raw_name": "待分配历史门店A", "target_code": "YC-SH01", "status": "mapped"},
        headers=same_origin,
    ).status_code == 200

    assert c_sup.post(
        "/api/v1/segments",
        json={"slug": "sup-bad-east", "name": "越权华东分群", "store_codes": ["MSCZJS005"]},
        headers=same_origin,
    ).status_code == 403
    assert c_sup.post(
        "/api/v1/segments",
        json={"slug": "sup-bad-mix", "name": "越权跨区分群", "store_codes": ["YC-SH01", "MSCZJS005"]},
        headers=same_origin,
    ).status_code == 403
    assert c_sup.put("/api/v1/segments/east-only-seg", json={"name": "篡改他区"}, headers=same_origin).status_code == 403
    assert c_sup.delete("/api/v1/segments/east-only-seg", headers=same_origin).status_code == 403
    assert c_sup.delete("/api/v1/segments/direct-stores", headers=same_origin).status_code == 403
    assert c_sup.post(
        "/api/v1/segments",
        json={"slug": "sup-hz-ok", "name": "华中重点店", "store_codes": ["YC-SH01"]},
        headers=same_origin,
    ).status_code == 201
    assert c_sup.put(
        "/api/v1/segments/sup-hz-ok",
        json={"name": "华中重点店改", "store_codes": ["YC-SH01"]},
        headers=same_origin,
    ).status_code == 200
    assert c_sup.delete("/api/v1/segments/sup-hz-ok", headers=same_origin).status_code == 200

    assert c_sup.post(
        "/api/v1/user-cohorts",
        json={"name": "越权全国车主", "entity_type": "person", "cohort_mode": "filter", "filters": {}},
        headers=same_origin,
    ).status_code == 403
    assert c_sup.post(
        "/api/v1/user-cohorts",
        json={"name": "越权华东车主", "entity_type": "person", "cohort_mode": "filter", "filters": {"region": "华东区"}},
        headers=same_origin,
    ).status_code == 403
    r_sup_flt = c_sup.post(
        "/api/v1/user-cohorts",
        json={"name": "华中VIP车主", "entity_type": "person", "cohort_mode": "filter", "filters": {"region": "华中区"}},
        headers=same_origin,
    )
    assert r_sup_flt.status_code == 201
    sup_flt_id = r_sup_flt.get_json()["cohort"]["id"]
    assert c_sup.delete(f"/api/v1/user-cohorts/{sup_flt_id}", headers=same_origin).status_code == 200

    cross_csv = "VIN码,标签\nLDP29H00000010002,华东车越权\n".encode("utf-8-sig")
    assert c_sup.post(
        "/api/v1/user-cohorts",
        data={"entity_type": "vehicle", "name": "越权车群", "custom_file": (io.BytesIO(cross_csv), "cross.csv")},
        content_type="multipart/form-data",
        headers={"Origin": "https://groups.example.com"},
    ).status_code == 403
    own_csv = "VIN码,标签\nLDP29H00000010001,华中车合规\n".encode("utf-8-sig")
    r_sup_up = c_sup.post(
        "/api/v1/user-cohorts",
        data={"entity_type": "vehicle", "name": "华中车群", "custom_file": (io.BytesIO(own_csv), "own.csv")},
        content_type="multipart/form-data",
        headers={"Origin": "https://groups.example.com"},
    )
    assert r_sup_up.status_code == 201
    assert c_sup.post(
        "/api/v1/user-cohorts/default-delivery/import",
        json={"records": [{"vin": "LDP29H00000010001"}]},
        headers=same_origin,
    ).status_code == 403

    # 3) store（特批进入 + 绑定 YC-SH01）：严格行级隔离 + 零写入 + 隐藏通知管理
    c_st = _cookie_client("store_wh", "武汉店长", "store")
    r_st_list = c_st.get("/api/v1/stores")
    assert r_st_list.status_code == 200
    assert {s["code"] for s in r_st_list.get_json()["stores"]} == {"YC-SH01"}
    assert c_st.get("/stores/YC-SH01").status_code == 200
    assert c_st.get("/stores/MSCZJS005").status_code == 403
    assert c_st.get("/api/v1/stores/MSCZJS005", headers=same_origin).status_code == 403
    assert c_st.get("/owners/DMS_CUST_01").status_code == 200
    assert c_st.get("/owners/DMS_CORP_02").status_code == 403
    assert c_st.get("/vehicles/LDP29H00000010001").status_code == 200
    assert c_st.get("/vehicles/LDP29H00000010002").status_code == 403
    r_st_coh_recs = c_st.get("/api/v1/user-cohorts/base-vehicle-files/records")
    assert r_st_coh_recs.status_code == 200
    assert all(r["store_code"] == "YC-SH01" for r in r_st_coh_recs.get_json()["records"])
    assert c_st.get("/notifications").status_code == 403
    assert c_st.post("/api/v1/segments", json={"slug": "no", "name": "no"}, headers=same_origin).status_code == 403

    c_st_empty = _cookie_client("store_empty", "未绑店账号", "store")
    assert c_st_empty.get("/api/v1/stores").get_json()["count"] == 0
    assert c_st_empty.get("/api/v1/owners").get_json()["total"] == 0
    assert c_st_empty.get("/api/v1/vehicles").get_json()["total"] == 0
    assert "暂未绑定所属门店" in c_st_empty.get("/stores").get_data(as_text=True)

    # 4) user（特批进入）：仅门店汇总可读，禁看/禁导出单客与单车明细，禁入通知管理，零写入
    c_usr = _cookie_client("user_special", "普通汇总用户", "user")
    assert c_usr.get("/entities").status_code == 200
    assert c_usr.get("/stores").status_code == 200
    assert c_usr.get("/cohorts").status_code == 200
    assert c_usr.get("/api/v1/user-cohorts/base-store-directory/records").status_code == 200
    sd_usr = c_usr.get("/api/v1/stores/YC-SH01").get_json()["store"]
    assert sd_usr["vehicles_preview"] == [] and sd_usr["owners_preview"] == [] and sd_usr["linked_groups"] == []
    for denied_url in (
        "/owners",
        "/owners/DMS_CUST_01",
        "/owners/export.csv",
        "/api/v1/owners",
        "/vehicles",
        "/vehicles/LDP29H00000010001",
        "/vehicles/export.csv",
        "/api/v1/vehicles",
        "/api/v1/groups",
        "/cohorts?entity_type=person",
        "/cohorts?entity_type=vehicle",
        "/api/v1/user-cohorts/base-person-owners/records",
        "/api/v1/user-cohorts/base-vehicle-files/records",
        "/notifications",
    ):
        assert c_usr.get(denied_url, headers={"Accept": "application/json"}).status_code == 403, f"user should be 403 on {denied_url}"
    assert c_usr.post("/api/v1/mappings", json={"raw_name": "x", "target_code": "YC-SH01"}, headers=same_origin).status_code == 403

    # 5) readonly_admin：全国全量含 /notifications 只读，零写入
    c_ro = _cookie_client("ro_admin", "只读管理员", "readonly_admin", gr=True)
    assert c_ro.get("/entities").status_code == 200
    assert c_ro.get("/owners").status_code == 200
    assert c_ro.get("/vehicles").status_code == 200
    assert c_ro.get("/notifications").status_code == 200
    assert "通知管理" in c_ro.get("/entities").get_data(as_text=True)
    assert c_ro.post("/api/notifications/rules", json={"name": "no"}, headers=same_origin).status_code == 403
    assert c_ro.post("/api/v1/segments", json={"slug": "no", "name": "no"}, headers=same_origin).status_code == 403
    assert c_ro.post("/api/v1/sync", headers=same_origin).status_code == 403

    # 6) admin：全读写
    c_adm = _cookie_client("super_admin", "超级管理员", "admin", ga=True)
    assert c_adm.get("/notifications").status_code == 200
    assert c_adm.post(
        "/api/v1/mappings",
        json={"raw_name": "华东已映射旧店B", "target_code": "YC-SH01", "status": "mapped"},
        headers=same_origin,
    ).status_code == 200


def test_stage2_rename_no_manual_sync_overlay_toast_and_lanclaw_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Stage 2 四项平台升级：
    1. 全局更名为「兰芯智能保客」，零「云驰服务运营」残留；
    2. 全站页面零手动同步/刷新 UI 按钮，浏览器手动同步表单 403，后台服务令牌 API 正常；
    3. 操作反馈 flash 采用 .ant-alert-toast-auto 固定浮层底座（首帧不占文档流，防滚动跳动）；
    4. LanClaw 分群/待关联提醒卡片均携带结构化双按钮（primary + default）与 multi_url。"""
    import io

    src = _seed_sample_sources(tmp_path)
    v2_contacts = _seed_v2_contacts_db(tmp_path / "contacts_s2.sqlite3")
    dms_files = _build_dms_three_tables(tmp_path / "dms_s2")
    db_file = tmp_path / "groups_s2.sqlite3"
    exp_file = tmp_path / "store_groups_s2.json"

    conn = db.connect(db_file)
    engine.full_sync(
        conn,
        contacts_db=v2_contacts,
        reportdb_path=src["reportdb"],
        scrm_cache_path=src["scrm_cache"],
        timeout_db_path=src["timeout"],
        vehicle_files_xlsx_path=dms_files["vehicle_files"],
        customer_info_xlsx_path=dms_files["customer_info"],
        relations_xlsx_path=dms_files["customer_vehicles"],
        reset_from_dms=True,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_GROUPS", "off")
    monkeypatch.setenv("GROUPS_DEV_ROLE", "admin")
    monkeypatch.setenv("GROUPS_DB", str(db_file))
    monkeypatch.setenv("LANXIN_CONTACTS_DB_PATH", str(v2_contacts))
    monkeypatch.delenv("GROUPS_NOTIFY_RULES_FILE", raising=False)
    app = web.create_app(db_path=db_file, export_path=exp_file)
    tc = app.test_client()

    # 1) & 2) 全站主要页面检查：新品牌名、零旧名、零手动同步/刷新按钮
    for url in (
        "/entities",
        "/stores",
        "/owners",
        "/vehicles",
        "/mappings",
        "/cohorts?entity_type=store",
        "/cohorts?entity_type=person",
        "/cohorts?entity_type=vehicle",
        "/audit",
        "/notifications",
    ):
        resp = tc.get(url, follow_redirects=True)
        assert resp.status_code == 200, f"{url} -> {resp.status_code}"
        html = resp.get_data(as_text=True)
        assert "兰芯智能保客" in html
        assert "云驰服务运营" not in html
        for banned_ui in (
            "立即同步",
            "全量同步",
            "同步 DMS",
            "从 DMS 同步",
            'action="/sync"',
            'action="/owners/sync-dms"',
            "modal-sync-dms-owners",
            "modal-sync-dms-vehicles",
        ):
            assert banned_ui not in html, f"{url} unexpectedly contained {banned_ui}"

    # 浏览器手工同步表单禁止，后台 API 保持可用
    map_html = tc.get("/mappings").get_data(as_text=True)
    tok = _extract_csrf(map_html)
    assert tc.post("/sync", data={"_csrf": tok}).status_code == 403
    assert tc.post("/owners/sync-dms", data={"_csrf": tok}).status_code == 403
    assert tc.post("/api/v1/sync").status_code == 200

    # 3) 顶部 flash 反馈自动切换为不占文档流的浮层 Toast（.ant-alert-toast-auto + LanxinFeedback）
    r_upd = tc.post(
        "/mappings/update",
        data={
            "_csrf": tok,
            "raw_name": "云驰汽车拉萨体验中心",
            "target_code": "YC-SH01",
            "status": "mapped",
            "next": "/mappings",
        },
        follow_redirects=True,
    )
    assert r_upd.status_code == 200
    flash_html = r_upd.get_data(as_text=True)
    assert "ant-alert-toast-auto" in flash_html
    assert "data-ds-toast-auto" in flash_html
    assert "LanxinFeedback" in flash_html
    assert "已更新「云驰汽车拉萨体验中心」门店关联" in flash_html

    # 4) 通过统一 /cohorts 新建人实体分群时，LanClaw 卡片包含实体直链双按钮
    dir_file = tmp_path / "store_dir_s2.json"
    dir_file.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "YC-SH01",
                        "name": "武汉光谷用户中心",
                        "region": "华中区",
                        "status": "active",
                        "supervisor": {"name": "张督导", "phone": "13800138000", "open_id": "ou_sup_s2"},
                        "service_managers": [],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(dir_file))
    r_rule = tc.post(
        "/api/notifications/rules",
        json={
            "name": "分群变更卡片通知",
            "trigger_type": "segment_updated",
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["supervisor"],
            "title_template": "分群更新 · {分群名称}",
            "body_template": "操作人：{操作人}",
            "todo_summary_template": "查看分群：{分群名称}",
        },
    )
    assert r_rule.status_code == 200

    monkeypatch.setenv("LANXIN_LANCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("LANXIN_LANCLAW_TOKEN", "test-s2-token")
    sent_payloads: list[dict] = []

    def fake_open(req, timeout=15):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
        return io.BytesIO(json.dumps({"ok": True, "notify_ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    r_cohort = tc.post(
        "/cohorts/create-from-base",
        data={
            "_csrf": tok,
            "entity_type": "person",
            "name": "武汉VIP车主测试群",
            "region": "华中区",
        },
        follow_redirects=False,
    )
    assert r_cohort.status_code == 302
    assert len(sent_payloads) >= 1
    p0 = sent_payloads[0]
    btns = p0.get("buttons") or []
    assert len(btns) == 2
    assert btns[0]["label"] == "查看车主分群" and btns[0]["type"] == "primary"
    assert "/segments/cohorts?entity_type=person&cohort_id=" in btns[0]["url"]
    assert btns[1] == {
        "label": "查看实体管理",
        "url": "https://portal.example.invalid/segments/entities?entity=person",
        "type": "default",
    }
    card_actions = [el for el in ((p0.get("card") or {}).get("elements") or []) if el.get("tag") == "action"]
    assert card_actions and len(card_actions[0]["actions"]) == 2
    assert card_actions[0]["actions"][0]["text"]["content"] == "查看车主分群"
    assert card_actions[0]["actions"][1]["text"]["content"] == "查看实体管理"













