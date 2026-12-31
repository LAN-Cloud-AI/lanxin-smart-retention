"""事故车提醒只读工具（2 个：汇总 + 在修工单明细，门店角色严格行级锁定）。"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..datasources import accident as accident_ds
from .common import require_principal


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="accident_summary",
        description="查询事故车在修与超期汇总统计（按区域与门店聚合；门店角色仅统计已绑定门店，只读）。",
    )
    def accident_summary(overdue_days: int = 7) -> dict[str, Any]:
        principal = require_principal(cfg)
        scoped_codes = principal.allowed_store_code_set() if principal.is_store_scoped("accident") else None
        scoped_names = set(principal.store_names) if scoped_codes is not None else None
        return accident_ds.get_summary(
            cfg.accident_data_dir or None,
            overdue_days=overdue_days,
            allowed_store_codes=scoped_codes,
            allowed_store_names=scoped_names,
        )

    @server.tool(
        name="accident_orders",
        description="分页查询事故车在修/超期工单明细（可按门店、区域、是否超期与关键字筛选；普通用户不可调用，门店角色严格锁定本店，只读）。",
    )
    def accident_orders(
        store: str = "",
        region: str = "",
        overdue_only: bool = False,
        overdue_days: int = 7,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        scoped_codes = principal.allowed_store_code_set() if principal.is_store_scoped("accident") else None
        scoped_names = set(principal.store_names) if scoped_codes is not None else None
        res = accident_ds.query_orders(
            cfg.accident_data_dir or None,
            store=store,
            region=region,
            overdue_only=overdue_only,
            overdue_days=overdue_days,
            q=q,
            limit=limit,
            offset=offset,
            allowed_store_codes=scoped_codes,
            allowed_store_names=scoped_names,
        )
        if res.get("forbidden"):
            raise ToolError(str(res.get("error") or "无权查询非本店数据"))
        return res
