"""NSS 问卷提醒工具（3 个；发送日志对门店角色严格行级锁定，普通用户不可下钻）。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..datasources import nss
from ..policy import full_detail_for
from .common import assert_store_arg_in_scope, require_principal, row_matches_store_scope


def register(server, cfg: Settings) -> None:
    @server.tool(name="nss_status", description="查询 NSS 问卷提醒同步状态、门店/督导数量、发送统计与待提醒/未匹配统计（只读）。")
    def nss_status() -> dict[str, Any]:
        return nss.get_status(data_dir=cfg.nss_data_dir or None)

    @server.tool(name="nss_sent_log", description="分页查询 NSS 问卷提醒发送日志，可按门店/VIN/日期过滤（普通用户不可调用，门店角色严格锁定本店，只读）。")
    def nss_sent_log(store: str = "", vin: str = "", date_from: str = "", date_to: str = "",
                     limit: int = 50, offset: int = 0) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = assert_store_arg_in_scope(principal, "nss", store, label="NSS 发送日志")
        full_detail = full_detail_for(principal, "nss")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "total": 0,
                    "limit": limit,
                    "offset": offset,
                    "items": [],
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见日志。",
                }
            res = nss.query_sent_log(
                store=store, vin=vin, date_from=date_from, date_to=date_to,
                limit=200, offset=0, full_detail=False,
                data_dir=cfg.nss_data_dir or None,
                groups_db_path=cfg.groups_db_path or None,
                segments_base=cfg.segments_base_url,
            )
            if not res.get("ok"):
                return res
            raw_items = res.get("items") or []
            filtered = [r for r in raw_items if isinstance(r, dict) and row_matches_store_scope(r, codes, names)]
            lim = max(1, min(int(limit or 50), 200))
            off = max(0, int(offset or 0))
            page = filtered[off : off + lim]
            return {**res, "items": page, "total": len(filtered), "limit": lim, "offset": off}

        return nss.query_sent_log(
            store=store, vin=vin, date_from=date_from, date_to=date_to,
            limit=limit, offset=offset, full_detail=full_detail,
            data_dir=cfg.nss_data_dir or None,
            groups_db_path=cfg.groups_db_path or None,
            segments_base=cfg.segments_base_url,
        )

    @server.tool(name="nss_weekly_reports", description="列出 NSS 周报目录中的 xlsx 文件（含周起始日、大小、修改时间，忽略软链接，只读）。")
    def nss_weekly_reports(limit: int = 30) -> dict[str, Any]:
        rows = nss.list_weekly_reports(limit=limit, data_dir=cfg.nss_data_dir or None)
        return {"ok": True, "items": rows, "reports": rows, "total": len(rows)}
