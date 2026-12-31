"""超级管理员督导与区域管理（db / ops / sync_job）全量测试（合成测试手机号，零真实 PII）。"""

from __future__ import annotations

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

from lanxin_contacts import db, ops, sync_job  # noqa: E402


def _fake_resolver(phones: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in phones:
        if p.endswith("9999"):
            continue
        if len(p) == 11 and p.startswith("1"):
            out[p] = f"ou_hc_{p[-4:]}"
    return out


def test_auto_backfill_from_existing_stores_and_no_resurrection(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 空库不应标记已初始化
        assert ops.ensure_supervisors_synced_from_stores(conn) is False
        assert db.get_meta(conn, "supervisors_initialized", "") == ""

        # 华中区有 2 家归督导甲、1 家归督导乙 -> 自动初始化时华中区应归门店数更多的督导甲
        for code, sup_name, sup_phone in (
            ("MSHZ01", "督导甲", "18100001001"),
            ("MSHZ02", "督导甲", "18100001001"),
            ("MSHZ03", "督导乙", "18100001002"),
        ):
            ops.create_store(
                conn,
                code=code,
                name=f"华中测试店{code}",
                region="华中区",
                province="湖北省",
                city="武汉市",
                district="江夏区",
                supervisor={"name": sup_name, "phone": sup_phone},
                actor="admin",
                resolver=_fake_resolver,
            )

        # 华东区 1 家归督导乙
        ops.create_store(
            conn,
            code="MSHD01",
            name="华东测试店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            actor="admin",
            resolver=_fake_resolver,
        )

        # 一家已退网历史门店（其历史督导不应被回填为在职托管督导）
        ops.create_store(
            conn,
            code="MSRET01",
            name="退网老店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={"name": "历史退网督导", "phone": "18100001099"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MSRET01", reason="退网", actor="admin")

        sups = ops.list_supervisors(conn, status="active")
        assert db.get_meta(conn, "supervisors_initialized") == "1"
        assert ops.ensure_supervisors_synced_from_stores(conn) is False  # 幂等

        by_name = {s["name"]: s for s in sups}
        assert set(by_name.keys()) == {"督导甲", "督导乙"}
        assert by_name["督导甲"]["managed"] is True
        assert isinstance(by_name["督导甲"]["id"], int)
        assert by_name["督导甲"]["managed_regions"] == ["华中区"]
        assert by_name["督导甲"]["store_count"] == 2
        assert by_name["督导乙"]["managed_regions"] == ["华东区"]
        assert by_name["督导乙"]["regions"] == ["华东区", "华中区"]
        assert by_name["督导乙"]["store_count"] == 2

        # status="all" 时，已退网历史督导以 unmanaged 形态展示
        all_sups = {s["name"]: s for s in ops.list_supervisors(conn, status="all")}
        assert all_sups["历史退网督导"]["managed"] is False
        assert all_sups["历史退网督导"]["id"] is None
        assert all_sups["历史退网督导"]["store_count"] == 1

        # 删除全部托管督导后，绝不会重新复活
        for sp in list(sups):
            ops.delete_supervisor(conn, sp["id"], actor="superadmin", actor_role="admin")
        assert ops.list_supervisors(conn, status="active") == []
        assert ops.ensure_supervisors_synced_from_stores(conn) is False
    finally:
        conn.close()


def test_create_zero_store_multi_region_and_region_takeover(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 预置老督导及华东区 2 家在网店 + 1 家退网店
        ops.create_store(
            conn,
            code="MSHD01",
            name="杭州店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "旧督导", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSHD02",
            name="南京店",
            region="华东区",
            province="江苏省",
            city="南京市",
            district="鼓楼区",
            supervisor={"name": "旧督导", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSHD_RET",
            name="退网华东店",
            region="华东区",
            province="浙江省",
            city="宁波市",
            district="海曙区",
            supervisor={"name": "旧督导", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MSHD_RET", reason="历史退网", actor="admin")

        # 参数校验
        with pytest.raises(ops.ValidationError, match="督导姓名"):
            ops.create_supervisor(conn, name="  ", actor="admin", actor_role="admin")
        with pytest.raises(ops.ValidationError, match="手机号格式不正确"):
            ops.create_supervisor(conn, name="非法手机督导", phone="12345", actor="admin", actor_role="admin")

        # 1) 新增 0 门店 + 自定义区域 + 华中别名归一化
        zero_sup, warns0, meta0 = ops.create_supervisor(
            conn,
            name="新拓督导",
            phone="13800002001",
            regions=["东北区", "华中1区", "华中2区"],
            note="负责东北及华中拓展",
            actor="superadmin",
            actor_role="admin",
            resolver=_fake_resolver,
        )
        assert warns0 == []
        assert zero_sup["managed"] is True
        assert zero_sup["store_count"] == 0
        assert zero_sup["open_id"] == "ou_hc_2001"
        assert zero_sup["managed_regions"] == ["东北区", "华中区"]
        assert meta0 == {"updated_stores": 0, "reassigned_regions": {}}
        assert "东北区" in ops.list_regions(conn)

        # 0 门店托管督导出现在 list_supervisors 中
        listed = {s["name"]: s for s in ops.list_supervisors(conn, status="active")}
        assert "新拓督导" in listed
        assert listed["新拓督导"]["store_count"] == 0

        # 重名冲突拦截
        with pytest.raises(ops.ConflictError, match="已存在"):
            ops.create_supervisor(conn, name="新拓督导", phone="13800002002", actor="superadmin")

        # 2) 新增督导接管「华东区」并同步 2 家在网店（不改退网店历史快照）
        new_hd, warns1, meta1 = ops.create_supervisor(
            conn,
            name="华东新督导",
            phone="13800003001",
            regions=["华东区", "华南"],
            actor="superadmin",
            actor_role="admin",
            resolver=_fake_resolver,
        )
        assert warns1 == []
        assert meta1["updated_stores"] == 2
        assert meta1["reassigned_regions"] == {"华东区": "旧督导"}
        assert new_hd["managed_regions"] == ["华东区", "华南区"]
        assert new_hd["store_count"] == 2

        assert ops.get_store(conn, "MSHD01")["supervisor"] == {
            "name": "华东新督导",
            "phone": "13800003001",
            "open_id": "ou_hc_3001",
        }
        assert ops.get_store(conn, "MSHD02")["supervisor"]["name"] == "华东新督导"
        # 退网门店保留原历史督导
        assert ops.get_store(conn, "MSHD_RET")["supervisor"]["name"] == "旧督导"

        # 旧督导的 managed_regions 不再包含华东区
        old_sup = next(s for s in ops.list_supervisors(conn) if s["name"] == "旧督导")
        assert "华东区" not in old_sup["managed_regions"]
        assert len(ops.list_audit_logs(conn, action="create_supervisor")) == 2
    finally:
        conn.close()


def test_update_supervisor_rename_phone_reresolve_and_region_changes(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 构造 3 个区域的在网门店
        ops.create_store(
            conn,
            code="MSHB01",
            name="青岛店",
            region="华北区",
            province="山东省",
            city="青岛市",
            district="市北区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSHZ01",
            name="武汉店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MSXN01",
            name="重庆店",
            region="西南区",
            province="重庆市",
            city="重庆市",
            district="南岸区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            actor="admin",
            resolver=_fake_resolver,
        )
        # 华南区一家特派给督导甲（不在其 managed_regions，用于验证改名/改号同步一致性）
        ops.create_store(
            conn,
            code="MSHN01",
            name="深圳特派店",
            region="华南区",
            province="广东省",
            city="深圳市",
            district="宝安区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )

        # 初始化并给督导甲明确管辖 华北区+华中区，督导乙管辖 西南区
        sups = {s["name"]: s for s in ops.list_supervisors(conn)}
        sup_a_id = sups["督导甲"]["id"]
        sup_b_id = sups["督导乙"]["id"]
        # 调整督导甲的托管区域仅含 华北区、华中区（去掉华南区方便测“非托管区随改名同步”）
        ops.update_supervisor(
            conn,
            sup_a_id,
            name="督导甲",
            phone="18100001001",
            regions=["华北区", "华中区"],
            sync_stores=False,
            actor="superadmin",
            actor_role="admin",
            resolver=_fake_resolver,
        )

        # 重名冲突 & 不存在 ID 校验
        with pytest.raises(ops.ConflictError, match="已存在"):
            ops.update_supervisor(conn, sup_a_id, name="督导乙", phone="18100001001", regions=["华北区"])
        with pytest.raises(ops.NotFoundError):
            ops.update_supervisor(conn, 99999, name="不存在", phone="", regions=[])

        # 编辑督导甲：改名 + 换手机号（重新解析 open_id）+ 去掉华中区 + 接管西南区（原属督导乙）
        updated, warns, meta = ops.update_supervisor(
            conn,
            sup_a_id,
            name="督导甲新名",
            phone="18100005555",
            regions=["华北区", "西南区"],
            note="跨区调整",
            sync_stores=True,
            actor="superadmin",
            actor_role="admin",
            resolver=_fake_resolver,
        )
        assert warns == []
        assert updated["name"] == "督导甲新名"
        assert updated["phone"] == "18100005555"
        assert updated["open_id"] == "ou_hc_5555"  # 换号后重新解析
        assert updated["managed_regions"] == ["华北区", "西南区"]
        assert meta["reassigned_regions"] == {"西南区": "督导乙"}
        assert meta["cleared_stores"] == 1  # MSHZ01 华中区被移除
        assert meta["updated_stores"] == 3  # MSHB01(保留区) + MSXN01(新接管区) + MSHN01(原名下特派店随改名换号同步)

        assert ops.get_store(conn, "MSHB01")["supervisor"] == {
            "name": "督导甲新名",
            "phone": "18100005555",
            "open_id": "ou_hc_5555",
        }
        assert ops.get_store(conn, "MSXN01")["supervisor"]["open_id"] == "ou_hc_5555"
        assert ops.get_store(conn, "MSHN01")["supervisor"]["name"] == "督导甲新名"
        # 被移出区域的门店督导已清空
        assert ops.get_store(conn, "MSHZ01")["supervisor"] == {"name": "", "phone": "", "open_id": ""}
        # 督导乙不再拥有西南区
        assert ops.get_supervisor(conn, sup_b_id)["managed_regions"] == []
        assert len(ops.list_audit_logs(conn, action="update_supervisor")) == 2
    finally:
        conn.close()


def test_delete_supervisor_with_and_without_transfer_and_retired_history(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        ops.create_store(
            conn,
            code="MS_A1",
            name="华中店A1",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_A_RET",
            name="华中退网店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MS_A_RET", reason="历史退网", actor="admin")

        ops.create_store(
            conn,
            code="MS_B1",
            name="华东店B1",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "督导乙", "phone": "18100001002"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_C1",
            name="西南店C1",
            region="西南区",
            province="重庆市",
            city="重庆市",
            district="南岸区",
            supervisor={"name": "督导丙", "phone": "18100001003"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_C_RET",
            name="西南退网店",
            region="西南区",
            province="重庆市",
            city="重庆市",
            district="渝北区",
            supervisor={"name": "督导丙", "phone": "18100001003"},
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.retire_store(conn, "MS_C_RET", reason="退网留档", actor="admin")

        sups = {s["name"]: s for s in ops.list_supervisors(conn)}
        sup_a_id = sups["督导甲"]["id"]
        sup_b_id = sups["督导乙"]["id"]
        sup_c_id = sups["督导丙"]["id"]

        # 异常校验：不能移交给自己 / 不存在的 ID
        with pytest.raises(ops.ValidationError, match="本人"):
            ops.delete_supervisor(conn, sup_a_id, transfer_to_id=sup_a_id, actor="superadmin")
        with pytest.raises(ops.NotFoundError):
            ops.delete_supervisor(conn, sup_a_id, transfer_to_id=99999, actor="superadmin")
        with pytest.raises(ops.NotFoundError):
            ops.delete_supervisor(conn, 99999, actor="superadmin")

        # 1) 删除督导甲并移交至督导乙
        res_t = ops.delete_supervisor(
            conn,
            sup_a_id,
            transfer_to_id=sup_b_id,
            actor="superadmin",
            actor_role="admin",
        )
        assert res_t["deleted"]["name"] == "督导甲"
        assert res_t["transferred_to"] == "督导乙"
        assert res_t["transferred_regions"] == ["华中区"]
        assert res_t["affected_stores"] == 1
        assert ops.get_supervisor(conn, sup_a_id) is None
        sup_b_after = ops.get_supervisor(conn, sup_b_id)
        assert sup_b_after is not None
        assert sup_b_after["managed_regions"] == ["华东区", "华中区"]
        assert sup_b_after["store_count"] == 2
        assert ops.get_store(conn, "MS_A1")["supervisor"]["name"] == "督导乙"
        # 退网门店保留原历史督导甲
        assert ops.get_store(conn, "MS_A_RET")["supervisor"]["name"] == "督导甲"

        # 2) 删除督导丙且不移交
        res_d = ops.delete_supervisor(
            conn,
            sup_c_id,
            transfer_to_id=None,
            actor="superadmin",
            actor_role="admin",
        )
        assert res_d["deleted"]["name"] == "督导丙"
        assert res_d["transferred_to"] == ""
        assert res_d["transferred_regions"] == []
        assert res_d["affected_stores"] == 1
        assert ops.get_supervisor(conn, sup_c_id) is None
        assert ops.get_store(conn, "MS_C1")["supervisor"] == {"name": "", "phone": "", "open_id": ""}
        # 退网门店保留历史督导丙
        assert ops.get_store(conn, "MS_C_RET")["supervisor"]["name"] == "督导丙"
        # supervisor_regions 已 CASCADE 清除西南区
        row = conn.execute("SELECT 1 FROM supervisor_regions WHERE region = '西南区'").fetchone()
        assert row is None
        assert len(ops.list_audit_logs(conn, action="delete_supervisor")) == 2
    finally:
        conn.close()


def test_resolve_missing_open_ids_updates_supervisors_and_contacts(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 0 门店督导，初始未解析 open_id
        sup, _, _ = ops.create_supervisor(
            conn,
            name="待补全督导",
            phone="13800004001",
            regions=["华东区"],
            resolve_feishu=False,
            actor="admin",
        )
        assert sup["open_id"] == ""

        # 一家门店，售后负责人未解析 open_id
        ops.create_store(
            conn,
            code="MS_OID01",
            name="补全测试店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="江夏区",
            supervisor={"name": "督导甲", "phone": "18100001001"},
            service_managers=[{"name": "经理一", "phone": "13500004002"}],
            resolve_feishu=False,
            actor="admin",
        )

        res = ops.resolve_missing_open_ids(conn, actor="admin", actor_role="admin", resolver=_fake_resolver)
        # 1 条 supervisors + 2 条 store_contacts（督导甲 + 经理一）
        assert res["checked"] == 3
        assert res["resolved"] == 3
        assert res["remaining"] == 0

        sup_after = ops.get_supervisor(conn, sup["id"])
        assert sup_after is not None and sup_after["open_id"] == "ou_hc_4001"
        st_after = ops.get_store(conn, "MS_OID01")
        assert st_after["supervisor"]["open_id"] == "ou_hc_1001"
        assert st_after["service_managers"][0]["open_id"] == "ou_hc_4002"

        # 再次执行无缺失
        res2 = ops.resolve_missing_open_ids(conn, resolver=_fake_resolver)
        assert res2["checked"] == 0 and res2["resolved"] == 0 and res2["remaining"] == 0
    finally:
        conn.close()


def test_sync_job_prefers_managed_regional_supervisor_without_overwriting_existing(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    try:
        # 1) 超级管理员在督导主表中将「华东区」设为「托管新督导」
        ops.create_supervisor(
            conn,
            name="托管新督导",
            phone="18100005555",
            regions=["华东区"],
            actor="superadmin",
            actor_role="admin",
            resolver=_fake_resolver,
        )

        # 2) 库中预置 2 家华东门店：1 家已有特派督导（不可被覆盖），1 家缺督导（应优先填托管新督导）
        ops.create_store(
            conn,
            code="MS_CUSTOM",
            name="特派督导华东店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="西湖区",
            supervisor={"name": "特派督导", "phone": "18100008888"},
            service_managers=[{"name": "经理一", "phone": "13500002001"}],
            actor="admin",
            resolver=_fake_resolver,
        )
        ops.create_store(
            conn,
            code="MS_MISSING",
            name="缺督导华东店",
            region="华东区",
            province="浙江省",
            city="杭州市",
            district="余杭区",
            supervisor={},
            service_managers=[{"name": "经理二", "phone": "13500002002"}],
            actor="admin",
            resolver=_fake_resolver,
        )

        # Bitable 伴随「督导表」仍为旧督导，且包含西南区（未在托管督导表中配置）
        bitable_sup_rows = [
            {
                "record_id": "bs1",
                "fields": {
                    "省": "浙江省",
                    "市": "杭州市",
                    "售后大区": "华东区",
                    "督导": [{"id": "ou_bt_old", "name": "旧表督导"}],
                    "督导手机号": "18100001002",
                },
            },
            {
                "record_id": "bs2",
                "fields": {
                    "省": "重庆市",
                    "市": "重庆市",
                    "售后大区": "西南区",
                    "督导": [{"id": "ou_bt_xn", "name": "表督导丙"}],
                    "督导手机号": "18100001003",
                },
            },
        ]
        source_records = [
            {
                "record_id": "r1",
                "fields": {
                    "门店编码": "MS_CUSTOM",
                    "门店名称": "特派督导华东店",
                    "售后区域": "东区",
                    "省份": "浙江省",
                    "城市": "杭州市",
                    "区": "西湖区",
                },
            },
            {
                "record_id": "r2",
                "fields": {
                    "门店编码": "MS_MISSING",
                    "门店名称": "缺督导华东店",
                    "售后区域": "东区",
                    "省份": "浙江省",
                    "城市": "杭州市",
                    "区": "余杭区",
                },
            },
            {
                "record_id": "r3",
                "fields": {
                    "门店编码": "MS_NEW_HD",
                    "门店名称": "新入网华东店",
                    "售后区域": "东区",
                    "省份": "浙江省",
                    "城市": "杭州市",
                    "区": "上城区",
                },
            },
            {
                "record_id": "r4",
                "fields": {
                    "门店编码": "MS_NEW_XN",
                    "门店名称": "新入网西南店",
                    "售后区域": "西南区",
                    "省份": "重庆市",
                    "城市": "重庆市",
                    "区": "南岸区",
                },
            },
        ]

        res = sync_job.sync_from_bitable(
            conn,
            source_records=source_records,
            supervisor_rows=bitable_sup_rows,
            resolver=_fake_resolver,
            do_export=False,
            keep_bitable_open_ids=False,
        )
        assert sorted(res["added_codes"]) == ["MS_NEW_HD", "MS_NEW_XN"]

        # 新华东店优先取托管督导主表（非 Bitable 旧表督导）
        assert ops.get_store(conn, "MS_NEW_HD")["supervisor"] == {
            "name": "托管新督导",
            "phone": "18100005555",
            "open_id": "ou_hc_5555",
        }
        # 缺督导的已有华东店优先由托管督导主表补齐
        assert ops.get_store(conn, "MS_MISSING")["supervisor"] == {
            "name": "托管新督导",
            "phone": "18100005555",
            "open_id": "ou_hc_5555",
        }
        # 已有特派督导的门店不被覆盖
        assert ops.get_store(conn, "MS_CUSTOM")["supervisor"] == {
            "name": "特派督导",
            "phone": "18100008888",
            "open_id": "ou_hc_8888",
        }
        # 未配置托管督导的西南区平滑回退到 Bitable 伴随督导表
        assert ops.get_store(conn, "MS_NEW_XN")["supervisor"] == {
            "name": "表督导丙",
            "phone": "18100001003",
            "open_id": "ou_hc_1003",
        }
    finally:
        conn.close()
