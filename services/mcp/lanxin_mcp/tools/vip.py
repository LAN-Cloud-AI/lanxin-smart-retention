"""VIP 保养提醒工具（3 个；客户明细对门店角色严格行级锁定，普通用户不可下钻）。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..datasources import groups as groups_ds
from ..datasources import vip
from ..policy import full_detail_for
from .common import require_principal, row_matches_store_scope, store_scope_sets


def register(server, cfg: Settings) -> None:
    @server.tool(name="vip_status", description="查询 VIP 保养提醒缓存、发送任务、门店目录、收件人与最近运行清单汇总（只读）。")
    def vip_status() -> dict[str, Any]:
        return vip.get_status(data_dir=cfg.vip_data_dir or None)

    @server.tool(name="vip_customers", description="分页查询 VIP 客户缓存，可按 VIP 等级/车系/客户类别/关键字过滤（普通用户不可调用，门店角色严格锁定本店客户，只读）。")
    def vip_customers(vip_level: str = "", series: str = "", customer_category: str = "",
                      q: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = store_scope_sets(principal, "vip")
        full_detail = full_detail_for(principal, "vip")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "total": 0,
                    "limit": limit,
                    "offset": offset,
                    "items": [],
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见 VIP 客户。",
                }
            res = vip.query_customers(
                vip_level=vip_level, series=series, customer_category=customer_category,
                q=q, limit=200, offset=0, full_detail=False,
                data_dir=cfg.vip_data_dir or None,
                groups_db_path=cfg.groups_db_path or None,
                segments_base=cfg.segments_base_url,
            )
            if not res.get("ok"):
                return res
            raw_items = res.get("items") or []
            filtered: list[dict[str, Any]] = []
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                if row_matches_store_scope(item, codes, names):
                    filtered.append(item)
                    continue
                # 若客户记录无直接门店列，通过 groups_db 车辆归属复核是否属于本店
                vin = str(item.get("vin") or "").strip()
                if vin and cfg.groups_db_path:
                    vp = groups_ds.get_vehicle_profile(vin=vin, full_detail=False, groups_db_path=cfg.groups_db_path)
                    veh = vp.get("vehicle") if isinstance(vp, dict) else None
                    if isinstance(veh, dict) and row_matches_store_scope(veh, codes, names):
                        filtered.append(item)
            lim = max(1, min(int(limit or 50), 200))
            off = max(0, int(offset or 0))
            page = filtered[off : off + lim]
            return {**res, "items": page, "total": len(filtered), "limit": lim, "offset": off}

        return vip.query_customers(
            vip_level=vip_level, series=series, customer_category=customer_category,
            q=q, limit=limit, offset=offset, full_detail=full_detail,
            data_dir=cfg.vip_data_dir or None,
            groups_db_path=cfg.groups_db_path or None,
            segments_base=cfg.segments_base_url,
        )

    @server.tool(name="vip_recipients", description="查询 VIP 提醒收件人列表（按区域/角色过滤），不返回 open_id 等敏感凭据（只读）。")
    def vip_recipients(region: str = "", role: str = "") -> dict[str, Any]:
        rows = vip.list_recipients(region=region, role=role, data_dir=cfg.vip_data_dir or None)
        return {"ok": True, "items": rows, "recipients": rows, "total": len(rows)}
