"""控制台黄页只读工具（3 个：可见公告列表、公告详情、权限申请记录；严格受众与本人隔离）。"""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..datasources import hub as hub_ds
from .common import require_principal


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="hub_list_announcements",
        description="查询当前用户可见的系统公告列表（严格按全体/角色/指定人员受众过滤；超级管理员可查看草稿与已撤回公告，只读）。",
    )
    def hub_list_announcements(
        only_unread: bool = False,
        status: str = "",
        limit: int = 30,
    ) -> dict[str, Any]:
        principal = require_principal(cfg)
        return hub_ds.list_announcements(
            cfg.hub_db_path or None,
            username=principal.username,
            role=principal.global_role,
            is_admin=principal.mcp_write_enabled,
            only_unread=only_unread,
            status=status,
            limit=limit,
        )

    @server.tool(
        name="hub_get_announcement",
        description="按公告编号查询公告完整正文与附件清单（严格校验受众权限，只读）。",
    )
    def hub_get_announcement(announcement_id: int) -> dict[str, Any]:
        principal = require_principal(cfg)
        res = hub_ds.get_announcement(
            cfg.hub_db_path or None,
            announcement_id,
            username=principal.username,
            role=principal.global_role,
            is_admin=principal.mcp_write_enabled,
        )
        if res.get("forbidden"):
            raise ToolError(str(res.get("error") or "无权查看该公告"))
        return res

    @server.tool(
        name="hub_list_access_requests",
        description="查询只读权限申请记录（非超级管理员仅返回本人提交记录；超级管理员可按状态查询全员申请，只读）。",
    )
    def hub_list_access_requests(status: str = "", limit: int = 50) -> dict[str, Any]:
        principal = require_principal(cfg)
        return hub_ds.list_access_requests(
            cfg.hub_db_path or None,
            username=principal.username,
            is_admin=principal.mcp_write_enabled,
            status=status,
            limit=limit,
        )
