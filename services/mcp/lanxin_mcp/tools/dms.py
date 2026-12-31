"""DMS 数据同步控制台只读工具（1 个：各业务数据集同步状态，仅只读管理员及以上可见）。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..datasources import dms as dms_ds
from .common import require_principal


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="dms_sync_status",
        description="查询 DMS 数据中台各业务数据集最新同步状态、快照日期与行数（仅只读管理员及以上可用，只读）。",
    )
    def dms_sync_status() -> dict[str, Any]:
        require_principal(cfg)
        return dms_ds.get_sync_status(cfg.dms_data_dir or None)
