from __future__ import annotations

from dataclasses import replace
import json
import logging
import sys

from lanxin_mcp.policy import (
    FULL_DETAIL_ROLES,
    ROLES,
    TOOL_POLICIES,
    LanxinPrincipal,
    can_call_tool,
    full_detail_for,
    principal_from_access_token,
    principal_from_claims,
)
from tests.conftest import base_claims, make_access_token

EXPECTED_READ_TOOLS = {
    "whoami", "list_stores", "get_store", "list_supervisors",
    "hub_list_announcements", "hub_get_announcement", "hub_list_access_requests",
    "report_snapshots", "report_summary", "report_exemptions", "report_detail",
    "nss_status", "nss_sent_log", "nss_weekly_reports",
    "vip_customers", "vip_status", "vip_recipients",
    "get_store_profile", "get_vehicle_profile", "get_owner_profile", "list_user_cohorts", "list_store_mappings",
    "accident_summary", "accident_orders",
    "cleaner_summary", "cleaner_groups",
    "lanclaw_overview", "lanclaw_logs",
    "dms_sync_status",
}
EXPECTED_WRITE_TOOLS = {
    "admin_publish_announcement", "admin_recall_announcement", "admin_review_access_request",
    "admin_update_account_permissions", "admin_review_report_exemption", "admin_update_store_contact",
    "admin_set_store_mapping", "admin_create_cohort", "admin_assign_wecom_group", "admin_send_lanclaw_message",
}
EXPECTED_TOOLS = EXPECTED_READ_TOOLS | EXPECTED_WRITE_TOOLS


def principal_for(roles, **kwargs):
    return principal_from_claims(base_claims(roles=roles), **kwargs)


def test_tool_policies_complete_and_correct():
    assert set(TOOL_POLICIES) == EXPECTED_TOOLS
    assert len(EXPECTED_READ_TOOLS) == 29 and len(EXPECTED_WRITE_TOOLS) == 10
    assert len(TOOL_POLICIES) == 39
    assert TOOL_POLICIES["whoami"].system is None
    assert TOOL_POLICIES["whoami"].min_role == "user"
    for name in ("list_stores", "get_store", "list_supervisors"):
        assert TOOL_POLICIES[name].system == "any"
        assert TOOL_POLICIES[name].min_role == "user"
    for name in ("report_snapshots", "report_summary"):
        assert TOOL_POLICIES[name].system == "report"
        assert TOOL_POLICIES[name].min_role == "user"
    for name in ("report_detail", "report_exemptions"):
        assert TOOL_POLICIES[name].system == "report"
        assert TOOL_POLICIES[name].min_role == "store"
    assert TOOL_POLICIES["nss_sent_log"].min_role == "store"
    assert TOOL_POLICIES["vip_customers"].min_role == "store"
    assert TOOL_POLICIES["get_vehicle_profile"].min_role == "store"
    assert TOOL_POLICIES["get_owner_profile"].min_role == "store"
    assert TOOL_POLICIES["list_store_mappings"].min_role == "supervisor"
    for name in EXPECTED_WRITE_TOOLS:
        assert TOOL_POLICIES[name].is_write is True
        assert TOOL_POLICIES[name].min_role == "admin"
    assert TOOL_POLICIES["report_detail"]["min_role"] == "store"
    assert TOOL_POLICIES["report_detail"].get("system") == "report"


