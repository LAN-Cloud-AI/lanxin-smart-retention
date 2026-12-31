"""每日同步与 LanClaw 督导提醒全量测试（全离线 Mock，不发送真实飞书消息，不含真实手机号）。"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
AUTH_ROOT = ROOT.parent / "lanxin-1" / "lanxin-auth"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if AUTH_ROOT.exists() and str(AUTH_ROOT) not in sys.path:
    sys.path.insert(0, str(AUTH_ROOT))

from lanxin_contacts import db, feishu, ops, sync_job  # noqa: E402
from lanxin_auth import feishu_todo  # noqa: E402


def _fake_resolver(phones: list[str]) -> dict[str, str]:
    """合成测试手机号解析器：尾号 9999 故意模拟飞书未匹配（解析失败）。"""
    out: dict[str, str] = {}
    for p in phones:
        if p.endswith("9999"):
            continue
        if len(p) == 11 and p.startswith("1"):
            out[p] = f"ou_hc_{p[-4:]}"
    return out


def _make_record(
    code: str,
    name: str,
    *,
    region: str = "华中区",
    province: str = "湖北省",
    city: str = "武汉市",
    district: str = "江夏区",
    sup_name: str = "督导甲",
    sup_phone: str = "18100001001",
    mgr_name: str = "经理一",
    mgr_phone: str = "13500002001",
    use_channel_schema: bool = False,
) -> dict[str, Any]:
    if use_channel_schema:
        return {
            "record_id": f"rec_{code}",
            "fields": {
                "门店编码": code,
                "门店名称": name,
                "售后区域": region,
                "省份": province,
                "城市": city,
                "区": district,
                "服务督导": sup_name,
            },
        }
    fields: dict[str, Any] = {
        "店代码": code,
        "店名称": name,
        "区域": region,
        "门店省": province,
        "门店市": city,
        "门店区": district,
    }
    if sup_name:
        fields["督导"] = [{"id": f"ou_bt_{code}", "name": sup_name}]
    if sup_phone:
        fields["督导手机号"] = sup_phone
    if mgr_name or mgr_phone:
        fields["门店售后业务负责人 1"] = [{"id": f"ou_bt_m_{code}", "name": mgr_name}] if mgr_name else []
        fields["售后业务负责人手机号 1"] = mgr_phone or None
    return {"record_id": f"rec_{code}", "fields": fields}


def _sample_supervisor_table() -> list[dict[str, Any]]:
    return [
        {
            "record_id": "sup1",
            "fields": {
                "省": "浙江省",
                "市": "杭州市",
                "售后大区": "华东区",
                "督导": [{"id": "ou_hc_1002", "name": "督导乙"}],
                "督导手机号": "18100001002",
            },
        },
        {
            "record_id": "sup2",
            "fields": {
                "省": "重庆市",
                "市": "重庆市",
                "售后大区": "西南区",
                "督导": [{"id": "ou_hc_1003", "name": "督导丙"}],
                "督导手机号": "18100001003",
            },
        },
        {
            "record_id": "sup3",
            "fields": {
                "省": "湖北省",
                "市": "武汉市",
                "售后大区": "华中2区",
                "督导": [{"id": "ou_hc_1001", "name": "督导甲"}],
                "督导手机号": "18100001001",
            },
        },
    ]


# ---------------------------------------------------------------------------
# 1. feishu.py: Bitable pagination, search API, credential fallback, IM cards
# ---------------------------------------------------------------------------


def test_feishu_client_bitable_pagination_search_and_im_cards(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CONTACTS_FEISHU_APP_ID", "cli_lanclaw_test")
    monkeypatch.setenv("CONTACTS_FEISHU_APP_SECRET", "sec_lanclaw_test")
    monkeypatch.delenv("CONTACTS_SOURCE_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("CONTACTS_SOURCE_FEISHU_APP_SECRET", raising=False)
    feishu._token_cache_by_app.clear()
    feishu._token_cache.update({"token": "", "expires_at": 0.0, "app_id": ""})

    assert feishu.source_feishu_credentials() == ("cli_lanclaw_test", "sec_lanclaw_test")
    assert feishu.using_separate_source_app() is False

    # 独立源表凭据覆盖
    monkeypatch.setenv("CONTACTS_SOURCE_FEISHU_APP_ID", "cli_source_only")
    monkeypatch.setenv("CONTACTS_SOURCE_FEISHU_APP_SECRET", "sec_source_only")
    assert feishu.source_feishu_credentials() == ("cli_source_only", "sec_source_only")
    assert feishu.using_separate_source_app() is True

    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    expired_once = {"done": False}

    def fake_json_request(method, url, *, headers=None, payload=None, timeout=12.0):
        calls.append((method, url, payload))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            tok = "tok_" + payload["app_id"] + ("_2" if expired_once["done"] else "_1")
            return {"code": 0, "tenant_access_token": tok, "expire": 7200}
        if "/records/search" in url:
            return {
                "code": 0,
                "data": {
                    "has_more": False,
                    "items": [{"record_id": "r_search_1", "fields": {"门店编码": [{"type": "text", "text": "MS001"}]}}],
                },
            }
        if "/records?" in url:
            if "page_token=p2" in url:
                return {
                    "code": 0,
                    "data": {"has_more": False, "items": [{"record_id": "r2", "fields": {"门店编码": "MS002"}}]},
                }
            return {
                "code": 0,
                "data": {
                    "has_more": True,
                    "page_token": "p2",
                    "items": [{"record_id": "r1", "fields": {"门店编码": "MS001"}}],
                },
            }
        if "/im/v1/messages?" in url:
            # 第一次故意返回 token 失效码，验证自动刷新并重试一次
            if not expired_once["done"]:
                expired_once["done"] = True
                raise feishu.FeishuAPIError("token expired", code=99991663, http_status=200, msg="expired")
            return {"code": 0, "data": {"message_id": "om_test_msg_01"}}
        if "/contact/v3/users/batch_get_id" in url:
            return {
                "code": 0,
                "data": {"user_list": [{"mobile": "13800001111", "user_id": "ou_hc_1111"}]},
            }
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(feishu, "_json_request", fake_json_request)

    # 分页 GET 读取
    bclient = feishu.BitableClient()
    assert bclient.app_id == "cli_source_only"
    recs = bclient.list_records("app_tok", "tbl_id", view_id="vew_id", page_size=1)
    assert [r["record_id"] for r in recs] == ["r1", "r2"]

    # POST records/search 读取
    search_recs = bclient.list_records("app_tok", "tbl_id", view_id="vew_id", use_search=True)
    assert len(search_recs) == 1
    assert sync_job.extract_bitable_text(search_recs[0]["fields"]["门店编码"]) == "MS001"

    # LanClaw 发送卡片（含 token 过期自动重试）与文本
    card_resp = feishu.send_interactive_card("ou_hc_1001", {"header": {"template": "orange"}, "elements": []})
    assert card_resp["message_id"] == "om_test_msg_01"
    text_resp = feishu.send_text("ou_hc_1001", "测试通知")
    assert text_resp["message_id"] == "om_test_msg_01"

    # 向后兼容的手机号解析
    assert feishu.resolve_phone("+86 138-0000-1111") == "ou_hc_1111"
    assert feishu.resolve_phones_batch(["13800001111"]) == {"13800001111": "ou_hc_1111"}


# ---------------------------------------------------------------------------
# 2. Step A Sync: add / update / restore / retire / contact preservation / geo
# ---------------------------------------------------------------------------


def test_sync_add_update_restore_retire_and_contact_preservation(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    exp_file = tmp_path / "store_directory.json"
    try:
        # 1) 库中预置：一家已有手工联系人的在网店、一家将要退网的在网店、一家将要恢复的已退网店
        ops.create_store(
            conn,
            code="MSDZJS011",
            name="旧店名-杭州西湖店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            note="手工备注不可丢",
            supervisor={"name": "自定义督导", "phone": "18100008888"},
            service_managers=[
                {"name": "手工经理A", "phone": "13500007777"},
                {"name": "手工经理B", "phone": "13500007778"},
            ],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSOLD001",
            name="已撤网老店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "经理老", "phone": "13500002001"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSRET001",
            name="曾退网重启店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "经理复", "phone": "13500002002"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MSRET001", reason="曾暂停营业", actor="admin")

        # 源表使用「开业门店清单」结构（无手机号/无售后负责人列），配合「督导表」
        source_records = [
            # 更新店名 + 异形城市「杭州（元通）」经 geo.normalize_pcd 规范为「杭州市」，且不得覆盖手工维护的督导与售后负责人
            _make_record(
                "MSDZJS011",
                "云驰汽车杭州西湖新店名",
                region="东区",
                province="浙江省",
                city="杭州（元通）",
                district="西湖区",
                sup_name="过时渠道路人",
                use_channel_schema=True,
            ),
            # 重新出现的已退网店（使用华中1区/督导表华中2区 -> 统一归一化为「华中区」）
            _make_record(
                "MSRET001",
                "曾退网重启店",
                region="中区",
                province="湖北省",
                city="武汉市",
                district="江夏区",
                sup_name="督导甲",
                use_channel_schema=True,
            ),
            # 全新门店：重庆城区 + 两江新区 -> 经 geo.normalize_pcd 规范为 重庆市/重庆市/两江新区，并由督导表自动补全西南区与督导丙
            _make_record(
                "MCQKJD025",
                "云驰重庆两江新店",
                region="西北区",  # 源表错写西北区，督导表按(重庆市,重庆市)应纠正为西南区
                province="重庆市",
                city="重庆城区",
                district="两江新区",
                sup_name="过时督导",
                use_channel_schema=True,
            ),
        ]

        res = sync_job.sync_from_bitable(
            conn,
            source_records=source_records,
            supervisor_rows=_sample_supervisor_table(),
            min_retire_stores=3,
            resolver=_fake_resolver,
            export_out=exp_file,
            keep_bitable_open_ids=False,  # 模拟非同应用：必须经 LanClaw resolver 解析
        )
        assert res["added_codes"] == ["MCQKJD025"]
        assert res["restored_codes"] == ["MSRET001"]
        assert res["retired_codes"] == ["MSOLD001"]
        assert any(u["code"] == "MSDZJS011" for u in res["updated_stores"])
        assert res["retire_guard_triggered"] is False
        assert res["exported"] is True

        # 校验既有手工联系人未被清空，且店名/备注/标准省市区正确
        hz = ops.get_store(conn, "MSDZJS011")
        assert hz is not None
        assert hz["name"] == "云驰汽车杭州西湖新店名"
        assert hz["region"] == "华东区"
        assert (hz["province"], hz["city"], hz["district"]) == ("浙江省", "杭州市", "西湖区")
        assert hz["note"] == "手工备注不可丢"
        assert hz["supervisor"]["name"] == "自定义督导"
        assert hz["supervisor"]["phone"] == "18100008888"
        assert [m["name"] for m in hz["service_managers"]] == ["手工经理A", "手工经理B"]

        # 校验新门店规范化与督导表联动 + LanClaw open_id 解析
        cq = ops.get_store(conn, "MCQKJD025")
        assert cq is not None
        assert cq["status"] == "active"
        assert cq["region"] == "西南区"
        assert (cq["province"], cq["city"], cq["district"]) == ("重庆市", "重庆市", "两江新区")
        assert cq["supervisor"]["name"] == "督导丙"
        assert cq["supervisor"]["phone"] == "18100001003"
        assert cq["supervisor"]["open_id"] == "ou_hc_1003"

        # 校验恢复与退网门店
        ret_back = ops.get_store(conn, "MSRET001")
        assert ret_back is not None and ret_back["status"] == "active"
        assert ret_back["region"] == "华中区"

        old = ops.get_store(conn, "MSOLD001")
        assert old is not None and old["status"] == "retired"
        assert old["retired_reason"] == sync_job.RETIRE_REASON

        # 校验导出文件权限 0600 与数量
        assert stat.S_IMODE(os.stat(exp_file).st_mode) == 0o600
        exported = json.loads(exp_file.read_text(encoding="utf-8"))
        assert exported["store_count"] == 3
        assert exported["retired_count"] == 1

        # 校验 meta & audit_log
        assert db.get_meta(conn, "last_sync_at") != ""
        meta_sync = json.loads(db.get_meta(conn, "last_sync_summary_json"))
        assert meta_sync["added_count"] == 1
        assert meta_sync["retired_count"] == 1
        logs = ops.list_audit_logs(conn, action="daily_sync")
        assert len(logs) == 1

        # 幂等性校验：重复同步同一批源数据，0 变更
        res2 = sync_job.sync_from_bitable(
            conn,
            source_records=source_records,
            supervisor_rows=_sample_supervisor_table(),
            min_retire_stores=3,
            resolver=_fake_resolver,
            export_out=exp_file,
            keep_bitable_open_ids=False,
        )
        assert res2["added_count"] == 0
        assert res2["updated_count"] == 0
        assert res2["restored_count"] == 0
        assert res2["retired_count"] == 0
        assert res2["unchanged_count"] == 3
    finally:
        conn.close()


def test_sync_safety_guard_and_empty_abort_and_contact_backfill(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 预置 5 家在网门店，其中 MS001 缺少督导与售后负责人，MS002 已有完整手工联系人
        for idx in range(1, 6):
            ops.create_store(
                conn,
                code=f"MS00{idx}",
                name=f"测试门店{idx}",
                region="华中区",
                province="湖北省",
                city="武汉市",
                district="江夏区",
                supervisor={} if idx == 1 else {"name": "督导甲", "phone": "18100001001"},
                service_managers=[] if idx == 1 else [{"name": f"经理{idx}", "phone": f"1350000200{idx}"}],
                actor="admin",
                resolver=_fake_resolver,
            )

        # 1) 空返回必须中止，不能破坏任何数据
        with pytest.raises(RuntimeError, match="返回 0 条"):
            sync_job.sync_from_bitable(conn, source_records=[], do_export=False)
        assert ops.get_stats(conn)["active_count"] == 5

        # 2) 源表只返回 2 家（低于默认安全阀 50）：退网必须中止，但 MS001 缺失的联系人可从源表补齐
        partial_source = [
            _make_record(
                "MS001",
                "测试门店1",
                region="华中1区",
                sup_name="督导甲",
                sup_phone="18100001001",
                mgr_name="新补经理1",
                mgr_phone="13500002091",
            ),
            _make_record(
                "MS002",
                "测试门店2",
                region="华中2区",
                sup_name="",
                sup_phone="",
                mgr_name="",
                mgr_phone="",
            ),
        ]
        res = sync_job.sync_from_bitable(
            conn,
            source_records=partial_source,
            resolver=_fake_resolver,
            do_export=False,
            keep_bitable_open_ids=False,
        )
        assert res["min_retire_stores"] == 50
        assert res["retire_guard_triggered"] is True
        assert res["retired_count"] == 0
        assert sorted(res["retire_skipped_codes"]) == ["MS003", "MS004", "MS005"]
        assert ops.get_stats(conn)["active_count"] == 5
        assert len(ops.list_audit_logs(conn, action="sync_retire_guard")) == 1

        # MS001 缺失联系人已补填且用 LanClaw 解析（非 ou_bt_*）
        s1 = ops.get_store(conn, "MS001")
        assert s1 is not None
        assert s1["supervisor"]["name"] == "督导甲"
        assert s1["supervisor"]["open_id"] == "ou_hc_1001"
        assert len(s1["service_managers"]) == 1
        assert s1["service_managers"][0]["name"] == "新补经理1"
        assert s1["service_managers"][0]["open_id"] == "ou_hc_2091"

        # MS002 手工联系人未被空白源表抹掉
        s2 = ops.get_store(conn, "MS002")
        assert s2 is not None
        assert s2["supervisor"]["phone"] == "18100001001"
        assert len(s2["service_managers"]) == 1
    finally:
        conn.close()


def test_sync_handles_incomplete_upstream_store_without_crashing(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 预置一家合法省市区门店，验证异常源地址不会覆盖库中合法省市区
        ops.create_store(
            conn,
            code="MSGOOD01",
            name="合法地址店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "经理一", "phone": "13500002001"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        # 新门店缺少区域且省市区完全无法匹配
        records = [
            _make_record(
                "MSGOOD01",
                "合法地址店",
                region="华中区",
                province="火星省",
                city="火星市",
                district="火星区",
            ),
            _make_record(
                "MSBAD01",
                "残缺信息新店",
                region="",
                province="火星省",
                city="火星市",
                district="火星区",
                sup_name="督导甲",
                sup_phone="18100001001",
                mgr_name="",
                mgr_phone="",
            ),
        ]
        res = sync_job.sync_from_bitable(
            conn,
            source_records=records,
            resolver=_fake_resolver,
            do_export=False,
        )
        assert res["added_codes"] == ["MSBAD01"]
        assert any("已保留库中合法省市区" in w for w in res["warnings"])

        good = ops.get_store(conn, "MSGOOD01")
        assert good is not None
        assert (good["province"], good["city"], good["district"]) == ("湖北省", "武汉市", "江夏区")

        bad = ops.get_store(conn, "MSBAD01")
        assert bad is not None
        issues = sync_job.audit_store_completeness(bad)
        issue_codes = {i["code"] for i in issues}
        assert {"missing_region", "unmatched_pcd", "missing_service_manager"} <= issue_codes
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Step B Completeness Audit, LanClaw Cards, Daily Repeat, Stop When Fixed
# ---------------------------------------------------------------------------


def test_completeness_audit_covers_all_missing_and_unresolved_rules():
    # 完整门店 -> 0 问题
    clean_store = {
        "code": "MSOK01",
        "name": "完备店",
        "region": "华中区",
        "province": "湖北省",
        "city": "武汉市",
        "district": "江夏区",
        "supervisor": {"name": "督导甲", "phone": "18100001001", "open_id": "ou_hc_1001"},
        "service_managers": [
            {"slot": 1, "name": "经理一", "phone": "13500002001", "open_id": "ou_hc_2001"},
        ],
    }
    assert sync_job.audit_store_completeness(clean_store) == []

    # 全缺失门店
    empty_store = {
        "code": "MSEMP01",
        "name": "空店",
        "region": "",
        "province": "",
        "city": "",
        "district": "",
        "supervisor": {"name": "", "phone": "", "open_id": ""},
        "service_managers": [],
    }
    codes = {i["code"] for i in sync_job.audit_store_completeness(empty_store)}
    assert codes == {
        "missing_region",
        "missing_pcd",
        "missing_supervisor_name",
        "missing_supervisor_phone",
        "missing_service_manager",
    }

    # 省市区错配 + 督导/负责人手机号解析失败 + 第二负责人缺姓名和非法手机号
    broken_store = {
        "code": "MSBRK01",
        "name": "解析失败店",
        "region": "华中区",
        "province": "湖北省",
        "city": "成都市",
        "district": "江夏区",
        "supervisor": {"name": "督导甲", "phone": "18100009999", "open_id": ""},
        "service_managers": [
            {"slot": 1, "name": "经理一", "phone": "13500009999", "open_id": ""},
            {"slot": 2, "name": "", "phone": "12345", "open_id": ""},
        ],
    }
    issues = sync_job.audit_store_completeness(broken_store)
    codes2 = {i["code"] for i in issues}
    assert codes2 == {
        "unmatched_pcd",
        "unresolved_supervisor_open_id",
        "unresolved_manager_open_id",
        "missing_manager_name",
        "invalid_manager_phone",
    }
    all_labels = " ".join(i["label"] for i in issues)
    assert "解析失败" in all_labels
    assert "待解析" not in all_labels
    assert "待匹配" not in all_labels


def test_supervisor_grouping_daily_repeat_and_stop_once_resolved(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 督导甲：2 家缺信息/解析失败 + 1 家完备店
        ops.create_store(
            conn,
            code="MS_A1",
            name="甲店一缺负责人",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_A2",
            name="甲店二解析失败",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "未入飞书经理", "phone": "13500009999"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_A3",
            name="甲店三完备",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="汉阳区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "正常经理", "phone": "13500002003"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        # 督导乙：1 家缺省市区
        ops.create_store(
            conn,
            code="MS_B1",
            name="乙店一缺省市区",
            region="华东区",
            province="",
            city="",
            district="",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "乙经理", "phone": "13500002010"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        # 督导丙：全部完备 -> 不应收到任何提醒
        ops.create_store(
            conn,
            code="MS_C1",
            name="丙店完备",
            region="西南区",
            province="重庆市",
            city="重庆市",
            district="南岸区",
            supervisor={"name": "督导丙", "phone": "18100001003"},
            service_managers=[{"name": "丙经理", "phone": "13500002020"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        sent_calls: list[tuple[str, dict[str, Any]]] = []

        def fake_sender(open_id: str, card: dict[str, Any]) -> dict[str, Any]:
            sent_calls.append((open_id, card))
            return {"message_id": f"om_{len(sent_calls)}"}

        # Day 1：督导甲（2家）与督导乙（1家）各收 1 张卡片，督导丙 0 张
        r1 = sync_job.run_reminders(conn, card_sender=fake_sender)
        assert r1["active_store_count"] == 5
        assert r1["incomplete_store_count"] == 3
        assert r1["supervisor_sent_count"] == 2
        assert r1["admin_fallback_count"] == 0
        assert {oid for oid, _ in sent_calls} == {"ou_hc_1001", "ou_hc_1002"}

        card_a = dict(sent_calls)["ou_hc_1001"]
        card_a_text = json.dumps(card_a, ensure_ascii=False)
        assert "MS_A1" in card_a_text
        assert "MS_A2" in card_a_text
        assert "MS_A3" not in card_a_text  # 完备门店不出现
        assert "https://portal.example.invalid/contacts/stores/MS_A1/edit" in card_a_text
        assert "https://portal.example.invalid/contacts/stores/MS_A2/edit" in card_a_text
        assert "解析失败" in card_a_text
        assert "待解析" not in card_a_text
        assert "待匹配" not in card_a_text

        card_b = dict(sent_calls)["ou_hc_1002"]
        card_b_text = json.dumps(card_b, ensure_ascii=False)
        assert "https://portal.example.invalid/contacts/stores/MS_B1/edit" in card_b_text

        # Day 2（未补全）：继续每日重复提醒
        sent_calls.clear()
        r2 = sync_job.run_reminders(
            conn,
            card_sender=fake_sender,
            public_base_url="https://contacts.example.invalid/app/",
        )
        assert r2["supervisor_sent_count"] == 2
        assert "https://contacts.example.invalid/app/stores/MS_B1/edit" in json.dumps(
            dict(sent_calls)["ou_hc_1002"], ensure_ascii=False
        )

        # 督导乙补全 MS_B1 省市区后 -> Day 3 仅提醒督导甲，督导乙自动停发
        ops.update_store(
            conn,
            "MS_B1",
            name="乙店一缺省市区",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "乙经理", "phone": "13500002010"}],
            actor="sup_b",
            resolver=_fake_resolver,
        )
        sent_calls.clear()
        r3 = sync_job.run_reminders(conn, card_sender=fake_sender)
        assert r3["supervisor_sent_count"] == 1
        assert [oid for oid, _ in sent_calls] == ["ou_hc_1001"]

        # 督导甲补全 MS_A1 与修正 MS_A2 手机号 -> Day 4 全部完备，发送 0 条消息
        ops.update_store(
            conn,
            "MS_A1",
            name="甲店一缺负责人",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "新经理A1", "phone": "13500002031"}],
            actor="sup_a",
            resolver=_fake_resolver,
        )
        ops.update_store(
            conn,
            "MS_A2",
            name="甲店二解析失败",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "已入飞书经理", "phone": "13500002032"}],
            actor="sup_a",
            resolver=_fake_resolver,
        )
        sent_calls.clear()
        r4 = sync_job.run_reminders(conn, card_sender=fake_sender)
        assert r4["incomplete_store_count"] == 0
        assert r4["supervisor_sent_count"] == 0
        assert r4["admin_sent_count"] == 0
        assert sent_calls == []
        assert db.get_meta(conn, "last_remind_at") != ""
        assert len(ops.list_audit_logs(conn, action="daily_remind")) == 4
    finally:
        conn.close()


def test_admin_fallback_when_supervisor_missing_or_unresolved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 缺督导
        ops.create_store(
            conn,
            code="MS_NOSUP",
            name="无督导门店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={},
            service_managers=[{"name": "经理", "phone": "13500002001"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        # 督导手机号飞书解析失败
        ops.create_store(
            conn,
            code="MS_BADSUP",
            name="督导解析失败店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={"name": "失联督导", "phone": "18100009999"},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )

        sent_calls: list[tuple[str, dict[str, Any]]] = []

        def fake_sender(open_id: str, card: dict[str, Any]) -> dict[str, Any]:
            sent_calls.append((open_id, card))
            return {"message_id": f"om_adm_{len(sent_calls)}"}

        # 未配置管理员兜底接收人：不发消息但清晰记录日志与摘要
        monkeypatch.delenv("CONTACTS_ADMIN_REMIND_OPEN_IDS", raising=False)
        monkeypatch.delenv("CONTACTS_ADMIN_REMIND_PHONES", raising=False)
        r_no_adm = sync_job.run_reminders(conn, card_sender=fake_sender, resolver=_fake_resolver)
        assert r_no_adm["supervisor_sent_count"] == 0
        assert r_no_adm["admin_fallback_count"] == 2
        assert r_no_adm["admin_sent_count"] == 0
        assert sent_calls == []
        assert any("未配置 CONTACTS_ADMIN_REMIND_OPEN_IDS" in w for w in r_no_adm["warnings"])

        # 配置管理员兜底 OPEN_ID + 手机号（含去重）
        monkeypatch.setenv("CONTACTS_ADMIN_REMIND_OPEN_IDS", "ou_hc_admin1,ou_hc_8888")
        monkeypatch.setenv("CONTACTS_ADMIN_REMIND_PHONES", "18600008888,18600007777")
        r_adm = sync_job.run_reminders(conn, card_sender=fake_sender, resolver=_fake_resolver)
        assert r_adm["admin_fallback_count"] == 2
        assert r_adm["admin_sent_count"] == 3  # ou_hc_admin1 + ou_hc_8888(deduped) + ou_hc_7777
        assert [oid for oid, _ in sent_calls] == ["ou_hc_admin1", "ou_hc_8888", "ou_hc_7777"]
        card_json = json.dumps(sent_calls[0][1], ensure_ascii=False)
        assert sent_calls[0][1]["header"]["template"] == "red"
        assert "MS_NOSUP" in card_json
        assert "MS_BADSUP" in card_json
        assert "解析失败" in card_json
        assert "待解析" not in card_json
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. --dry-run isolation & CLI flags (--sync-only / --remind-only / --json)
# ---------------------------------------------------------------------------


def test_dry_run_and_cli_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    try:
        ops.create_store(
            conn,
            code="MS_EXIST",
            name="既有门店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )
    finally:
        conn.close()

    # 1) run_daily_job(dry_run=True)：共享内存副本，既能预览新增门店的提醒，又完全不改磁盘库/不导出/不发消息
    called_send = {"count": 0}

    def forbid_sender(open_id: str, card: dict[str, Any]) -> dict[str, Any]:
        called_send["count"] += 1
        raise AssertionError("dry-run 模式禁止发送任何真实飞书消息")

    conn = db.connect(db_file)
    try:
        preview = sync_job.run_daily_job(
            conn,
            do_sync=True,
            do_remind=True,
            dry_run=True,
            source_records=[
                _make_record("MS_EXIST", "既有门店改名", mgr_name="", mgr_phone=""),
                _make_record("MS_NEW_PREVIEW", "预演新店", mgr_name="", mgr_phone=""),
            ],
            resolver=_fake_resolver,
            card_sender=forbid_sender,
            export_out=exp_file,
        )
        assert preview["dry_run"] is True
        assert preview["sync"]["added_codes"] == ["MS_NEW_PREVIEW"]
        assert preview["sync"]["exported"] is False
        assert preview["remind"]["active_store_count"] == 2
        assert preview["remind"]["incomplete_store_count"] == 2
        assert preview["remind"]["supervisor_sent_count"] == 0
        assert preview["remind"]["supervisor_results"][0]["status"] == "dry_run"
        assert "card" in preview["remind"]["supervisor_results"][0]
        assert called_send["count"] == 0

        # 确认磁盘库与导出文件毫发未损
        assert ops.get_store(conn, "MS_NEW_PREVIEW") is None
        assert ops.get_store(conn, "MS_EXIST")["name"] == "既有门店"
        assert not exp_file.exists()
        assert db.get_meta(conn, "last_sync_at") == ""
        assert db.get_meta(conn, "last_remind_at") == ""
    finally:
        conn.close()

    # 2) CLI: --remind-only --dry-run --json
    rc = sync_job.main(["--db", str(db_file), "--remind-only", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["sync"] is None
    assert payload["remind"]["incomplete_store_count"] == 1
    assert payload["remind"]["supervisor_results"][0]["store_codes"] == ["MS_EXIST"]

    # 3) CLI: --sync-only + --remind-only 互斥报错
    with pytest.raises(SystemExit) as exc_info:
        sync_job.main(["--sync-only", "--remind-only"])
    assert exc_info.value.code == 2


def test_bitable_client_integration_supervisor_table_fallback_and_send_failure_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证通过 BitableClient 拉取主表 + 伴随督导表读取失败时优雅降级 + 发送失败时 CLI 返回非 0。"""
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"

    class FakeBitableClient(feishu.FeishuClient):
        def __init__(self) -> None:
            super().__init__("cli_test", "sec_test")

        def list_bitable_records(self, app_token: str, table_id: str, **kwargs: Any) -> list[dict[str, Any]]:
            if table_id == sync_job.DEFAULT_SUPERVISOR_TABLE_ID:
                raise feishu.FeishuAPIError("no perm on sup table", code=91403, http_status=403, msg="Forbidden")
            return [
                _make_record(
                    "MS_FALLBACK1",
                    "降级同步门店",
                    region="东区",
                    province="浙江省",
                    city="杭州（元通）",
                    district="西湖区",
                    sup_name="督导甲",
                    use_channel_schema=True,
                ),
            ]

    conn = db.connect(db_file)
    try:
        res = sync_job.sync_from_bitable(
            conn,
            bitable_client=FakeBitableClient(),
            resolver=_fake_resolver,
            export_out=exp_file,
        )
        assert res["added_codes"] == ["MS_FALLBACK1"]
        assert any("读取伴随督导表" in w for w in res["warnings"])
        st = ops.get_store(conn, "MS_FALLBACK1")
        assert st is not None
        assert st["region"] == "华东区"
        assert (st["province"], st["city"], st["district"]) == ("浙江省", "杭州市", "西湖区")

        # 构造一条可触达督导的待补全门店并模拟 IM 推送异常，验证返回码 2
        ops.update_store(
            conn,
            "MS_FALLBACK1",
            name="降级同步门店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )
    finally:
        conn.close()

    monkeypatch.setenv("CONTACTS_FEISHU_APP_ID", "cli_test")
    monkeypatch.setenv("CONTACTS_FEISHU_APP_SECRET", "sec_test")
    monkeypatch.setenv("FEISHU_TODO_ENABLED", "0")

    def boom_send(self, open_id: str, card: dict[str, Any], *, receive_id_type: str = "open_id") -> dict[str, Any]:
        raise feishu.FeishuAPIError("send boom", code=230001, http_status=400, msg="boom")

    monkeypatch.setattr(feishu.FeishuClient, "send_interactive_card", boom_send)
    rc = sync_job.main(["--db", str(db_file), "--remind-only"])
    assert rc == 2


# ---------------------------------------------------------------------------
# 5. Feishu Task v2 Todo Lifecycle: create -> repeat upsert -> auto-complete -> 99991672 -> dry-run
# ---------------------------------------------------------------------------


def _make_mock_todo_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    permission_denied: bool = False,
) -> tuple[feishu_todo.FeishuTodoClient, list[dict[str, Any]]]:
    feishu_todo.clear_token_cache()
    feishu_todo.clear_permission_warning_cache()
    client = feishu_todo.FeishuTodoClient("cli_todo_test", "sec_todo_test", enabled=True, dry_run=False)
    calls: list[dict[str, Any]] = []
    seq = {"n": 0}

    def fake_raw_http_json(method: str, path: str, *, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        if path == "/auth/v3/tenant_access_token/internal":
            return 200, {"code": 0, "tenant_access_token": "tok_todo_1", "expire": 7200}
        calls.append({"method": method, "path": path, "body": body})
        if permission_denied:
            return 400, {
                "code": 99991672,
                "msg": "Access denied. One of the following scopes is required: [task:task:write]",
                "error": {
                    "permission_violations": [
                        {"type": "action_scope_required", "subject": "task:task:write"},
                    ]
                },
            }
        if method == "POST" and path.startswith("/task/v2/tasks"):
            seq["n"] += 1
            guid = f"todo-guid-{seq['n']}"
            return 200, {
                "code": 0,
                "data": {"task": {"guid": guid, "url": f"https://applink.feishu.cn/client/todo/task?guid={guid}"}},
            }
        if method == "PATCH" and path.startswith("/task/v2/tasks/"):
            guid = path.split("/task/v2/tasks/", 1)[1].split("?", 1)[0]
            return 200, {
                "code": 0,
                "data": {"task": {"guid": guid, "url": f"https://applink.feishu.cn/client/todo/task?guid={guid}"}},
            }
        raise AssertionError(f"Unexpected Task API call: {method} {path}")

    monkeypatch.setattr(client, "_raw_http_json", fake_raw_http_json)
    return client, calls


def test_feishu_todo_lifecycle_create_repeat_upsert_autocomplete_reassign_and_retire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 4 家在网店：MS_T1 缺负责人，MS_T2 负责人解析失败，MS_T3 缺省市区，MS_T4 完备
        ops.create_store(
            conn,
            code="MS_T1",
            name="待办测试一店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_T2",
            name="待办测试二店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "解析失败经理", "phone": "13500009999"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_T3",
            name="待办测试三店",
            region="华东区",
            province="",
            city="",
            district="",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "乙经理", "phone": "13500002003"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_T4",
            name="完备四店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "完备经理", "phone": "13500002004"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        client, http_calls = _make_mock_todo_client(monkeypatch)
        cards_sent: list[str] = []

        def fake_sender(open_id: str, card: dict[str, Any]) -> dict[str, Any]:
            cards_sent.append(open_id)
            return {"message_id": f"om_{len(cards_sent)}"}

        # Day 1：新建 3 条 Todo（MS_T4 完备不建），持久化到 feishu_todos
        r1 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r1["supervisor_sent_count"] == 2
        assert r1["todos"]["created_count"] == 3
        assert r1["todos"]["updated_count"] == 0
        assert r1["todos"]["completed_count"] == 0
        assert len([c for c in http_calls if c["method"] == "POST"]) == 3
        open_rows = db.list_feishu_todos(conn, status="open")
        assert len(open_rows) == 3
        by_code = {r["store_code"]: r for r in open_rows}
        assert set(by_code.keys()) == {"MS_T1", "MS_T2", "MS_T3"}

        # 校验 POST payload 关键字段（summary / origin / members / due / client_token / 解析失败文案）
        t2_post = next(c["body"] for c in http_calls if "MS_T2" in c["body"]["summary"])
        assert t2_post["summary"] == "补全门店联系人：MS_T2 待办测试二店"
        assert t2_post["members"] == [{"id": "ou_hc_1001", "type": "user", "role": "assignee"}]
        assert t2_post["origin"]["platform_i18n_name"]["zh_cn"] == "兰芯联络人"
        assert t2_post["origin"]["href"]["url"] == "https://portal.example.invalid/contacts/stores/MS_T2/edit"
        assert "due" in t2_post and t2_post["due"]["timestamp"].isdigit()
        assert t2_post["client_token"]
        assert "解析失败" in t2_post["description"]
        assert "待解析" not in t2_post["description"]

        # Day 2（未补全）：重复日只做 PATCH 更新，绝不创建重复 Todo
        http_calls.clear()
        r2 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r2["todos"]["created_count"] == 0
        assert r2["todos"]["updated_count"] == 3
        assert r2["todos"]["completed_count"] == 0
        assert [c["method"] for c in http_calls] == ["PATCH", "PATCH", "PATCH"]
        assert {r["task_guid"] for r in db.list_feishu_todos(conn, status="open")} == {
            r["task_guid"] for r in open_rows
        }

        # Day 3：MS_T1 补全，MS_T2 改派督导乙，MS_T3 退网
        ops.update_store(
            conn,
            "MS_T1",
            name="待办测试一店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "新补经理", "phone": "13500002011"}],
            actor="sup_a",
            resolver=_fake_resolver,
        )
        ops.update_store(
            conn,
            "MS_T2",
            name="待办测试二店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "解析失败经理", "phone": "13500009999"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MS_T3", reason="停止合作", actor="admin")

        http_calls.clear()
        r3 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r3["todos"]["created_count"] == 1  # MS_T2 新指派给督导乙
        assert r3["todos"]["updated_count"] == 0
        assert r3["todos"]["completed_count"] == 3  # MS_T1 补全 + MS_T2 旧督导甲 + MS_T3 退网
        open_after_d3 = db.list_feishu_todos(conn, status="open")
        assert len(open_after_d3) == 1
        assert open_after_d3[0]["store_code"] == "MS_T2"
        assert open_after_d3[0]["recipient_open_id"] == "ou_hc_1002"
        completed_calls = [c for c in http_calls if c["method"] == "PATCH" and "completed_at" in (c["body"] or {}).get("update_fields", [])]
        assert len(completed_calls) == 3

        # Day 4：MS_T2 也补全 -> 全部完整（0 卡片），自动完成最后 1 条 Todo
        ops.update_store(
            conn,
            "MS_T2",
            name="待办测试二店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            service_managers=[{"name": "已修正经理", "phone": "13500002022"}],
            actor="sup_b",
            resolver=_fake_resolver,
        )
        http_calls.clear()
        cards_sent.clear()
        r4 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r4["incomplete_store_count"] == 0
        assert cards_sent == []
        assert r4["todos"]["completed_count"] == 1
        assert db.list_feishu_todos(conn, status="open") == []

        # Day 5：再次巡检无新增也无未完成待办 -> noop，0 HTTP 请求
        http_calls.clear()
        r5 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r5["todos"]["status"] == "noop"
        assert http_calls == []

        # Day 6：MS_T1 再次缺失负责人（复发）-> 重新创建新 Todo，不冲突且 reopen_count 递增
        ops.update_store(
            conn,
            "MS_T1",
            name="待办测试一店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[],
            actor="sup_a",
            resolver=_fake_resolver,
        )
        http_calls.clear()
        r6 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r6["todos"]["created_count"] == 1
        reopened = db.list_feishu_todos(conn, status="open")
        assert len(reopened) == 1
        assert reopened[0]["store_code"] == "MS_T1"
        assert reopened[0]["reopen_count"] == 1
    finally:
        conn.close()


def test_feishu_todo_admin_fallback_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        ops.create_store(
            conn,
            code="MS_ADM1",
            name="无督导兜底店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={},
            service_managers=[],
            actor="admin",
            resolver=_fake_resolver,
        )
        client, http_calls = _make_mock_todo_client(monkeypatch)
        monkeypatch.setenv("CONTACTS_ADMIN_REMIND_OPEN_IDS", "ou_hc_admin1")

        # Day 1：创建管理员兜底 Todo
        r1 = sync_job.run_reminders(
            conn,
            card_sender=lambda oid, card: {"message_id": "om_adm_1"},
            todo_client=client,
            resolver=_fake_resolver,
        )
        assert r1["admin_sent_count"] == 1
        assert r1["todos"]["created_count"] == 1
        open_adm = db.list_feishu_todos(conn, status="open")
        assert len(open_adm) == 1
        assert open_adm[0]["recipient_role"] == "admin"
        assert open_adm[0]["recipient_open_id"] == "ou_hc_admin1"
        assert open_adm[0]["summary"].startswith("【兜底】")

        # Day 2：补齐督导与负责人 -> 管理员兜底 Todo 自动完成
        ops.update_store(
            conn,
            "MS_ADM1",
            name="无督导兜底店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "新经理", "phone": "13500002099"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        http_calls.clear()
        r2 = sync_job.run_reminders(
            conn,
            card_sender=lambda oid, card: {"message_id": "om_adm_2"},
            todo_client=client,
            resolver=_fake_resolver,
        )
        assert r2["incomplete_store_count"] == 0
        assert r2["todos"]["completed_count"] == 1
        assert db.list_feishu_todos(conn, status="open") == []
    finally:
        conn.close()


def test_feishu_todo_permission_denied_99991672_non_blocking_and_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        for code in ("MS_P1", "MS_P2"):
            ops.create_store(
                conn,
                code=code,
                name=f"缺权降级店{code}",
                region="华中区",
                province="湖北省",
                city="武汉市",
                district="江夏区",
                supervisor={"name": "督导甲", "phone": "18100001001"},
                service_managers=[],
                actor="admin",
                resolver=_fake_resolver,
            )

        # 1) --dry-run：零 HTTP 调用、零写库，输出拟新建数量
        client_dry, dry_calls = _make_mock_todo_client(monkeypatch)
        r_dry = sync_job.run_reminders(conn, todo_client=client_dry, dry_run=True)
        assert dry_calls == []
        assert r_dry["todos"]["status"] == "dry_run"
        assert r_dry["todos"]["planned_create_count"] == 2
        assert r_dry["todos"]["planned_update_count"] == 0
        assert r_dry["todos"]["planned_complete_count"] == 0
        assert db.list_feishu_todos(conn) == []

        # 2) 真实执行遇到 99991672：IM 卡片照常发送成功，Todo 非阻塞降级且短路后续请求
        client_perm, perm_calls = _make_mock_todo_client(monkeypatch, permission_denied=True)
        sent_cards: list[str] = []
        r_perm = sync_job.run_reminders(
            conn,
            card_sender=lambda oid, card: (sent_cards.append(oid) or {"message_id": "om_ok"}),
            todo_client=client_perm,
            dry_run=False,
        )
        assert r_perm["supervisor_sent_count"] == 1
        assert r_perm["supervisor_failed_count"] == 0
        assert sent_cards == ["ou_hc_1001"]
        assert r_perm["todos"]["permission_denied"] is True
        assert r_perm["todos"]["status"] == "permission_denied"
        assert "task:task:write" in r_perm["todos"]["missing_scopes"]
        assert len(perm_calls) == 1  # 第一条遇 99991672 即短路，避免重复刷失败请求
        assert r_perm["todos"]["skipped_count"] == 1
        assert db.list_feishu_todos(conn) == []
    finally:
        conn.close()


def test_feishu_todos_old_check_constraint_migration_preserves_rows(tmp_path: Path):
    """旧库 feishu_todos CHECK 仅含 ('supervisor', 'admin') 时，init_schema 自动无损迁移支持 'store'。"""
    import sqlite3

    db_file = tmp_path / "legacy_todos.sqlite3"
    raw = sqlite3.connect(str(db_file))
    raw.executescript(
        """
        CREATE TABLE feishu_todos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_code TEXT NOT NULL,
            recipient_open_id TEXT NOT NULL,
            recipient_role TEXT NOT NULL DEFAULT 'supervisor' CHECK (recipient_role IN ('supervisor', 'admin')),
            task_guid TEXT NOT NULL,
            task_url TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'completed')),
            summary TEXT NOT NULL DEFAULT '',
            reopen_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT NOT NULL DEFAULT '',
            UNIQUE (store_code, recipient_open_id, recipient_role)
        );
        INSERT INTO feishu_todos(
            id, store_code, recipient_open_id, recipient_role, task_guid, task_url,
            status, summary, reopen_count, created_at, updated_at, completed_at
        ) VALUES
            (7, 'MS_OLD1', 'ou_hc_1001', 'supervisor', 'guid-old-1', 'https://u/1', 'open', '旧督导待办', 0, '2026-12-27 08:10:00', '2026-12-27 08:10:00', ''),
            (9, 'MS_OLD2', 'ou_hc_adm1', 'admin', 'guid-old-2', 'https://u/2', 'completed', '旧兜底待办', 2, '2026-12-26 08:10:00', '2026-12-27 08:10:00', '2026-12-27 08:10:00');
        """
    )
    raw.commit()
    raw.close()

    conn = db.connect(db_file)
    try:
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='feishu_todos'"
        ).fetchone()["sql"]
        assert "'store'" in ddl

        rows = db.list_feishu_todos(conn)
        assert len(rows) == 2
        by_id = {r["id"]: r for r in rows}
        assert by_id[7]["task_guid"] == "guid-old-1"
        assert by_id[7]["status"] == "open"
        assert by_id[9]["task_guid"] == "guid-old-2"
        assert by_id[9]["reopen_count"] == 2

        # 迁移后支持写入 recipient_role='store'
        with conn:
            db.upsert_feishu_todo_row(
                conn,
                store_code="MS_OLD1",
                recipient_open_id="ou_hc_2001",
                recipient_role="store",
                task_guid="guid-store-1",
                summary="补全本店联系人信息：MS_OLD1 测试",
            )
        assert len(db.list_feishu_todos(conn)) == 3

        # 再次 init_schema 幂等
        db.init_schema(conn)
        assert len(db.list_feishu_todos(conn)) == 3
    finally:
        conn.close()


def test_feishu_todo_role_toggles_supervisor_and_store_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """验证 todo_for_supervisor / todo_for_store 开关控制、动态切换自动关单、以及不阻断 IM 卡片。"""
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 门店缺省市区，同时已有已解析的督导(ou_hc_1001)与售后负责人(ou_hc_2001)
        ops.create_store(
            conn,
            code="MS_TOG1",
            name="开关测试门店",
            region="华中区",
            province="",
            city="",
            district="",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "门店经理甲", "phone": "13500002001"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        # 默认配置：督导开启、门店联络人关闭
        assert ops.get_todo_settings(conn) == {
            "todo_for_supervisor": True,
            "todo_for_store": False,
        }

        client, http_calls = _make_mock_todo_client(monkeypatch)
        cards_sent: list[str] = []

        def fake_sender(open_id: str, card: dict[str, Any]) -> dict[str, Any]:
            cards_sent.append(open_id)
            return {"message_id": f"om_{len(cards_sent)}"}

        # Step 1：默认配置下仅创建督导 Todo，不创建门店联络人 Todo
        r1 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r1["supervisor_sent_count"] == 1
        assert r1["todos"]["todo_config"] == {"todo_for_supervisor": True, "todo_for_store": False}
        assert r1["todos"]["created_count"] == 1
        open1 = db.list_feishu_todos(conn, status="open")
        assert len(open1) == 1
        assert open1[0]["recipient_role"] == "supervisor"
        assert open1[0]["recipient_open_id"] == "ou_hc_1001"

        # Step 2：关闭督导待办、开启门店联络人待办 -> 督导 IM 卡片照常下发，旧督导 Todo 自动完成，新建门店 Todo
        ops.update_todo_settings(
            conn,
            todo_for_supervisor=False,
            todo_for_store=True,
            actor="superadmin",
            actor_role="admin",
        )
        http_calls.clear()
        cards_sent.clear()
        r2 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r2["supervisor_sent_count"] == 1
        assert cards_sent == ["ou_hc_1001"]  # IM 卡片不受关闭督导 Todo 影响
        assert r2["todos"]["todo_config"] == {"todo_for_supervisor": False, "todo_for_store": True}
        assert r2["todos"]["created_count"] == 1
        assert r2["todos"]["completed_count"] == 1
        open2 = db.list_feishu_todos(conn, status="open")
        assert len(open2) == 1
        assert open2[0]["recipient_role"] == "store"
        assert open2[0]["recipient_open_id"] == "ou_hc_2001"
        assert open2[0]["summary"] == "补全本店联系人信息：MS_TOG1 开关测试门店"

        # --dry-run JSON 摘要携带 todo_config
        r_dry = sync_job.run_reminders(conn, todo_client=client, dry_run=True)
        assert r_dry["todos"]["todo_config"] == {"todo_for_supervisor": False, "todo_for_store": True}
        assert r_dry["todos"]["planned_update_count"] == 1

        # Step 3：门店省市区补全 -> 门店联络人 Todo 自动完成
        ops.update_store(
            conn,
            "MS_TOG1",
            name="开关测试门店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "门店经理甲", "phone": "13500002001"}],
            actor="sup_a",
            resolver=_fake_resolver,
        )
        http_calls.clear()
        r3 = sync_job.run_reminders(conn, card_sender=fake_sender, todo_client=client)
        assert r3["incomplete_store_count"] == 0
        assert r3["todos"]["completed_count"] == 1
        assert db.list_feishu_todos(conn, status="open") == []
    finally:
        conn.close()


def test_contacts_notifications_and_todos_carry_explicit_action_links(tmp_path: Path, monkeypatch):
    import urllib.request

    captured: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        captured.append({"url": req.full_url, "body": body})
        return _FakeResp({
            "ok": True,
            "notify_ok": True,
            "todo_ok": True,
            "message_id": "om_contacts_1",
            "todo_result": {"ok": True, "task_guid": "guid_c_1", "action": "created"},
        })

    monkeypatch.setenv("LANXIN_LANCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("LANXIN_PUBLIC_BASE_URL", "https://portal.example.invalid")
    monkeypatch.delenv("CONTACTS_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("CONTACTS_NOTIFY_RULES_PATH", str(tmp_path / "contacts_rules.json"))
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert sync_job.get_public_base_url() == "https://portal.example.invalid/contacts"

    # 1) FeishuClient.send_text 默认附带结构化卡片 buttons（无裸露尾链污染正文），且支持自定义 buttons
    fc = feishu.FeishuClient()
    fc.send_text("ou_mgr_1", "请核对门店联系人")
    assert captured[-1]["body"]["action_url"] == "https://portal.example.invalid/contacts/"
    assert captured[-1]["body"]["action_label"] == "查看兰芯联络人"
    assert captured[-1]["body"]["text"] == "请核对门店联系人"
    assert captured[-1]["body"]["buttons"] == [
        {
            "label": "查看门店联络人",
            "url": "https://portal.example.invalid/contacts/",
            "type": "primary",
        }
    ]

    fc.send_text(
        "ou_mgr_1",
        "请查看指定门店联络人",
        buttons=[
            {
                "label": "查看门店联络人",
                "url": "https://portal.example.invalid/contacts/stores/YC-SH01",
                "type": "primary",
            }
        ],
    )
    assert captured[-1]["body"]["buttons"] == [
        {
            "label": "查看门店联络人",
            "url": "https://portal.example.invalid/contacts/stores/YC-SH01",
            "type": "primary",
        }
    ]

    # 2) 门店状态变更通知显式透传门店详情链接与结构化 buttons
    captured.clear()
    ops._notify_store_status_change(
        {
            "code": "YC-SH01",
            "name": "武汉光谷用户中心",
            "region": "华中区",
            "supervisor": {"name": "张督导", "open_id": "ou_sup_1"},
            "service_managers": [],
        },
        change_action="门店退网",
        actor="管理员",
        note="测试变更",
    )
    send_calls = [c["body"] for c in captured if c["url"].endswith("/api/v1/notify/send")]
    assert len(send_calls) >= 1
    assert send_calls[0]["action_url"] == "https://portal.example.invalid/contacts/stores/YC-SH01"
    assert send_calls[0]["action_label"] == "查看门店联络人"
    assert send_calls[0]["event_type"] == "store_status_changed"
    assert send_calls[0]["buttons"] == [
        {
            "label": "查看门店联络人",
            "url": "https://portal.example.invalid/contacts/stores/YC-SH01",
            "type": "primary",
        },
        {
            "label": "门店通讯录",
            "url": "https://portal.example.invalid/contacts/",
            "type": "default",
        },
    ]

    # 3) 每日巡检提醒卡片（含督导 + 管理员兜底）+ 待办均透传门店深链接与结构化 buttons
    conn = db.connect(tmp_path / "contacts_links.sqlite3")
    try:
        ops.create_store(
            conn,
            code="MS_LINK1",
            name="链接校验测试店",
            region="华中区",
            province="",
            city="",
            district="",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "经理甲", "phone": "13500002001"}],
            actor="seed",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_FALLBACK1",
            name="兜底告警测试店",
            region="华北区",
            province="",
            city="",
            district="",
            supervisor={"name": "", "phone": ""},
            service_managers=[],
            actor="seed",
            resolver=_fake_resolver,
        )
        captured.clear()
        res = sync_job.run_reminders(
            conn,
            im_client=fc,
            todo_client=None,
            admin_open_ids=["ou_admin_fallback_1"],
        )
        assert res["supervisor_sent_count"] == 1
        assert res["admin_sent_count"] == 1
        card_calls = [c["body"] for c in captured if c["url"].endswith("/api/v1/notify/send") and c["body"]["channel"] == "notify"]
        assert len(card_calls) == 2
        sup_call = next(b for b in card_calls if b.get("recipient_role") == "supervisor")
        adm_call = next(b for b in card_calls if b.get("recipient_role") == "admin")

        assert sup_call["action_url"] == "https://portal.example.invalid/contacts/stores/MS_LINK1/edit"
        assert sup_call["action_label"] == "前往补全门店信息"
        assert sup_call["buttons"][0] == {
            "label": "立即补全 MS_LINK1",
            "url": "https://portal.example.invalid/contacts/stores/MS_LINK1/edit",
            "type": "primary",
        }
        assert any(
            b["label"] == "查看门店联络人"
            and b["url"] == "https://portal.example.invalid/contacts/stores/MS_LINK1"
            for b in sup_call["buttons"]
        )
        # 卡片保留了自有快捷按钮（含 multi_url）
        btns = [el for el in sup_call["card"]["elements"] if el.get("tag") == "action"]
        assert len(btns) == 1
        assert btns[0]["actions"][0]["url"] == "https://portal.example.invalid/contacts/stores/MS_LINK1/edit"
        assert btns[0]["actions"][0]["multi_url"]["pc_url"] == "https://portal.example.invalid/contacts/stores/MS_LINK1/edit"

        # 管理员兜底告警卡片也透传结构化 buttons
        assert adm_call["buttons"][0]["type"] == "primary"
        assert "MS_FALLBACK1" in adm_call["buttons"][0]["url"]
        assert any(
            b["label"] == "查看门店联络人"
            and b["url"] == "https://portal.example.invalid/contacts/stores/MS_FALLBACK1"
            for b in adm_call["buttons"]
        )

        # 待办同样透传门店编辑链接（origin_url + description）
        todo_calls = [c["body"] for c in captured if c["url"].endswith("/api/v1/notify/send") and c["body"]["channel"] == "todo"]
        assert len(todo_calls) >= 1
        sup_todo = next(b for b in todo_calls if "MS_LINK1" in b["todo"]["summary"])
        assert sup_todo["todo"]["origin_url"] == "https://portal.example.invalid/contacts/stores/MS_LINK1/edit"
        assert sup_todo["todo"]["origin_title"] == "前往补全门店信息"
        assert "https://portal.example.invalid/contacts/stores/MS_LINK1/edit" in sup_todo["todo"]["description"]
    finally:
        conn.close()

