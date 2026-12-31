from __future__ import annotations

import json
import os

from mcp.server.mcpserver.exceptions import ResourceError, ToolError
import pytest

import sqlite3

from lanxin_mcp.masking import mask_vin
from lanxin_mcp.policy import TOOL_POLICIES
from lanxin_mcp.server import LanxinMCPServer
from tests.conftest import (
    VIN_A,
    VIN_B,
    base_claims,
    make_access_token,
    result_payload,
    set_access_token,
)

EXPECTED_TOOLS = {
    "whoami", "list_stores", "get_store", "list_supervisors",
    "report_snapshots", "report_summary", "report_exemptions", "report_detail",
    "nss_status", "nss_sent_log", "nss_weekly_reports",
    "vip_customers", "vip_status", "vip_recipients",
    "get_store_profile", "get_vehicle_profile", "get_owner_profile", "list_user_cohorts",
}


@pytest.fixture
def server(settings, verifier):
    return LanxinMCPServer(settings, token_verifier=verifier)


def token_for(settings, roles):
    return make_access_token(settings, base_claims(roles=roles))


async def tool_names(server, token):
    with set_access_token(token):
        return {t.name for t in await server.list_tools()}


async def test_list_tools_filtering_by_role(server, settings):
    all_tools = set(TOOL_POLICIES)
    read_tools = {k for k, p in TOOL_POLICIES.items() if not p.is_write}
    assert await tool_names(server, token_for(settings, ["lanxin-admin"])) == all_tools
    assert await tool_names(server, token_for(settings, ["lanxin-readonly-admin"])) == read_tools
    assert await tool_names(server, token_for(settings, ["lanxin-supervisor", "lanxin-app-report"])) == {
        "whoami", "list_stores", "get_store", "list_supervisors",
        "hub_list_announcements", "hub_get_announcement", "hub_list_access_requests",
        "report_snapshots", "report_summary", "report_exemptions", "report_detail",
    }
    assert await tool_names(server, token_for(settings, ["lanxin-app-report"])) == {
        "whoami", "list_stores", "get_store", "list_supervisors",
        "hub_list_announcements", "hub_get_announcement", "hub_list_access_requests",
        "report_snapshots", "report_summary",
    }
    assert await tool_names(server, token_for(settings, ["lanxin-app-nss", "lanxin-app-vip"])) == {
        "whoami", "list_stores", "get_store", "list_supervisors",
        "hub_list_announcements", "hub_get_announcement", "hub_list_access_requests",
        "nss_status", "nss_weekly_reports",
        "vip_status", "vip_recipients",
    }
    assert await tool_names(server, token_for(settings, [])) == {
        "whoami", "hub_list_announcements", "hub_get_announcement", "hub_list_access_requests",
    }
    with set_access_token(None):
        assert await server.list_tools() == []


