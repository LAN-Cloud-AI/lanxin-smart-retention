"""注册全部 39 个 MCP 工具（29 个全系统只读工具 + 10 个超级管理员专属写工具）。"""
from __future__ import annotations

from ..config import Settings


def register_all_tools(server, cfg: Settings) -> None:
    from . import (
        accident,
        admin_write,
        cleaner,
        dms,
        groups,
        lanclaw,
        hub,
        nss,
        report,
        stores,
        vip,
    )

    stores.register(server, cfg)
    report.register(server, cfg)
    nss.register(server, cfg)
    vip.register(server, cfg)
    groups.register(server, cfg)
    accident.register(server, cfg)
    cleaner.register(server, cfg)
    lanclaw.register(server, cfg)
    dms.register(server, cfg)
    hub.register(server, cfg)
    admin_write.register(server, cfg)


__all__ = ["register_all_tools"]