def test_four_global_roles():
    admin = principal_for(["lanxin-admin"])
    assert admin.global_admin and admin.global_readonly_admin is False
    assert admin.global_role == "admin"
    for app in ("report", "nss", "vip", "hub", "other"):
        assert admin.can_access_app(app)
        assert admin.effective_role(app) == "admin"
        assert full_detail_for(admin, app) is True
    assert all(can_call_tool(admin, name) for name in EXPECTED_TOOLS)

    ro = principal_for(["lanxin-readonly-admin"])
    assert ro.global_readonly_admin and ro.global_admin is False
    assert ro.global_role == "readonly_admin"
    for app in ("report", "nss", "vip", "hub", "other"):
        assert ro.can_access_app(app)
        assert ro.effective_role(app) == "readonly_admin"
        assert full_detail_for(ro, app) is True
    assert all(can_call_tool(ro, name) for name in EXPECTED_READ_TOOLS)
    assert all(not can_call_tool(ro, name) for name in EXPECTED_WRITE_TOOLS)

    sup = principal_for(["lanxin-supervisor", "lanxin-app-report"])
    assert sup.global_role == "supervisor"
    assert not sup.global_admin and not sup.global_readonly_admin
    assert sup.apps == frozenset({"report"})
    assert sup.can_access_app("report") and sup.can_access_app("hub")
    assert not sup.can_access_app("nss")
    assert sup.effective_role("report") == "supervisor"
    assert sup.effective_role("nss") == "supervisor"
    assert can_call_tool(sup, "report_detail") is True
    assert can_call_tool(sup, "report_summary") is True
    assert can_call_tool(sup, "list_stores") is True
    assert can_call_tool(sup, "nss_status") is False
    assert all(not can_call_tool(sup, name) for name in EXPECTED_WRITE_TOOLS)
    assert full_detail_for(sup, "report") is True

    user = principal_for(["lanxin-app-report"])
    assert user.global_role == "user"
    assert user.apps == frozenset({"report"})
    assert user.can_access_app("report") and user.can_access_app("hub")
    assert not user.can_access_app("vip")
    assert user.effective_role("report") == "user"
    assert can_call_tool(user, "whoami") is True
    assert can_call_tool(user, "report_snapshots") is True
    assert can_call_tool(user, "report_summary") is True
    assert can_call_tool(user, "report_exemptions") is False  # user 角色严禁明细/豁免下钻
    assert can_call_tool(user, "report_detail") is False      # user 角色严禁调用
    assert can_call_tool(user, "nss_status") is False
    assert can_call_tool(user, "vip_customers") is False
    assert can_call_tool(user, "list_stores") is True
    assert all(not can_call_tool(user, name) for name in EXPECTED_WRITE_TOOLS)
    assert full_detail_for(user, "report") is False


def test_hub_and_any_system_access():
    only_hub = principal_for(["lanxin-app-hub"])
    assert only_hub.apps == frozenset({"hub"})
    assert can_call_tool(only_hub, "list_stores") is True
    assert can_call_tool(only_hub, "get_store") is True
    assert can_call_tool(only_hub, "list_supervisors") is True
    assert can_call_tool(only_hub, "report_summary") is False

    only_nss = principal_for(["lanxin-app-nss"])
    assert can_call_tool(only_nss, "list_stores") is True  # 任一业务系统权限即可
    assert can_call_tool(only_nss, "nss_status") is True
    assert can_call_tool(only_nss, "report_summary") is False
    assert only_nss.can_access_app("hub") is True

    nobody = principal_for([])
    assert nobody.global_role == "user" and nobody.apps == frozenset()
    assert can_call_tool(nobody, "whoami") is True
    assert can_call_tool(nobody, "list_stores") is False
    assert can_call_tool(nobody, "report_summary") is False
    assert can_call_tool(None, "whoami") is False
    assert full_detail_for(None, "report") is False


def test_unknown_app_suffix_does_not_grant_store_access():
    unknown = principal_for(["lanxin-app-unknown"])
    assert unknown.apps == frozenset()
    assert can_call_tool(unknown, "list_stores") is False
    assert can_call_tool(unknown, "get_store") is False
    mixed = principal_for(["lanxin-supervisor", "lanxin-app-report", "lanxin-app-unknown"])
    assert mixed.apps == frozenset({"report"})
    assert can_call_tool(mixed, "list_stores") is True
    assert can_call_tool(mixed, "report_detail") is True
    assert mixed.can_access_app("unknown") is False


def test_roles_from_dict_objects_and_missing_app_permission():
    p = principal_from_claims(base_claims(roles=[
        {"name": "lanxin-supervisor"},
        {"name": "lanxin-app-report"},
    ]))
    assert p.global_role == "supervisor"
    assert p.apps == frozenset({"report"})
    assert can_call_tool(p, "report_detail") is True

    # 有单独角色但没有 lanxin-app-* 时不能进入系统
    p2 = principal_for(["lanxin-supervisor"])
    assert p2.apps == frozenset()
    assert p2.can_access_app("report") is False
    assert can_call_tool(p2, "report_summary") is False
    assert can_call_tool(p2, "whoami") is True