async def test_all_14_tools_work_for_admin(server, settings):
    token = token_for(settings, ["lanxin-admin"])
    calls = {
        "whoami": {},
        "list_stores": {},
        "get_store": {"code_or_name": "TST0001"},
        "list_supervisors": {},
        "report_snapshots": {"limit": 5},
        "report_summary": {"table_key": "summary"},
        "report_detail": {"dataset": "task_items"},
        "report_exemptions": {},
        "nss_status": {},
        "nss_sent_log": {"limit": 5},
        "nss_weekly_reports": {},
        "vip_status": {},
        "vip_customers": {"limit": 5},
        "vip_recipients": {},
        "get_store_profile": {"store_code": "TST0001"},
        "get_vehicle_profile": {"vin": VIN_A},
        "get_owner_profile": {"owner_id": "CUST001"},
        "list_user_cohorts": {"entity_type": "vehicle", "cohort_id": "default-delivery"},
    }
    assert set(calls) == EXPECTED_TOOLS
    with set_access_token(token):
        for name, arguments in calls.items():
            result = await server.call_tool(name, arguments)
            assert getattr(result, "is_error", False) is False, name
            payload = result_payload(result)
            assert isinstance(payload, dict), name
            assert payload.get("ok") is True, (name, payload)

    # 校验关键返回内容
    with set_access_token(token):
        who = result_payload(await server.call_tool("whoami", {}))
        assert who["username"] == "alice" and who["global_role"] == "admin" and who["mcp_write_enabled"] is True
        assert EXPECTED_TOOLS.issubset(set(who["allowed_tools"])) and len(who["allowed_tools"]) == 39
        stores = result_payload(await server.call_tool("list_stores", {"region": "华南"}))
        assert stores["total"] == 1 and stores["items"][0]["code"] == "TST0001"
        store = result_payload(await server.call_tool("get_store", {"code_or_name": "样例乙城服务中心"}))
        assert store["found"] is True and store["store"]["code"] == "TST0002"
        sups = result_payload(await server.call_tool("list_supervisors", {}))
        assert sups["total"] == 2
        snaps = result_payload(await server.call_tool("report_snapshots", {"limit": 1}))
        assert snaps["total"] == 1 and snaps["items"][0]["snapshot_date"] == "2026-01-02"
        summary = result_payload(await server.call_tool("report_summary", {}))
        assert "meta" not in summary["payload"]
        assert "source" not in json.dumps(summary["payload"], ensure_ascii=False)
        detail = result_payload(await server.call_tool("report_detail", {"dataset": "first_service"}))
        assert detail["total"] == 2 and detail["items"][0]["vin"] == VIN_A  # admin full detail
        task = result_payload(await server.call_tool("report_detail", {"dataset": "task_items"}))
        assert task["items"][0]["user_phone"] == "000****0001"
        ex = result_payload(await server.call_tool("report_exemptions", {}))
        assert ex["total"] == 2 and ex["items"][0]["vin"] == "LTESTVIN000000006"  # admin full detail
        nss_status = result_payload(await server.call_tool("nss_status", {}))
        assert nss_status["store_count"] == 2 and nss_status["pending_count"] == 2
        sent = result_payload(await server.call_tool("nss_sent_log", {}))
        assert sent["total"] == 2 and sent["items"][0]["recipients"][0]["phone"] == "000****0001"
        weekly = result_payload(await server.call_tool("nss_weekly_reports", {}))
        assert weekly["total"] == 2
        vip_status = result_payload(await server.call_tool("vip_status", {}))
        assert vip_status["vip_count"] == 2
        vip_customers = result_payload(await server.call_tool("vip_customers", {}))
        assert vip_customers["total"] == 2 and vip_customers["items"][0]["name"] == "张三"
        assert vip_customers["items"][0]["entity_type"] == "vehicle"
        assert vip_customers["items"][0]["vehicle_url"] == f"https://mcp.example.invalid/segments/vehicles/{VIN_A}"
        assert vip_customers["items"][0]["owner_url"] == "https://mcp.example.invalid/segments/owners/CUST001"
        assert sent["items"][0]["entity_type"] == "vehicle"
        assert sent["items"][0]["vehicle_url"] == f"https://mcp.example.invalid/segments/vehicles/{VIN_A}"
        assert sent["items"][0]["owner_url"] == "https://mcp.example.invalid/segments/owners/CUST001"

        veh_prof = result_payload(await server.call_tool("get_vehicle_profile", {"vin": VIN_A}))
        assert veh_prof["ok"] is True and veh_prof["found"] is True
        assert veh_prof["entity_type"] == "vehicle"
        assert veh_prof["vehicle_url"] == f"https://mcp.example.invalid/segments/vehicles/{VIN_A}"
        assert veh_prof["owner_url"] == "https://mcp.example.invalid/segments/owners/CUST001"
        assert veh_prof["vehicle"]["owner_phone"] == "000****0001"

        own_prof = result_payload(await server.call_tool("get_owner_profile", {"owner_id": "CUST001"}))
        assert own_prof["ok"] is True and own_prof["found"] is True
        assert own_prof["entity_type"] == "person"
        assert own_prof["owner_url"] == "https://mcp.example.invalid/segments/owners/CUST001"
        assert own_prof["vehicle_url"] == f"https://mcp.example.invalid/segments/vehicles/{VIN_A}"
        assert own_prof["owner"]["vehicles"][0]["entity_type"] == "vehicle"

        cohorts_p = result_payload(await server.call_tool("list_user_cohorts", {"entity_type": "person", "cohort_id": "base-person-owners"}))
        assert cohorts_p["ok"] is True and cohorts_p["total"] == 1
        assert cohorts_p["items"][0]["entity_type"] == "person"
        assert cohorts_p["records"][0]["entity_type"] == "person"
        assert cohorts_p["records"][0]["owner_url"] == "https://mcp.example.invalid/segments/owners/CUST001"
        assert cohorts_p["records"][0]["vehicle_url"] == f"https://mcp.example.invalid/segments/vehicles/{VIN_A}"

        cohorts_s = result_payload(await server.call_tool("list_user_cohorts", {"entity_type": "store", "cohort_id": "direct-stores"}))
        assert cohorts_s["ok"] is True and cohorts_s["total"] == 6
        assert cohorts_s["items"][0]["id"] == "base-store-directory"
        assert cohorts_s["items"][0]["entity_type"] == "store"
        assert cohorts_s["items"][0]["entity_label"] == "店"
        assert cohorts_s["items"][0]["store_url"] == "https://mcp.example.invalid/segments/stores"
        assert cohorts_s["selected_cohort"]["id"] == "direct-stores"
        assert cohorts_s["records_total"] == 1
        assert cohorts_s["records"][0]["store_code"] == "TST0001"
        assert cohorts_s["records"][0]["store_type"] == "直营店"
        assert cohorts_s["records"][0]["store_url"] == "https://mcp.example.invalid/segments/stores/TST0001"
        assert set(cohorts_s["records"][0]["store_urls"]) == {
            "groups", "contacts", "cleaner", "report", "nss", "accident", "vip"
        }

        store_prof = result_payload(await server.call_tool("get_store_profile", {"store_code": "TST0001"}))
        assert store_prof["ok"] is True and store_prof["found"] is True
        assert store_prof["entity_type"] == "store"
        assert store_prof["store_url"] == "https://mcp.example.invalid/segments/stores/TST0001"
        assert store_prof["store_urls"]["contacts"] == "https://mcp.example.invalid/contacts/stores/TST0001"
        assert store_prof["store_urls"]["vip"] == "https://mcp.example.invalid/vip/stores/TST0001"
        st_obj = store_prof["store"]
        assert st_obj["full_name"] == "甲城云驰汽车销售服务有限公司"
        assert st_obj["store_type"] == "直营店"
        assert st_obj["store_func"] == "交付+服务"
        assert st_obj["vehicle_count"] == 1
        assert st_obj["owner_count"] == 1
        assert st_obj["vip_owner_count"] == 1
        assert st_obj["group_count"] == 1
        assert "甲城老别名店" in st_obj["aliases"]
        assert "direct-stores" in st_obj["segments"]

        vip_recips = result_payload(await server.call_tool("vip_recipients", {}))
        assert vip_recips["total"] == 2
        assert "open_id" not in json.dumps(vip_recips, ensure_ascii=False)


