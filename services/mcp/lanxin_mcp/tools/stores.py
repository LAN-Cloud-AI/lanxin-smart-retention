"""门店/督导/身份工具（4 个；whoami 展示五级角色与读写状态，list_stores/get_store 强制门店行级隔离）。"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..datasources import stores as stores_ds
from ..masking import mask_account
from ..policy import KNOWN_APPS, TOOL_POLICIES, can_call_tool
from .common import assert_store_arg_in_scope, require_principal, row_matches_store_scope, store_scope_sets


def register(server, cfg: Settings) -> None:
    kwargs = {
        "contacts_export_path": cfg.contacts_export_path,
        "contacts_db_path": cfg.contacts_db_path,
        "groups_export_path": cfg.groups_export_path,
        "reportdb_path": cfg.reportdb_path,
        "stores_db_path": cfg.stores_db_path,
        "vip_data_dir": cfg.vip_data_dir,
        "nss_data_dir": cfg.nss_data_dir,
    }

    @server.tool(name="whoami", description="返回当前登录用户的身份、角色群体、可访问系统、数据范围、读写权限及可用工具列表（只读）。")
    def whoami() -> dict[str, Any]:
        principal = require_principal(cfg)
        apps = sorted(principal.apps)
        effective = {}
        for app in sorted(set(apps) | set(KNOWN_APPS)):
            if principal.can_access_app(app):
                effective[app] = principal.effective_role(app)
        return {
            "ok": True,
            "username": mask_account(principal.username),
            "display_name": mask_account(principal.display_name),
            "global_role": principal.global_role,
            "role_label": principal.role_label,
            "global_admin": principal.global_admin,
            "global_readonly_admin": principal.global_readonly_admin,
            "mcp_write_enabled": principal.mcp_write_enabled,
            "apps": apps,
            "regions": list(principal.regions),
            "store_codes": list(principal.store_codes),
            "store_names": list(principal.store_names),
            "effective_roles": effective,
            "allowed_tools": sorted(t for t in TOOL_POLICIES if can_call_tool(principal, t)),
        }

    @server.tool(name="list_stores", description="查询门店清单，可按区域、省份、督导、分群(segment)、关键字过滤，默认仅启用门店（门店角色仅返回已绑定门店，只读）。")
    def list_stores(
        region: str = "",
        province: str = "",
        supervisor: str = "",
        segment: str = "",
        q: str = "",
        active_only: bool = True,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = store_scope_sets(principal, "hub")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "source": "scoped",
                    "total": 0,
                    "items": [],
                    "stores": [],
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见门店。",
                }
            res = stores_ds.query_stores(
                region=region, province=province, supervisor=supervisor, segment=segment, q=q,
                active_only=active_only, **kwargs,
            )
            items = [it for it in (res.get("items") or []) if row_matches_store_scope(it, codes, names)]
            return {**res, "items": items, "stores": items, "total": len(items)}
        return stores_ds.query_stores(
            region=region, province=province, supervisor=supervisor, segment=segment, q=q,
            active_only=active_only, **kwargs,
        )

    @server.tool(name="get_store", description="按门店编码或门店名称查询单个门店详情（门店角色仅可查询已绑定门店，只读）。")
    def get_store(code_or_name: str) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = assert_store_arg_in_scope(principal, "hub", code_or_name, label="门店信息")
        store = stores_ds.get_store(code_or_name, **kwargs)
        if store is None:
            return {"ok": False, "found": False, "error": "未找到对应门店", "store": None}
        if scope is not None:
            codes, names = scope
            if not row_matches_store_scope(store, codes, names):
                raise ToolError("当前账号为门店角色，无权查询非本店门店信息")
        return {"ok": True, "found": True, "store": store}

    @server.tool(name="list_supervisors", description="按启用门店汇总督导清单及其负责门店、区域数量（只读）。")
    def list_supervisors() -> dict[str, Any]:
        require_principal(cfg)
        rows = stores_ds.list_supervisors(**kwargs)
        return {"ok": True, "items": rows, "supervisors": rows, "total": len(rows)}
