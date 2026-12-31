"""工具公共辅助：从当前请求的 AccessToken 解析 LanxinPrincipal，并提供门店行级隔离校验辅助。

server 在一次工具调用期间通过 contextvar 绑定同一个 principal 实例，
确保授权检查与后续脱敏/门店作用域过滤使用同一份有效角色快照。
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Iterable

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..policy import LanxinPrincipal, principal_from_access_token

_current_principal: ContextVar[LanxinPrincipal | None] = ContextVar("lanxin_current_principal", default=None)


def bind_principal(principal: LanxinPrincipal | None) -> Token:
    return _current_principal.set(principal)


def reset_principal(token: Token) -> None:
    _current_principal.reset(token)


def current_principal(cfg: Settings) -> LanxinPrincipal | None:
    bound = _current_principal.get()
    if bound is not None:
        return bound
    return principal_from_access_token(get_access_token(), cfg=cfg)


def require_principal(cfg: Settings) -> LanxinPrincipal:
    principal = current_principal(cfg)
    if principal is None:
        raise ToolError("未认证或登录状态无效")
    return principal


def store_scope_sets(principal: LanxinPrincipal, app_id: str) -> tuple[set[str], set[str]] | None:
    """若当前用户在 app_id 下为 `store` 角色，返回 `(allowed_codes_upper, allowed_names_casefold)`；否则返回 None。"""
    if not principal.is_store_scoped(app_id):
        return None
    codes = {str(c).strip().upper() for c in principal.store_codes if str(c).strip()}
    names = {str(n).strip().casefold() for n in principal.store_names if str(n).strip()}
    return codes, names


def store_value_in_scope(value: Any, allowed_codes: set[str], allowed_names: set[str]) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return False
    if raw.upper() in allowed_codes:
        return True
    cf = raw.casefold()
    for nm in allowed_names:
        if nm and (cf == nm or nm in cf or cf in nm):
            return True
    return False


def assert_store_arg_in_scope(
    principal: LanxinPrincipal,
    app_id: str,
    store_arg: str,
    *,
    label: str = "门店数据",
) -> tuple[set[str], set[str]] | None:
    """对 `store` 角色校验用户显式传入的 store 筛选参数是否在已绑定门店范围内，越权抛 ToolError。"""
    scope = store_scope_sets(principal, app_id)
    if scope is None:
        return None
    codes, names = scope
    val = str(store_arg or "").strip()
    if val:
        if not codes:
            raise ToolError(f"当前门店账号尚未绑定归属门店，无权查询{label}")
        if not store_value_in_scope(val, codes, names):
            raise ToolError(f"当前账号为门店角色，无权查询非本店{label}")
    return codes, names


def row_matches_store_scope(
    row: dict[str, Any],
    allowed_codes: set[str],
    allowed_names: set[str],
    *,
    code_keys: Iterable[str] = ("store_code", "code", "delivery_store_code", "service_store_code", "attributed_store_code", "actual_store_code"),
    name_keys: Iterable[str] = ("store_name", "store", "name", "delivery_store", "dealer", "attributed_store_name"),
) -> bool:
    if not allowed_codes and not allowed_names:
        return False
    for k in code_keys:
        v = str(row.get(k) or "").strip().upper()
        if v and v in allowed_codes:
            return True
    for k in name_keys:
        if store_value_in_scope(row.get(k), allowed_codes, allowed_names):
            return True
    return False