async def test_user_denied_report_detail_and_audit_written(server, settings):
    token = make_access_token(settings, base_claims(roles=["lanxin-app-report"]), token="jwt-token-raw-should-not-appear")
    with set_access_token(token):
        with pytest.raises(ToolError) as exc:
            await server.call_tool("report_detail", {"dataset": "task_items"})
    assert "无权调用该工具" in str(exc.value)

    audit_path = settings.audit_log
    lines = [json.loads(line) for line in open(audit_path, encoding="utf-8").read().splitlines()]
    assert len(lines) == 1
    entry = lines[0]
    assert entry["actor"] == "alice"
    assert entry["global_role"] == "user"
    assert entry["tool"] == "report_detail"
    assert entry["ok"] is False
    assert "无权调用该工具" in entry["error"]
    assert entry["args"]["dataset"] == "task_items"
    assert "duration_ms" in entry
    raw = open(audit_path, encoding="utf-8").read()
    assert token.token not in raw
    assert "jwt-token-raw-should-not-appear" not in raw
    assert (os.stat(audit_path).st_mode & 0o777) == 0o600

    # 无系统权限时 nss_status 也被拒绝
    with set_access_token(token):
        with pytest.raises(ToolError):
            await server.call_tool("nss_status", {})


async def test_user_can_call_report_summary_and_gets_masked(server, settings):
    conn = sqlite3.connect(str(settings.reportdb_path))
    conn.executemany(
        "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,evidence,"
        "requested_by,requested_at,request_snapshot,status,reviewed_by,reviewed_at,review_comment,kind) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (VIN_A, VIN_A, "first_service", "TST0001", "门店甲", "华南区", "其他",
             "本人原因", "本人证据", "alice", "2026-01-02 10:00:00", "2026-01-02",
             "pending", "00000000001", "2026-01-03 10:00:00", "本人意见", "exempt"),
            (VIN_B, VIN_B, "first_service", "TST0001", "门店甲", "华南区", "其他",
             "他人机密原因", "他人机密证据", "other-user", "2026-01-02 10:00:00", "2026-01-02",
             "approved", "00000000002", "2026-01-03 10:00:00", "他人意见", "exempt"),
        ],
    )
    conn.commit()
    conn.close()
    token = make_access_token(settings, base_claims(roles=["lanxin-app-report", "lanxin-app-groups"]))
    with set_access_token(token):
        res = await server.call_tool("report_summary", {})
        assert getattr(res, "is_error", False) is False
        # 普通用户（user）严禁调用单客/单车明细及豁免下钻工具
        for blocked_tool, args in (
            ("report_exemptions", {}),
            ("report_detail", {"dataset": "first_service"}),
            ("get_vehicle_profile", {"vin": VIN_A}),
            ("get_owner_profile", {"owner_id": "CUST001"}),
        ):
            with pytest.raises(ToolError):
                await server.call_tool(blocked_tool, args)
        # 普通用户查询人/车用户分群仅返回分群汇总，不返回单客明细
        coh = result_payload(await server.call_tool("list_user_cohorts", {"entity_type": "person", "cohort_id": "base-person-owners"}))
        assert coh["ok"] is True and coh["records"] == [] and coh["records_total"] == 0
        me = result_payload(await server.call_tool("whoami", {}))
        assert me["global_role"] == "user" and me["mcp_write_enabled"] is False


