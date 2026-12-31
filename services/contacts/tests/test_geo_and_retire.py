"""省市区地理匹配、退网原因选填、总览大数移除及飞书「解析失败」状态专项测试。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lanxin_contacts import db, geo, ops, web  # noqa: E402


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in form HTML"
    return m.group(1)


def _fake_resolver_partial(phones: list[str]) -> dict[str, str]:
    """仅解析 181 开头手机号，模拟 139 开头手机号解析失败。"""
    return {p: f"ou_test_{p[-4:]}" for p in phones if p.startswith("181")}


# ---------------------------------------------------------------------- Item 1: geo.py 数据与算法
def test_divisions_dataset_coverage():
    divs = geo.load_divisions()
    assert len(divs) == 34

    # 四大直辖市均采用 {直辖市: {直辖市: [区县...]}}
    for muni in ("北京市", "天津市", "上海市", "重庆市"):
        assert muni in divs
        assert list(divs[muni].keys()) == [muni]
        assert len(divs[muni][muni]) >= 16

    # 五大自治区与港澳台均覆盖
    for prov in (
        "内蒙古自治区",
        "广西壮族自治区",
        "西藏自治区",
        "宁夏回族自治区",
        "新疆维吾尔自治区",
        "香港特别行政区",
        "澳门特别行政区",
        "台湾省",
    ):
        assert prov in divs
        assert len(divs[prov]) >= 2

    # 省直辖县级行政区划
    for county in ("仙桃市", "潜江市", "天门市", "神农架林区"):
        assert county in divs["湖北省"]
    assert "济源市" in divs["河南省"]
    for county in ("五指山市", "琼海市", "儋州市"):
        assert county in divs["海南省"]
    assert "石河子市" in divs["新疆维吾尔自治区"]

    # 直筒子市（不设区地级市）包含镇街
    assert "塘厦镇" in divs["广东省"]["东莞市"]
    assert "小榄镇" in divs["广东省"]["中山市"]

    # 国家级新区
    assert "天府新区" in divs["四川省"]["成都市"]
    assert "两江新区" in divs["重庆市"]["重庆市"]


@pytest.mark.parametrize(
    ("raw_p", "raw_c", "raw_d", "exp_p", "exp_c", "exp_d"),
    [
        ("湖北省", "武汉市", "江夏区", "湖北省", "武汉市", "江夏区"),
        (" 湖北 ", " 武汉 ", " 江夏 ", "湖北省", "武汉市", "江夏区"),
        ("北京", "朝阳区", "", "北京市", "北京市", "朝阳区"),
        ("北京", "", "朝阳", "北京市", "北京市", "朝阳区"),
        ("北京", "市辖区", "朝阳区", "北京市", "北京市", "朝阳区"),
        ("重庆市", "重庆城区", "两江新区", "重庆市", "重庆市", "两江新区"),
        ("重庆", "县", "丰都", "重庆市", "重庆市", "丰都县"),
        ("新疆", "乌鲁木齐", "水磨沟", "新疆维吾尔自治区", "乌鲁木齐市", "水磨沟区"),
        ("内蒙古", "呼伦贝尔", "鄂温克", "内蒙古自治区", "呼伦贝尔市", "鄂温克族自治旗"),
        ("广西", "南宁", "江南", "广西壮族自治区", "南宁市", "江南区"),
        ("宁夏", "银川", "贺兰", "宁夏回族自治区", "银川市", "贺兰县"),
        ("西藏", "拉萨", "城关", "西藏自治区", "拉萨市", "城关区"),
        ("浙江省", "杭州（元通）", "西湖区", "浙江省", "杭州市", "西湖区"),
        ("浙江省", "杭州(元通)", "西湖区", "浙江省", "杭州市", "西湖区"),
        ("四川", "凉山", "西昌", "四川省", "凉山彝族自治州", "西昌市"),
        ("四川", "凉山州", "西昌", "四川省", "凉山彝族自治州", "西昌市"),
        ("四川", "成都", "天府新区", "四川省", "成都市", "天府新区"),
        ("湖北", "省直辖县级行政区划", "仙桃市", "湖北省", "仙桃市", "仙桃市"),
        ("湖北", "仙桃", "", "湖北省", "仙桃市", "仙桃市"),
        ("河南", "济源", "", "河南省", "济源市", "济源市"),
        ("海南", "琼海", "", "海南省", "琼海市", "琼海市"),
        ("广东", "东莞", "塘厦", "广东省", "东莞市", "塘厦镇"),
        ("广东", "中山", "小榄", "广东省", "中山市", "小榄镇"),
        ("河南", "郑州", "管城区", "河南省", "郑州市", "管城回族区"),
        ("河南", "洛阳", "瀍河", "河南省", "洛阳市", "瀍河回族区"),
        ("香港", "香港", "中西区", "香港特别行政区", "香港岛", "中西区"),
        ("澳门", "", "氹仔", "澳门特别行政区", "澳门外岛", "嘉模堂区（氹仔）"),
        ("台湾", "台北", "大安", "台湾省", "台北市", "大安区"),
        ("", "武汉市", "江夏区", "湖北省", "武汉市", "江夏区"),
        ("湖北", "", "江夏区", "湖北省", "武汉市", "江夏区"),
    ],
)
def test_normalize_pcd_valid_variants(raw_p, raw_c, raw_d, exp_p, exp_c, exp_d):
    res = geo.normalize_pcd(raw_p, raw_c, raw_d)
    assert res.matched is True
    assert (res.province, res.city, res.district) == (exp_p, exp_c, exp_d)
    assert geo.is_valid_pcd(exp_p, exp_c, exp_d) is True


def test_normalize_pcd_historical_alias_and_errors():
    # 旧区名规范化：保定市 北区 -> 莲池区
    res_old = geo.normalize_pcd("河北省", "保定市", "北区")
    assert res_old.matched is True
    assert (res_old.province, res_old.city, res_old.district) == ("河北省", "保定市", "莲池区")
    assert res_old.warnings

    # 省市不匹配
    bad_city = geo.normalize_pcd("湖北省", "广州市", "天河区")
    assert bad_city.matched is False
    assert any("不属于" in w for w in bad_city.warnings)

    # 市区不匹配
    bad_dist = geo.normalize_pcd("湖北省", "武汉市", "朝阳区")
    assert bad_dist.matched is False
    assert any("不属于" in w for w in bad_dist.warnings)

    # 直辖市错填其他城市
    bad_muni = geo.normalize_pcd("北京市", "上海市", "浦东新区")
    assert bad_muni.matched is False

    # 未知省份
    bad_prov = geo.normalize_pcd("火星省", "未知市", "未知区")
    assert bad_prov.matched is False
    assert any("未识别的省份" in w for w in bad_prov.warnings)

    # 缺区县默认不通过，allow_partial=True 时通过
    partial = geo.normalize_pcd("湖北省", "武汉市", "")
    assert partial.matched is False
    partial_ok = geo.normalize_pcd("湖北省", "武汉市", "", allow_partial=True)
    assert partial_ok.matched is True
    assert (partial_ok.province, partial_ok.city, partial_ok.district) == ("湖北省", "武汉市", "")

    # 全空返回 matched=False 且无错误警告
    blank = geo.normalize_pcd("", "", "")
    assert blank.matched is False
    assert blank.warnings == []


def test_normalize_pcd_against_all_110_snapshot_stores():
    snapshot = Path(
        "/Users/i/.gemini/antigravity/brain/149e6c5c-f606-4bf7-9bc0-70927e009c87/scratch/bitable_after_110.ndjson"
    )
    if not snapshot.exists():
        pytest.skip("110-store local snapshot not available")
    rows = [json.loads(line) for line in snapshot.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 110
    for row in rows:
        fields = row.get("fields", row)
        res = geo.normalize_pcd(
            fields.get("门店省") or "",
            fields.get("门店市") or "",
            fields.get("门店区") or "",
        )
        assert res.matched is True, f"Failed for {fields.get('店代码')}: {res}"


def test_search_divisions():
    for q, exp_p, exp_d in (
        ("北京朝阳", "北京市", "朝阳区"),
        ("重庆两江", "重庆市", "两江新区"),
        ("东莞塘厦", "广东省", "塘厦镇"),
        ("湖北 江夏", "湖北省", "江夏区"),
    ):
        hits = geo.search_divisions(q)
        assert hits, f"Expected search hits for {q}"
        assert any(h["province"] == exp_p and h["district"] == exp_d for h in hits)


# ---------------------------------------------------------------------- Item 1 + Item 4: ops.py
def test_ops_geo_validation_and_batch_normalize(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 简写自动规范化
        s1, warns = ops.create_store(
            conn,
            code="GEO001",
            name="测试武汉店",
            region="华中区",
            province="湖北",
            city="武汉",
            district="江夏",
            actor="tester",
            actor_role="supervisor",
        )
        assert warns == []
        assert (s1["province"], s1["city"], s1["district"]) == ("湖北省", "武汉市", "江夏区")

        # 省市区不匹配必须拦截
        with pytest.raises(ops.ValidationError, match="省市区地理匹配失败"):
            ops.create_store(
                conn,
                code="GEO002",
                name="错误地址店",
                region="华中区",
                province="湖北省",
                city="广州市",
                district="天河区",
                actor="tester",
                actor_role="supervisor",
            )

        with pytest.raises(ops.ValidationError, match="省市区地理匹配失败"):
            ops.update_store(
                conn,
                "GEO001",
                name="测试武汉店",
                region="华中区",
                province="湖北省",
                city="武汉市",
                district="朝阳区",
                actor="tester",
                actor_role="supervisor",
            )

        # 直辖市更新简写自动规范
        s1_upd, _ = ops.update_store(
            conn,
            "GEO001",
            name="测试北京店",
            region="华北区",
            province="北京",
            city="朝阳区",
            district="",
            actor="tester",
            actor_role="supervisor",
        )
        assert (s1_upd["province"], s1_upd["city"], s1_upd["district"]) == ("北京市", "北京市", "朝阳区")

        # 直接写入历史脏数据，测试 normalize_existing_stores 批量清洗
        with conn:
            conn.execute(
                "INSERT INTO stores("
                "  code, name, region, province, city, district, status, "
                "  retired_at, retired_reason, retired_by, note, seq, "
                "  created_at, updated_at, created_by, updated_by"
                ") VALUES ('GEO_RAW', '历史脏数据店', '华东区', '浙江', '杭州（元通）', '西湖', 'active', "
                "  '', '', '', '', 2, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'seed', 'seed')"
            )
            conn.execute(
                "INSERT INTO stores("
                "  code, name, region, province, city, district, status, "
                "  retired_at, retired_reason, retired_by, note, seq, "
                "  created_at, updated_at, created_by, updated_by"
                ") VALUES ('GEO_BAD', '错配历史店', '华北区', '湖北省', '广州市', '天河区', 'active', "
                "  '', '', '', '', 3, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 'seed', 'seed')"
            )

        dry = ops.normalize_existing_stores(conn, dry_run=True)
        assert dry["updated"] == 1
        assert len(dry["unmatched"]) == 1
        assert ops.get_store(conn, "GEO_RAW")["city"] == "杭州（元通）"  # dry_run 不改库

        applied = ops.normalize_existing_stores(conn, actor="admin1", actor_role="admin")
        assert applied["updated"] == 1
        assert len(applied["unmatched"]) == 1
        fixed = ops.get_store(conn, "GEO_RAW")
        assert (fixed["province"], fixed["city"], fixed["district"]) == ("浙江省", "杭州市", "西湖区")
        logs = ops.list_audit_logs(conn, action="normalize_geo")
        assert len(logs) == 1
    finally:
        conn.close()


def test_ops_retire_allows_blank_reason(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        ops.create_store(conn, code="RET001", name="退网测试店", region="华南区", actor="sup1")
        retired = ops.retire_store(conn, "RET001", reason="", actor="sup1", actor_role="supervisor")
        assert retired["status"] == "retired"
        assert retired["retired_reason"] == ""
        logs = ops.list_audit_logs(conn, store_code="RET001", action="retire_store")
        assert len(logs) == 1
        assert "原因：" not in logs[0]["summary"]

        ops.restore_store(conn, "RET001", reason="", actor="adm1", actor_role="admin")
        retired2 = ops.retire_store(conn, "RET001", reason="   ", actor="sup1", actor_role="supervisor")
        assert retired2["status"] == "retired"
        assert retired2["retired_reason"] == ""
    finally:
        conn.close()


# ---------------------------------------------------------------------- Web & API & UI checks
def test_web_geo_endpoints_form_retire_and_ui_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    ops.create_store(
        conn,
        code="WEB001",
        name="云驰测试光谷店",
        region="华中区",
        province="湖北省",
        city="武汉市",
        district="江夏区",
        supervisor={"name": "督导甲", "phone": "18100001001"},
        service_managers=[{"name": "负责人乙", "phone": "13900002002"}],  # 139 故意不解析 -> 解析失败
        actor="seed",
        resolver=_fake_resolver_partial,
    )
    ops.create_store(
        conn,
        code="WEB002",
        name="云驰测试无负责人店",
        region="华北区",
        province="北京市",
        city="北京市",
        district="朝阳区",
        supervisor={"name": "督导丙", "phone": "13900003003"},  # 督导解析失败
        service_managers=[],
        actor="seed",
        resolver=_fake_resolver_partial,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
    monkeypatch.setenv("CONTACTS_DEV_USER", "dev-sup")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "supervisor")

    app = web.create_app(db_file=db_file, export_file=exp_file, phone_resolver=_fake_resolver_partial)
    client = app.test_client()

    # 1) /api/geo/divisions & /api/geo/search
    r_div = client.get("/api/geo/divisions")
    assert r_div.status_code == 200
    divs = r_div.get_json()
    assert len(divs) == 34
    assert "江夏区" in divs["湖北省"]["武汉市"]

    r_srch = client.get("/api/geo/search?q=北京朝阳")
    assert r_srch.status_code == 200
    assert any(it["district"] == "朝阳区" for it in r_srch.get_json()["items"])

    # 2) 首页：已移除 mc-stats 总览大数卡片；快速筛选带内联计数；无「待解析/暂未解析」
    home_html = client.get("/").get_data(as_text=True)
    assert "mc-stats" not in home_html
    assert "缺负责人" in home_html
    assert "飞书解析失败" in home_html
    assert "待解析" not in home_html
    assert "暂未解析" not in home_html
    assert 'title="解析失败"' in home_html

    # 3) 督导汇总页：解析失败使用 ant-tag-error，无「待解析」
    sup_html = client.get("/supervisors").get_data(as_text=True)
    assert "待解析" not in sup_html
    assert 'ant-tag-error">解析失败<' in sup_html

    # 4) 门店详情页：退网原因选填（无 required）；飞书未解析写「解析失败」
    detail_html = client.get("/stores/WEB001").get_data(as_text=True)
    assert "退网原因（选填）" in detail_html
    assert "退网原因（必填）" not in detail_html
    m_input = re.search(r'<input[^>]*id="retire-reason"[^>]*>', detail_html)
    assert m_input is not None
    assert "required" not in m_input.group(0)
    assert "待解析" not in detail_html
    assert 'ant-tag-error">解析失败<' in detail_html

    # 5) 表单页（新增 & 编辑）：三级地理联动控件保留 province/city/district 名称，编辑页显示「解析失败」
    new_html = client.get("/stores/new").get_data(as_text=True)
    assert 'id="geo-search"' in new_html
    assert 'name="province"' in new_html
    assert 'name="city"' in new_html
    assert 'name="district"' in new_html
    assert "湖北省" in new_html
    csrf_new = _extract_csrf(new_html)

    edit_html = client.get("/stores/WEB001/edit").get_data(as_text=True)
    assert 'ant-tag-error">解析失败<' in edit_html
    assert "待解析" not in edit_html

    # 6) 表单 POST：省市区错配返回 400；简写自动匹配成功 303
    r_bad = client.post(
        "/stores/new",
        data={
            "_csrf": csrf_new,
            "code": "WEB_BAD",
            "name": "错配店",
            "region": "华中区",
            "province": "湖北省",
            "city": "广州市",
            "district": "天河区",
        },
    )
    assert r_bad.status_code == 400
    assert "省市区地理匹配失败" in r_bad.get_data(as_text=True)

    r_ok = client.post(
        "/stores/new",
        data={
            "_csrf": csrf_new,
            "code": "WEB_OK",
            "name": "简写匹配店",
            "region": "华南区",
            "province": "广东",
            "city": "东莞",
            "district": "塘厦",
        },
        follow_redirects=False,
    )
    assert r_ok.status_code == 303
    created_store = client.get("/api/v1/stores/WEB_OK").get_json()["store"]
    assert (created_store["province"], created_store["city"], created_store["district"]) == (
        "广东省",
        "东莞市",
        "塘厦镇",
    )

    # 7) JSON API 省市区校验与规范化
    r_api_bad = client.post(
        "/api/v1/stores",
        json={
            "code": "API_BAD",
            "name": "API 错配",
            "region": "华北区",
            "province": "北京市",
            "city": "武汉市",
            "district": "江夏区",
        },
    )
    assert r_api_bad.status_code == 400
    assert r_api_bad.get_json()["error"] == "validation_error"

    r_api_ok = client.post(
        "/api/v1/stores",
        json={
            "code": "API_OK",
            "name": "API 简写匹配",
            "region": "西南区",
            "province": "重庆",
            "city": "重庆城区",
            "district": "两江新区",
        },
    )
    assert r_api_ok.status_code == 201
    st = r_api_ok.get_json()["store"]
    assert (st["province"], st["city"], st["district"]) == ("重庆市", "重庆市", "两江新区")

    # 8) 网页表单空原因退网成功 + JSON API 空原因/空体退网成功
    csrf_ret = _extract_csrf(detail_html)
    r_form_ret = client.post(
        "/stores/WEB001/retire",
        data={"_csrf": csrf_ret, "reason": ""},
        follow_redirects=False,
    )
    assert r_form_ret.status_code == 303
    retired_web = client.get("/api/v1/stores/WEB001").get_json()["store"]
    assert retired_web["status"] == "retired"
    assert retired_web["retired_reason"] == ""
    retired_detail_html = client.get("/stores/WEB001").get_data(as_text=True)
    assert "原因：未填写" in retired_detail_html

    r_api_ret = client.post("/api/v1/stores/WEB002/retire", json={})
    assert r_api_ret.status_code == 200
    assert r_api_ret.get_json()["store"]["status"] == "retired"
    assert r_api_ret.get_json()["store"]["retired_reason"] == ""

    r_api_ret2 = client.post("/api/v1/stores/API_OK/retire")
    assert r_api_ret2.status_code == 200
    assert r_api_ret2.get_json()["store"]["status"] == "retired"
