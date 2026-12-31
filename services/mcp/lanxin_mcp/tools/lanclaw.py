"""LanClaw 云爪通知中心只读工具（2 个：发送统计总览 + 通知待办日志，仅只读管理员及以上可见）。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..datasources import lanclaw as lanclaw_ds
from .common import require_principal


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="lanclaw_overview",
        description="查询 LanClaw 全系统飞书通知与待办近期发送统计及各系统启用规则数（仅只读管理员及以上可用，只读）。",
    )
    def lanclaw_overview(days: int = 7) -> dict[str, Any]:
        require_principal(cfg)
        return lanclaw_ds.get_overview(cfg.lanclaw_db_path or None, days=days)

    @server.tool(
        name="lanclaw_logs",
        description="分页查询 LanClaw 飞书通知与待办发送日志（收件人仅显示姓名零手机号，仅只读管理员及以上可用，只读）。",
    )
    def lanclaw_logs(
        system: str = "",
        channel: str = "",
        status: str = "",
        date_from: str = "",
        date_to: str = "",
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        require_principal(cfg)
        return lanclaw_ds.query_logs(
            cfg.lanclaw_db_path or None,
            system=system,
            channel=channel,
            status=status,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=limit,
            offset=offset,
        )