def test_overrides_elevate_and_demote(settings, tmp_path):
    overrides = tmp_path / "overrides.json"

    def with_overrides(data, roles):
        overrides.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        cfg = replace(settings, role_overrides_file=str(overrides))
        return principal_for(roles, cfg=cfg)

    # 普通用户覆盖为 report 督导 -> 可调用 report_detail 并看明细
    elevated = with_overrides({"alice": {"report": "supervisor"}}, ["lanxin-app-report"])
    assert elevated.effective_role("report") == "supervisor"
    assert can_call_tool(elevated, "report_detail") is True
    assert full_detail_for(elevated, "report") is True

    # 全局督导被降级为 report 普通用户 -> 禁止 report_detail，但仍可看汇总
    demoted = with_overrides({"alice": {"report": "user"}}, ["lanxin-supervisor", "lanxin-app-report"])
    assert demoted.global_role == "supervisor"
    assert demoted.effective_role("report") == "user"
    assert can_call_tool(demoted, "report_detail") is False
    assert can_call_tool(demoted, "report_summary") is True
    assert full_detail_for(demoted, "report") is False

    # 单独角色不开通系统：nss 用户即使在 report 被设为 admin 也不能访问 report
    no_system = with_overrides({"alice": {"report": "admin"}}, ["lanxin-app-nss"])
    assert no_system.effective_role("report") == "admin"
    assert no_system.can_access_app("report") is False
    assert can_call_tool(no_system, "report_detail") is False
    assert can_call_tool(no_system, "nss_status") is True

    # 覆盖文件损坏：非 admin fail-safe 降为 user
    overrides.write_text("{broken", encoding="utf-8")
    cfg = replace(settings, role_overrides_file=str(overrides))
    broken = principal_for(["lanxin-supervisor", "lanxin-app-report"], cfg=cfg)
    assert broken.effective_role("report") == "user"
    assert can_call_tool(broken, "report_detail") is False
    broken_ro = principal_for(["lanxin-readonly-admin"], cfg=cfg)
    assert broken_ro.effective_role("report") == "user"
    assert full_detail_for(broken_ro, "report") is False
    # 超级管理员不受覆盖文件损坏影响
    broken_admin = principal_for(["lanxin-admin"], cfg=cfg)
    assert broken_admin.effective_role("report") == "admin"
    assert full_detail_for(broken_admin, "report") is True

    # 覆盖文件异常缺失 -> fail-safe 降为 user
    overrides.unlink()
    missing = principal_for(["lanxin-supervisor", "lanxin-app-report"], cfg=cfg)
    assert missing.effective_role("report") == "user"
    assert full_detail_for(missing, "report") is False


def test_override_invalid_role_and_non_dict_fail_safe(settings, tmp_path, caplog):
    overrides = tmp_path / "overrides.json"
    cfg = replace(settings, role_overrides_file=str(overrides))

    def effective_for(data, roles, name="alice"):
        overrides.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        claims = base_claims(name=name, roles=roles)
        return principal_from_claims(claims, cfg=cfg)

    with caplog.at_level(logging.WARNING, logger="lanxin_mcp.policy"):
        invalid_role = effective_for({"alice": {"report": "bogus"}}, ["lanxin-supervisor", "lanxin-app-report"])
        assert invalid_role.effective_role("report") == "user"
        assert can_call_tool(invalid_role, "report_detail") is False
        assert full_detail_for(invalid_role, "report") is False

        non_dict_entry = effective_for({"alice": "supervisor"}, ["lanxin-supervisor", "lanxin-app-report"])
        assert non_dict_entry.effective_role("report") == "user"

        bad_role_shape = effective_for({"alice": {"report": {"x": "admin"}}}, ["lanxin-supervisor", "lanxin-app-report"])
        assert bad_role_shape.effective_role("report") == "user"
    assert any("role overrides" in rec.getMessage() for rec in caplog.records)

    # 损坏条目不影响其他合法账号；损坏账号不会回退到全局 supervisor
    mixed = effective_for(
        {"alice": {"report": "bogus"}, "bob": {"report": "admin"}},
        ["lanxin-supervisor", "lanxin-app-report"],
    )
    assert mixed.effective_role("report") == "user"
    bob = principal_from_claims(
        base_claims(name="bob", roles=["lanxin-supervisor", "lanxin-app-report"]), cfg=cfg,
    )
    assert bob.effective_role("report") == "admin"