async def test_supervisor_full_detail_and_audit_redacts_args(server, settings):
    token = token_for(settings, ["lanxin-supervisor", "lanxin-app-report"])
    with set_access_token(token):
        detail = result_payload(await server.call_tool("report_detail", {"dataset": "first_service"}))
        assert detail["items"][0]["vin"] == VIN_A
        # 审计参数中疑似完整 VIN 的查询条件也需脱敏
        await server.call_tool("list_stores", {"q": VIN_A})
    raw = open(settings.audit_log, encoding="utf-8").read()
    assert VIN_A not in raw
    entries = [json.loads(line) for line in raw.splitlines()]
    assert all(e["ok"] is True and e["protocol_ok"] is True and e["business_ok"] is True for e in entries)
    assert entries[0]["actor"] == "alice" and entries[0]["global_role"] == "supervisor"
    assert entries[1]["args"]["q"]["present"] is True and entries[1]["args"]["q"]["length"] == len(VIN_A)


async def test_resources_filtering_and_permission(server, settings):
    admin_token = token_for(settings, ["lanxin-admin"])
    with set_access_token(admin_token):
        resources = await server.list_resources()
        uris = {str(r.uri) for r in resources}
        assert uris == {"lanxin://stores", "lanxin://reports/latest-summary"}
        stores_contents = await server.read_resource("lanxin://stores")
        content = list(stores_contents)[0].content
        stores_payload = json.loads(content)
        assert stores_payload["total"] == 2
        assert "by_region" in stores_payload and "stores" in stores_payload
        summary_contents = await server.read_resource("lanxin://reports/latest-summary")
        summary_payload = json.loads(list(summary_contents)[0].content)
        assert summary_payload["ok"] is True
        assert "meta" not in summary_payload["payload"]
        assert "source" not in json.dumps(summary_payload["payload"], ensure_ascii=False)

    nss_token = token_for(settings, ["lanxin-app-nss"])
    with set_access_token(nss_token):
        resources = await server.list_resources()
        assert {str(r.uri) for r in resources} == {"lanxin://stores"}
        assert json.loads(list(await server.read_resource("lanxin://stores"))[0].content)["total"] == 2
        with pytest.raises(ResourceError) as exc:
            await server.read_resource("lanxin://reports/latest-summary")
        assert "无权读取该资源" in str(exc.value)

    report_token = token_for(settings, ["lanxin-app-report"])
    with set_access_token(report_token):
        assert {str(r.uri) for r in await server.list_resources()} == {
            "lanxin://stores", "lanxin://reports/latest-summary",
        }

    nobody = token_for(settings, [])
    with set_access_token(nobody):
        assert await server.list_resources() == []
        with pytest.raises(ResourceError):
            await server.read_resource("lanxin://stores")
    with set_access_token(None):
        assert await server.list_resources() == []
        with pytest.raises(ResourceError):
            await server.read_resource("lanxin://stores")


