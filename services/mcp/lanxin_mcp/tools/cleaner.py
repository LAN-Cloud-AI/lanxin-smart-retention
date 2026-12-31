"""企业微信管理只读工具（2 个：超时汇总 + 客户群清单；零 `room_id`/`wr...` 泄露，门店角色行级隔离）。"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..datasources import cleaner as cleaner_ds
from .common import require_principal


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="cleaner_summary",
        description="查询企业微信门店客户群覆盖与近期超时回复汇总统计（门店角色仅统计已绑定门店，只读）。",
    )
    def cleaner_summary(days: int = 7) -> dict[str, Any]:
        principal = require_principal(cfg)
        scoped_codes = principal.allowed_store_code_set() if principal.is_store_scoped("cleaner") else None
        scoped_names = set(principal.store_names) if scoped_codes is not None else None
        return cleaner_ds.get_summary(
            cfg.cleaner_db_path or None,
            days=days,
            allowed_store_codes=scoped_codes,
            allowed_store_names=scoped_names,
        )

    @server.tool(
        name="cleaner_groups",
        description="分页查询门店客户群清单与超时计数（普通用户不可调用，门店角色严格锁定本店，不暴露内部群 ID，只读）。",
    )
    def cleaner_groups(
        store: str = "",
        region: str = "",
        in_robot: bool | None = None,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        scoped_codes = principal.allowed_store_code_set() if principal.is_store_scoped("cleaner") else None
        scoped_names = set(principal.store_names) if scoped_codes is not None else None
        res = cleaner_ds.query_groups(
            cfg.cleaner_db_path or None,
            store=store,
            region=region,
            in_robot=in_robot,
            q=q,
            limit=limit,
            offset=offset,
            allowed_store_codes=scoped_codes,
            allowed_store_names=scoped_names,
        )
        if res.get("forbidden"):
            raise ToolError(str(res.get("error") or "无权查询非本店客户群"))
        return res