def test_shared_module_cannot_drop_corrupt_override(tmp_path, monkeypatch):
    pkg = tmp_path / "lanxin_auth"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "roles.py").write_text(
        "ROLES = ('admin', 'readonly_admin', 'supervisor', 'user')\n"
        "def effective_role(global_role, user, app_id, *, global_admin, path=None):\n"
        "    if global_admin:\n"
        "        return 'admin'\n"
        "    return 'supervisor' if app_id == 'report' else global_role\n",
        encoding="utf-8",
    )
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"alice": {"report": "bogus"}}), encoding="utf-8")
    monkeypatch.setenv("LANXIN_AUTH_LIB_PATH", str(tmp_path))
    saved = {k: sys.modules.get(k) for k in ("lanxin_auth", "lanxin_auth.roles")}
    for key in saved:
        sys.modules.pop(key, None)
    try:
        p = principal_from_claims(
            base_claims(name="alice", roles=["lanxin-supervisor", "lanxin-app-report"]),
            overrides_path=str(overrides),
        )
        assert p.effective_role("report") == "user"
        assert full_detail_for(p, "report") is False
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_reuses_lanxin_auth_roles_when_importable(tmp_path, monkeypatch):
    pkg = tmp_path / "lanxin_auth"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "roles.py").write_text(
        "ROLES = ('admin', 'readonly_admin', 'supervisor', 'user')\n"
        "def effective_role(global_role, user, app_id, *, global_admin, path=None):\n"
        "    if global_admin:\n"
        "        return 'admin'\n"
        "    return 'supervisor' if app_id == 'report' else global_role\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LANXIN_AUTH_LIB_PATH", str(tmp_path))
    saved = {k: sys.modules.get(k) for k in ("lanxin_auth", "lanxin_auth.roles")}
    for key in saved:
        sys.modules.pop(key, None)
    try:
        p = principal_from_claims(base_claims(roles=["lanxin-app-report", "lanxin-app-vip"]))
        assert p.effective_role("report") == "supervisor"
        assert p.effective_role("vip") == "user"
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_effective_role_is_cached_per_principal(settings, tmp_path):
    overrides = tmp_path / "overrides.json"
    overrides.write_text(json.dumps({"alice": {"report": "user"}}), encoding="utf-8")
    cfg = replace(settings, role_overrides_file=str(overrides))
    p = principal_for(["lanxin-supervisor", "lanxin-app-report"], cfg=cfg)
    assert p.effective_role("report") == "user"
    overrides.write_text(json.dumps({"alice": {"report": "supervisor"}}), encoding="utf-8")
    # 同一 principal 一次调用内保持同一份有效角色
    assert p.effective_role("report") == "user"
    assert full_detail_for(p, "report") is False
    p2 = principal_for(["lanxin-supervisor", "lanxin-app-report"], cfg=cfg)
    assert p2.effective_role("report") == "supervisor"


def test_principal_from_access_token_roundtrip(settings):
    claims = base_claims(roles=["lanxin-supervisor", "lanxin-app-report"])
    token = make_access_token(settings, claims)
    p = principal_from_access_token(token, cfg=settings)
    assert p is not None
    assert p.username == "alice"
    assert p.global_role == "supervisor"
    assert p.apps == frozenset({"report"})
    assert p.effective_role("report") == "supervisor"
    assert principal_from_access_token(None, cfg=settings) is None
    assert ROLES == ("admin", "readonly_admin", "supervisor", "store", "user")
    assert FULL_DETAIL_ROLES == frozenset({"admin", "readonly_admin", "supervisor"})


def test_principal_can_be_constructed_directly(settings):
    p = LanxinPrincipal(
        username="bob", display_name="Bob", global_role="user",
        global_admin=False, global_readonly_admin=False,
        apps=frozenset({"report"}),
    )
    assert p.effective_role("report") == "user"
    assert p.can_access_app("report") is True
    assert full_detail_for(p, "report") is False
