"""reportdb 报表工具（4 个；明细与豁免对门店角色严格行级隔离，普通用户不可下钻明细）。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..datasources import reportdb
from ..policy import full_detail_for
from .common import assert_store_arg_in_scope, require_principal, row_matches_store_scope


def register(server, cfg: Settings) -> None:
    @server.tool(name="report_snapshots", description="列出 reportdb 最新数据快照（按快照日期倒序，只读）。")
    def report_snapshots(limit: int = 30) -> dict[str, Any]:
        rows = reportdb.list_snapshots(limit=limit, path=cfg.reportdb_path)
        return {"ok": True, "items": rows, "snapshots": rows, "total": len(rows)}

    @server.tool(name="report_summary", description="查询 reportdb 汇总报表（summary/region-ranking/direct-ranking/direct-stores/spare-parts，只读）。")
    def report_summary(table_key: str = "summary", date: str | None = None,
                       region_mode: str = "store") -> dict[str, Any]:
        return reportdb.get_report_summary(
            table_key=table_key, date=date, region_mode=region_mode, path=cfg.reportdb_path,
        )

    @server.tool(name="report_detail", description="查询 reportdb 客户明细（首保/二保/新保/续保/招揽/库存），普通用户不可调用，门店角色仅可查询本店数据（只读）。")
    def report_detail(dataset: str, date: str | None = None, region: str = "",
                      store: str = "", q: str = "", limit: int = 50,
                      offset: int = 0) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = assert_store_arg_in_scope(principal, "report", store, label="报表客户明细")
        full_detail = full_detail_for(principal, "report")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "dataset": dataset,
                    "total": 0,
                    "limit": limit,
                    "offset": offset,
                    "items": [],
                    "rows": [],
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见明细。",
                }
            # 门店角色：按首绑店或全量拉取后严格按 store_codes 行级过滤，绝不越权
            query_store = store if store else (next(iter(codes)) if len(codes) == 1 else "")
            res = reportdb.query_detail(
                dataset=dataset, date=date, region="", store=query_store, q=q,
                limit=200, offset=0, full_detail=False, path=cfg.reportdb_path,
            )
            if not res.get("ok"):
                return res
            raw_items = res.get("items") or res.get("rows") or []
            filtered = [r for r in raw_items if isinstance(r, dict) and row_matches_store_scope(r, codes, names)]
            lim = max(1, min(int(limit or 50), 200))
            off = max(0, int(offset or 0))
            page = filtered[off : off + lim]
            return {**res, "items": page, "rows": page, "total": len(filtered), "limit": lim, "offset": off}

        return reportdb.query_detail(
            dataset=dataset, date=date, region=region, store=store, q=q,
            limit=limit, offset=offset, full_detail=full_detail, path=cfg.reportdb_path,
        )

    @server.tool(name="report_exemptions", description="查询 reportdb 豁免/修正申请记录（普通用户不可调用，门店角色仅可查询本店记录，只读）。")
    def report_exemptions(status: str = "", store: str = "", region: str = "",
                          indicator: str = "", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        principal = require_principal(cfg)
        scope = assert_store_arg_in_scope(principal, "report", store, label="豁免申请记录")
        full_detail = full_detail_for(principal, "report")
        if scope is not None:
            codes, names = scope
            if not codes:
                return {
                    "ok": True,
                    "total": 0,
                    "limit": limit,
                    "offset": offset,
                    "items": [],
                    "notice": "当前门店账号尚未绑定归属门店，暂无可见记录。",
                }
            res = reportdb.list_exemptions(
                status=status, store=store, region="", indicator=indicator,
                limit=200, offset=0, full_detail=False, path=cfg.reportdb_path,
            )
            if not res.get("ok"):
                return res
            raw_items = res.get("items") or []
            filtered = [r for r in raw_items if isinstance(r, dict) and row_matches_store_scope(r, codes, names)]
            lim = max(1, min(int(limit or 50), 200))
            off = max(0, int(offset or 0))
            page = filtered[off : off + lim]
            return {**res, "items": page, "total": len(filtered), "limit": lim, "offset": off}

        if full_detail:
            return reportdb.list_exemptions(
                status=status, store=store, region=region, indicator=indicator,
                limit=limit, offset=offset, full_detail=True, path=cfg.reportdb_path,
            )
        return reportdb.list_exemptions(
            status=status, store=store, region=region, indicator=indicator,
            limit=limit, offset=offset, full_detail=False, path=cfg.reportdb_path,
            requested_by=principal.username, redact_for_user=True,
        )