async def test_audit_records_business_failure_and_resource_events(server, settings):
    admin = token_for(settings, ["lanxin-admin"])
    with set_access_token(admin):
        missing = await server.call_tool("get_store", {"code_or_name": "不存在"})
        assert getattr(missing, "is_error", False) is False
        assert result_payload(missing)["ok"] is False
        contents = await server.read_resource("lanxin://stores")
        assert json.loads(list(contents)[0].content)["ok"] is True
    nss = token_for(settings, ["lanxin-app-nss"])
    with set_access_token(nss):
        with pytest.raises(ResourceError):
            await server.read_resource("lanxin://reports/latest-summary")
    entries = [json.loads(line) for line in open(settings.audit_log, encoding="utf-8").read().splitlines()]
    assert len(entries) == 3
    business_fail, res_ok, res_denied = entries
    assert business_fail["kind"] == "tool" and business_fail["tool"] == "get_store"
    assert business_fail["protocol_ok"] is True and business_fail["business_ok"] is False
    assert business_fail["ok"] is False and business_fail["error_code"] == "business_error"
    assert res_ok["kind"] == "resource" and res_ok["resource"] == "lanxin://stores"
    assert res_ok["ok"] is True and res_ok["protocol_ok"] is True and res_ok["business_ok"] is True
    assert res_denied["kind"] == "resource" and res_denied["resource"] == "lanxin://reports/latest-summary"
    assert res_denied["ok"] is False and res_denied["error_code"] == "forbidden_resource"


async def test_whoami_and_audit_mask_phone_form_account(server, settings):
    claims = base_claims(name="00000000001", displayName="00000000001", roles=["lanxin-app-report"])
    token = make_access_token(settings, claims)
    with set_access_token(token):
        me = result_payload(await server.call_tool("whoami", {}))
        assert me["username"] == "000****0001"
        assert me["display_name"] == "000****0001"
    raw = open(settings.audit_log, encoding="utf-8").read()
    assert "00000000001" not in raw
    entry = json.loads(raw.splitlines()[0])
    assert entry["actor"] == "000****0001"


async def test_unregistered_tool_name_not_logged_raw(server, settings):
    token = token_for(settings, ["lanxin-app-report"])
    with set_access_token(token):
        with pytest.raises(ToolError):
            await server.call_tool("00000000001", {})
    raw = open(settings.audit_log, encoding="utf-8").read()
    assert "00000000001" not in raw
    entry = json.loads(raw.splitlines()[0])
    assert entry["tool"] == "<unknown>"
    assert entry["ok"] is False and entry["protocol_ok"] is False
