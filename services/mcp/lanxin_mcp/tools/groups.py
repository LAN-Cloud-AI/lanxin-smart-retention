"""门店与用户分群（门店档案 / 车主档案 / 车辆档案 / 用户分群 / 门店关联）只读工具（5 个，严格门店行级隔离与普通用户禁下钻）。"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..datasources import groups as groups_ds
from ..policy import full_detail_for
from .common import assert_store_arg_in_scope, require_principal, row_matches_store_scope, store_scope_sets


def _vehicle_in_store_scope(res: dict[str, Any], codes: set[str], names: set[str]) -> bool:
    candidates: list[dict[str, Any]] = []
    for k in ("vehicle", "attribution", "store"):
        v = res.get(k)
        if isinstance(v, dict):
            candidates.append(v)
    if isinstance(res, dict):
        candidates.append(res)
    for obj in candidates:
        if row_matches_store_scope(obj, codes, names):
            return True
    return False


def _owner_in_store_scope(res: dict[str, Any], codes: set[str], names: set[str]) -> bool:
    owner = res.get("owner")
    if isinstance(owner, dict) and row_matches_store_scope(owner, codes, names):
        return True
    for veh in res.get("vehicles") or []:
        if isinstance(veh, dict) and row_matches_store_scope(veh, codes, names):
            return True
    return False


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="get_store_profile",
        description="按店代码(store_code)查询单家门店完整总档案（含基础信息、技术支援、汇总指标及 7 大系统单店直达链接），或按关键字分页搜索门店档案（门店角色仅可查询本店，只读）。",
    )
    def get_store_profile(
        store_code: str = "",
        q: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = assert_store_arg_in_scope(principal, "groups", store_code, label="门店总档案")
        full_detail = full_detail_for(principal, "groups")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "entity_type": "store",
                    "items": [],
                    "stores": [],
                    "total": 0,
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见档案。",
                }
            res = groups_ds.get_store_profile(
                store_code=store_code,
                q=q,
                limit=200 if not store_code else limit,
                offset=0 if not store_code else offset,
                full_detail=False,
                groups_db_path=cfg.groups_db_path or None,
                contacts_export_path=cfg.contacts_export_path or None,
                segments_base=cfg.segments_base_url,
            )
            if store_code:
                st = res.get("store")
                if isinstance(st, dict) and not row_matches_store_scope(st, codes, names):
                    raise ToolError("当前账号为门店角色，无权查询非本店总档案")
                return res
            items = [it for it in (res.get("items") or []) if isinstance(it, dict) and row_matches_store_scope(it, codes, names)]
            lim = max(1, min(int(limit or 20), 200))
            off = max(0, int(offset or 0))
            page = items[off : off + lim]
            return {**res, "items": page, "stores": page, "total": len(items), "limit": lim, "offset": off}

        return groups_ds.get_store_profile(
            store_code=store_code,
            q=q,
            limit=limit,
            offset=offset,
            full_detail=full_detail,
            groups_db_path=cfg.groups_db_path or None,
            contacts_export_path=cfg.contacts_export_path or None,
            segments_base=cfg.segments_base_url,
        )

    @server.tool(
        name="get_vehicle_profile",
        description="按车架号(VIN)查询车辆档案详情、关联车主/用车人、所属用户分群及人/车档案页面链接（普通用户不可调用，门店角色仅限本店车辆，只读）。",
    )
    def get_vehicle_profile(vin: str) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = store_scope_sets(principal, "groups")
        full_detail = full_detail_for(principal, "groups")
        if scope is not None:
            codes, names = scope
            if not codes:
                raise ToolError("当前门店账号尚未绑定归属门店，无权查看车辆档案")
        res = groups_ds.get_vehicle_profile(
            vin=vin,
            full_detail=full_detail,
            groups_db_path=cfg.groups_db_path or None,
            segments_base=cfg.segments_base_url,
        )
        if scope is not None and res.get("ok") and res.get("found", True):
            codes, names = scope
            if not _vehicle_in_store_scope(res, codes, names):
                raise ToolError("当前账号为门店角色，该车辆不属于您绑定的门店")
        return res

    @server.tool(
        name="get_owner_profile",
        description="按客户编号(owner_id)查询车主档案与名下关联车辆，或按关键字分页搜索车主档案（普通用户不可调用，门店角色仅限本店车主，只读）。",
    )
    def get_owner_profile(
        owner_id: str = "",
        q: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = store_scope_sets(principal, "groups")
        full_detail = full_detail_for(principal, "groups")
        if scope is not None:
            codes, names = scope
            if not codes:
                raise ToolError("当前门店账号尚未绑定归属门店，无权查看车主档案")
            res = groups_ds.get_owner_profile(
                owner_id=owner_id,
                q=q,
                limit=200 if not owner_id else limit,
                offset=0 if not owner_id else offset,
                full_detail=False,
                groups_db_path=cfg.groups_db_path or None,
                segments_base=cfg.segments_base_url,
            )
            if owner_id:
                if res.get("ok") and res.get("found", True) and not _owner_in_store_scope(res, codes, names):
                    raise ToolError("当前账号为门店角色，该车主不属于您绑定的门店")
                return res
            items = [it for it in (res.get("items") or []) if isinstance(it, dict) and row_matches_store_scope(it, codes, names)]
            lim = max(1, min(int(limit or 20), 200))
            off = max(0, int(offset or 0))
            page = items[off : off + lim]
            return {**res, "items": page, "owners": page, "total": len(items), "limit": lim, "offset": off}

        return groups_ds.get_owner_profile(
            owner_id=owner_id,
            q=q,
            limit=limit,
            offset=offset,
            full_detail=full_detail,
            groups_db_path=cfg.groups_db_path or None,
            segments_base=cfg.segments_base_url,
        )

    @server.tool(
        name="list_user_cohorts",
        description="列出用户分群清单（可按 entity_type=person/vehicle/store 筛选），传入 cohort_id 时同步返回分页明细（普通用户仅可看分群汇总不可下钻单客/单车明细，门店角色明细锁定本店，只读）。",
    )
    def list_user_cohorts(
        entity_type: str = "",
        cohort_id: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        eff_role = principal.effective_role("groups")
        full_detail = full_detail_for(principal, "groups")
        res = groups_ds.list_user_cohorts(
            entity_type=entity_type,
            cohort_id=cohort_id,
            limit=limit,
            offset=offset,
            full_detail=full_detail,
            groups_db_path=cfg.groups_db_path or None,
            segments_base=cfg.segments_base_url,
        )
        if not res.get("ok"):
            return res
        # 普通用户（user）禁止下钻人/车分群单客明细，仅保留分群汇总信息
        if eff_role == "user" and cohort_id:
            sel = res.get("selected_cohort") if isinstance(res.get("selected_cohort"), dict) else {}
            et = str(sel.get("entity_type") or res.get("entity_type") or (res.get("cohort") or {}).get("entity_type") or "").lower()
            if et in ("person", "vehicle"):
                return {
                    **res,
                    "records": [],
                    "records_total": 0,
                    "members": [],
                    "notice": "当前用户角色仅可查看分群汇总，无权下钻单客或单车明细。",
                }
        # 门店角色（store）传入 cohort_id 时，按绑定门店过滤明细行
        scope = store_scope_sets(principal, "groups")
        if scope is not None and cohort_id:
            codes, names = scope
            if not codes:
                return {**res, "records": [], "records_total": 0, "members": [], "member_total": 0, "notice": "当前门店账号尚未绑定归属门店"}
            raw_r = res.get("records") if isinstance(res.get("records"), list) else (res.get("members") or [])
            filtered = [m for m in raw_r if isinstance(m, dict) and row_matches_store_scope(m, codes, names)]
            out = {**res, "records": filtered, "records_total": len(filtered)}
            if "members" in res:
                out["members"] = filtered
                out["member_total"] = len(filtered)
            return out
        return res

    @server.tool(
        name="list_store_mappings",
        description="查询「门店关联」原始门店名称到标准门店的映射记录（可按 status=mapped/pending/non_store 与关键字筛选，仅督导及以上可用，只读）。",
    )
    def list_store_mappings(
        status: str = "",
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        require_principal(cfg)
        return groups_ds.list_store_mappings(
            status=status,
            q=q,
            limit=limit,
            offset=offset,
            groups_db_path=cfg.groups_db_path or None,
            groups_export_path=cfg.groups_export_path or None,
        )
