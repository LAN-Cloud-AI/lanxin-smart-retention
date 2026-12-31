"""五级角色、全 10 系统实时同权策略、非超管全只读与超管全写工具权限表。

五级角色（与 `lanxin_auth.roles` / `permissions-policy.json` 实时一致）：
  admin           超级管理员：全 10 系统可访问，且在 MCP 中拥有全部系统的读写权限（唯一可写角色）
  readonly_admin  只读管理员：全 10 系统只读，零写入
  supervisor      督导：按模板/自定义开放系统只读（哪怕网页端有本区写权限，在 MCP 中也严格只读！）
  store           门店：按模板/自定义开放系统只读，且所有门店/单客/单车/工单工具严格行级锁定 `store_codes`
  user            用户：按模板/自定义开放系统只读，仅看汇总与基础目录，严禁调用单客/单车/聊天明细工具
"""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib
import logging
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping

from .identity import normalize_account_key, username_from_claims
from .safe_io import read_json_path, sqlite_ro_uri

logger = logging.getLogger(__name__)

ROLES = ("admin", "readonly_admin", "supervisor", "store", "user")
ROLE_LABELS: dict[str, str] = {
    "admin": "超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}
RANK = {"user": 0, "store": 1, "supervisor": 2, "readonly_admin": 3, "admin": 4}
LEVEL_ROLE_SUFFIX = {
    "admin": "admin",
    "readonly_admin": "readonly-admin",
    "supervisor": "supervisor",
    "store": "store",
}
SUFFIX_LEVEL = {v: k for k, v in LEVEL_ROLE_SUFFIX.items()}
FULL_DETAIL_ROLES = frozenset({"admin", "readonly_admin", "supervisor"})
KNOWN_APPS = frozenset({
    "hub", "report", "nss", "accident", "vip",
    "district", "cleaner", "contacts", "groups", "lanclaw",
})
APP_LABELS: dict[str, str] = {
    "hub": "控制台黄页",
    "report": "区域报表",
    "nss": "NSS 问卷提醒",
    "accident": "事故车提醒",
    "vip": "VIP 保养提醒",
    "district": "DMS 数据同步控制台",
    "cleaner": "企业微信管理",
    "contacts": "兰芯联络人",
    "groups": "门店与用户分群",
    "lanclaw": "LanClaw 云爪通知中心",
}

_DEFAULT_ROLE_TEMPLATE_APPS: dict[str, tuple[str, ...]] = {
    "admin": ("report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "lanclaw"),
    "readonly_admin": ("report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "lanclaw"),
    "supervisor": ("report", "nss", "accident", "vip", "cleaner", "contacts", "groups"),
    "store": ("report", "nss", "accident", "vip", "cleaner", "contacts", "groups"),
    "user": ("contacts", "report", "nss", "accident", "vip", "cleaner"),
}


class OverridesUnavailable(Exception):
    """单独角色文件存在但不可读/不是合法对象。"""


class PolicyFileUnavailable(Exception):
    """权限策略文件存在但损坏/不可读/非对象（fail-closed）。"""


def _load_lanxin_module(module_name: str, auth_lib_path: str = ""):
    """按需导入 `lanxin_auth.*` 模块；不可用返回 None。"""
    if module_name in sys.modules:
        return sys.modules[module_name]
    path = (auth_lib_path or os.getenv("LANXIN_AUTH_LIB_PATH") or "").strip()
    added = False
    if path:
        path = os.path.abspath(os.path.expanduser(path))
        if path not in sys.path:
            sys.path.insert(0, path)
            added = True
    try:
        return importlib.import_module(module_name)
    except Exception:  # noqa: BLE001 - 任何导入失败都退回内建实现
        return None
    finally:
        if added:
            try:
                sys.path.remove(path)
            except ValueError:
                pass


def _load_roles_module(auth_lib_path: str = ""):
    return _load_lanxin_module("lanxin_auth.roles", auth_lib_path)


def _load_policy_module(auth_lib_path: str = ""):
    return _load_lanxin_module("lanxin_auth.policy", auth_lib_path)


def _builtin_load_overrides(path: str) -> dict[str, dict[str, str] | None]:
    """严格解析角色覆盖文件。

    返回 user_key -> {app: role}；值为 None 表示该账号条目损坏，所有系统 fail-safe 为 user。
    文件缺失/损坏/顶层非对象抛 OverridesUnavailable（由调用方 fail-safe 为 user）。
    """
    if not path:
        return {}
    data, status, detail = read_json_path(path)
    if status == "missing":
        logger.warning("lanxin_mcp role overrides file missing; failing closed to user")
        raise OverridesUnavailable("missing")
    if status is not None:
        logger.warning("lanxin_mcp role overrides file invalid (%s); failing closed to user", detail or "invalid")
        raise OverridesUnavailable(detail or "invalid")
    if not isinstance(data, dict):
        logger.warning("lanxin_mcp role overrides top-level is not an object; failing closed to user")
        raise OverridesUnavailable("not an object")
    out: dict[str, dict[str, str] | None] = {}
    for raw_user, apps in data.items():
        if not isinstance(raw_user, str) or not raw_user.strip():
            logger.warning("lanxin_mcp role overrides invalid account key; failing closed to user")
            raise OverridesUnavailable("invalid account key")
        user_key = normalize_account_key(raw_user)
        if not user_key or user_key == "*":
            logger.warning("lanxin_mcp role overrides invalid account key; failing closed to user")
            raise OverridesUnavailable("invalid account key")
        if user_key in out:
            logger.warning("lanxin_mcp role overrides duplicate account entry; failing closed to user")
            out[user_key] = None
            continue
        if not isinstance(apps, dict):
            logger.warning("lanxin_mcp role overrides non-object entry for account; failing closed to user")
            out[user_key] = None
            continue
        entry: dict[str, str] = {}
        invalid_all = False
        for raw_app, role in apps.items():
            if not isinstance(raw_app, str) or not raw_app.strip():
                logger.warning("lanxin_mcp role overrides invalid app key; failing closed to user")
                invalid_all = True
                break
            app_id = raw_app.strip()
            if isinstance(role, str) and role in ROLES:
                entry[app_id] = role
            else:
                logger.warning("lanxin_mcp role overrides invalid role; failing closed to user")
                entry[app_id] = "user"
        out[user_key] = None if invalid_all else entry
    return out


def _read_policy_doc(policy_path: str) -> dict[str, Any] | None:
    """严格读取 permissions-policy.json。

    文件不存在返回 None（向后兼容无策略文件的旧模式）；
    文件存在但为符号链接/JSON 损坏/结构非法则抛 PolicyFileUnavailable（fail-closed）。
    """
    p = str(policy_path or "").strip()
    if not p:
        return None
    data, status, detail = read_json_path(p)
    if status == "missing":
        return None
    if status is not None or not isinstance(data, dict):
        logger.warning("lanxin_mcp policy file invalid (%s); failing closed", detail or "invalid")
        raise PolicyFileUnavailable(detail or "invalid")
    return data


def _fallback_role(global_role: str, user: str, app_id: str, roles_lib_path: str = "") -> str:
    mod = _load_roles_module(roles_lib_path)
    if mod is not None and hasattr(mod, "effective_role"):
        try:
            role = mod.effective_role(global_role, user, app_id, global_admin=False, path="")
            return role if role in ROLES else "user"
        except Exception:  # noqa: BLE001 - 角色后端异常时 fail-safe
            return "user"
    return global_role if global_role in ROLES else "user"


def _effective_role(
    global_role: str,
    user: str,
    app_id: str,
    *,
    global_admin: bool,
    overrides_path: str = "",
    roles_lib_path: str = "",
    readonly_apps: frozenset[str] = frozenset(),
) -> str:
    if global_admin:
        return "admin"
    role = ""
    if overrides_path:
        try:
            data = _builtin_load_overrides(overrides_path)
        except OverridesUnavailable as exc:
            logger.warning("lanxin_mcp role overrides unavailable (%s); failing closed to user", type(exc).__name__)
            return "user"
        key = normalize_account_key(user)
        if key in data:
            entry = data[key]
            if entry is None:
                return "user"
            if app_id in entry:
                cand = entry[app_id]
                role = cand if cand in ROLES else "user"
    if not role:
        role = _fallback_role(global_role, user, app_id, roles_lib_path)
    if app_id in readonly_apps:
        if role in ("admin", "supervisor"):
            role = "readonly_admin"
        elif role == "user" and app_id == "district":
            role = "readonly_admin"
    return role if role in ROLES else "user"


def role_names_from_claims(claims: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    raw = claims.get("roles") or []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if isinstance(raw, (list, tuple, set)):
        for role in raw:
            if isinstance(role, dict):
                name = role.get("name") or role.get("role") or role.get("id")
            else:
                name = role
            if name is not None:
                text = str(name).strip()
                if text:
                    names.append(text)
    return names


@dataclass(frozen=True)
class LanxinPrincipal:
    username: str
    display_name: str
    global_role: str
    global_admin: bool
    global_readonly_admin: bool
    apps: frozenset[str]
    regions: tuple[str, ...] = ()
    store_codes: tuple[str, ...] = ()
    store_names: tuple[str, ...] = ()
    readonly_apps: frozenset[str] = frozenset()
    overrides_path: str = field(default="", repr=False, compare=False)
    roles_lib_path: str = field(default="", repr=False, compare=False)
    _role_cache: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.global_role, self.global_role)

    @property
    def mcp_write_enabled(self) -> bool:
        return bool(self.global_admin and self.global_role == "admin")

    def effective_role(self, app_id: str) -> str:
        if self.global_admin:
            return "admin"
        cached = self._role_cache.get(app_id)
        if cached is not None:
            return cached
        role = _effective_role(
            self.global_role,
            self.username,
            app_id,
            global_admin=self.global_admin,
            overrides_path=self.overrides_path,
            roles_lib_path=self.roles_lib_path,
            readonly_apps=self.readonly_apps,
        )
        if role not in ROLES:
            role = "user"
        self._role_cache[app_id] = role
        return role

    def is_store_scoped(self, app_id: str = "") -> bool:
        """当前用户在指定系统（或全局）是否受门店行级隔离约束。"""
        if self.global_admin:
            return False
        role = self.effective_role(app_id) if app_id else self.global_role
        return role == "store"

    def allowed_store_code_set(self) -> set[str]:
        return {str(c).strip().upper() for c in self.store_codes if str(c).strip()}

    def has_any_access(self) -> bool:
        """是否拥有 hub 或任一业务系统权限（全局管理员天然拥有）。"""
        return bool(self.global_admin or self.global_readonly_admin or self.apps)

    def can_access_app(self, app_id: str) -> bool:
        if self.global_admin or self.global_readonly_admin:
            return True
        if app_id == "hub":
            return bool(self.apps)
        return app_id in self.apps


def _resolve_opts(
    cfg: Any = None,
    role_prefix: str | None = None,
    overrides_path: str | None = None,
    auth_lib_path: str | None = None,
    policy_file: str | None = None,
) -> tuple[str, str, str, str]:
    prefix = role_prefix
    overrides = overrides_path
    lib = auth_lib_path
    pol = policy_file
    if cfg is not None:
        if prefix is None:
            prefix = getattr(cfg, "role_prefix", None)
        if overrides is None:
            overrides = getattr(cfg, "role_overrides_file", None)
        if lib is None:
            lib = getattr(cfg, "auth_lib_path", None)
        if pol is None:
            pol = getattr(cfg, "effective_policy_file", None) or getattr(cfg, "policy_file", None)
    if prefix is None:
        prefix = (os.getenv("LANXIN_MCP_ROLE_PREFIX") or "lanxin-").strip() or "lanxin-"
    if overrides is None:
        overrides = (os.getenv("LANXIN_AUTH_ROLE_OVERRIDES_FILE") or "").strip()
    if lib is None:
        lib = (os.getenv("LANXIN_AUTH_LIB_PATH") or "").strip()
    if pol is None:
        pol = (os.getenv("LANXIN_AUTH_POLICY_FILE") or "").strip()
    return prefix, overrides, lib, pol


def _resolve_store_names(store_codes: tuple[str, ...], lib_path: str = "", cfg: Any = None) -> tuple[str, ...]:
    if not store_codes:
        return ()
    mod = _load_policy_module(lib_path)
    if mod is not None and hasattr(mod, "resolve_store_names"):
        try:
            names = mod.resolve_store_names(store_codes)
            if names:
                return tuple(str(x) for x in names)
        except Exception:  # noqa: BLE001
            pass
    # 尝试从配置的 groups_export_path / contacts_export_path 解析门店名称
    code_to_name: dict[str, str] = {}
    for attr in ("groups_export_path", "contacts_export_path"):
        p = str(getattr(cfg, attr, "") or "").strip() if cfg is not None else ""
        if not p:
            continue
        data, st, _ = read_json_path(p)
        if st is None and isinstance(data, dict):
            for s in data.get("stores") or []:
                if isinstance(s, dict):
                    c = str(s.get("code") or s.get("store_code") or "").strip().upper()
                    n = str(s.get("name") or s.get("store_name") or "").strip()
                    if c and n and c not in code_to_name:
                        code_to_name[c] = n
    # 进一步回退到只读 SQLite（groups_db / contacts_db / stores_db / reportdb）的 stores 表解析名称
    missing = [c for c in store_codes if c not in code_to_name]
    if missing and cfg is not None:
        placeholders = ",".join("?" for _ in missing)
        for attr in ("groups_db_path", "contacts_db_path", "stores_db_path", "reportdb_path"):
            if not missing:
                break
            raw_p = str(getattr(cfg, attr, "") or "").strip()
            if not raw_p:
                continue
            p = Path(raw_p).expanduser()
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                conn = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=1.0)
                try:
                    rows = conn.execute(
                        f"SELECT code, name FROM stores WHERE UPPER(code) IN ({placeholders})",
                        tuple(missing),
                    ).fetchall()
                    for row in rows:
                        c = str(row[0] or "").strip().upper()
                        n = str(row[1] or "").strip()
                        if c and n and c not in code_to_name:
                            code_to_name[c] = n
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                continue
            missing = [c for c in store_codes if c not in code_to_name]
    return tuple(code_to_name.get(c, c) for c in store_codes)


def principal_from_claims(
    claims: Mapping[str, Any] | None,
    *,
    cfg: Any = None,
    role_prefix: str | None = None,
    overrides_path: str | None = None,
    auth_lib_path: str | None = None,
    policy_file: str | None = None,
) -> LanxinPrincipal | None:
    if claims is None:
        return None
    prefix, overrides, lib, pol_path = _resolve_opts(
        cfg, role_prefix, overrides_path, auth_lib_path, policy_file
    )
    names = role_names_from_claims(claims)

    admin_role = prefix + "admin"
    readonly_role = prefix + "readonly-admin"
    global_admin = admin_role in names
    global_readonly_admin = readonly_role in names

    best_rank = -1
    for name in names:
        for suffix, level in SUFFIX_LEVEL.items():
            if name == prefix + suffix:
                best_rank = max(best_rank, RANK[level])
    if global_admin:
        global_role = "admin"
    elif global_readonly_admin and best_rank < RANK["readonly_admin"]:
        global_role = "readonly_admin"
    else:
        global_role = next((level for level, rank in RANK.items() if rank == best_rank), "user")

    # 兼容新签 MCP OAuth Token 直接携带 `role` / `ga` / `gr` / `ap` 声明
    if not names and isinstance(claims.get("role"), str) and claims["role"] in ROLES:
        global_role = str(claims["role"])
        global_admin = bool(claims.get("ga")) or global_role == "admin"
        global_readonly_admin = bool(claims.get("gr")) or global_role == "readonly_admin"

    app_prefix = prefix + "app-"
    apps_set: set[str] = {
        suffix
        for n in names
        if n.startswith(app_prefix) and (suffix := n[len(app_prefix):]) in KNOWN_APPS
    }
    raw_ap = claims.get("ap")
    if isinstance(raw_ap, (list, tuple, set)):
        for a in raw_ap:
            if isinstance(a, str) and a in KNOWN_APPS:
                apps_set.add(a)

    username = username_from_claims(claims)
    display_name = str(claims.get("displayName") or claims.get("name") or username).strip()
    regions: tuple[str, ...] = ()
    store_codes: tuple[str, ...] = ()
    store_names: tuple[str, ...] = ()
    readonly_apps: frozenset[str] = frozenset()

    # 若存在 permissions-policy.json，则实时以之刷新角色、开放系统与数据范围（文件损坏 fail-closed）
    if pol_path:
        try:
            doc = _read_policy_doc(pol_path)
        except PolicyFileUnavailable:
            return LanxinPrincipal(
                username=username,
                display_name=display_name,
                global_role="user",
                global_admin=False,
                global_readonly_admin=False,
                apps=frozenset(),
                overrides_path=overrides,
                roles_lib_path=lib,
            )
        if doc is not None:
            accts = doc.get("accounts") if isinstance(doc.get("accounts"), dict) else {}
            ukey = normalize_account_key(username)
            binding = accts.get(ukey) or accts.get(username) or {}
            if not isinstance(binding, dict):
                binding = {}
            pol_role = str(binding.get("global_role") or "").strip()
            if pol_role in ROLES:
                global_role = pol_role
                global_admin = (global_role == "admin")
                global_readonly_admin = (global_role == "readonly_admin")

            ro_raw = binding.get("readonly_apps") if isinstance(binding.get("readonly_apps"), list) else []
            readonly_apps = frozenset(str(a).strip() for a in ro_raw if str(a).strip() in KNOWN_APPS)

            if global_admin:
                apps_set = set(KNOWN_APPS)
            else:
                use_tpl = bool(binding.get("use_template_apps", True))
                if use_tpl:
                    tpls = doc.get("role_templates") if isinstance(doc.get("role_templates"), dict) else {}
                    tpl_entry = tpls.get(global_role)
                    if isinstance(tpl_entry, dict) and isinstance(tpl_entry.get("apps"), list):
                        base_apps = [str(a).strip() for a in tpl_entry["apps"] if str(a).strip() in KNOWN_APPS]
                    else:
                        base_apps = list(_DEFAULT_ROLE_TEMPLATE_APPS.get(global_role, ()))
                else:
                    raw_custom = binding.get("custom_apps") if isinstance(binding.get("custom_apps"), list) else []
                    base_apps = [str(a).strip() for a in raw_custom if str(a).strip() in KNOWN_APPS]
                apps_set = set(base_apps) | set(readonly_apps) | {"hub"}

            if global_role == "supervisor":
                raw_regs = binding.get("regions") if isinstance(binding.get("regions"), list) else []
                clean_regs = tuple(dict.fromkeys(str(r).strip() for r in raw_regs if str(r).strip()))
                if not clean_regs:
                    mod = _load_policy_module(lib)
                    if mod is not None and hasattr(mod, "lookup_contacts_supervisor_regions"):
                        try:
                            clean_regs = tuple(mod.lookup_contacts_supervisor_regions(username, display_name) or ())
                        except Exception:  # noqa: BLE001
                            clean_regs = ()
                regions = clean_regs
            elif global_role == "store":
                raw_codes = binding.get("store_codes") if isinstance(binding.get("store_codes"), list) else []
                store_codes = tuple(dict.fromkeys(str(c).strip().upper() for c in raw_codes if str(c).strip()))
                store_names = _resolve_store_names(store_codes, lib, cfg)

    return LanxinPrincipal(
        username=username,
        display_name=display_name,
        global_role=global_role,
        global_admin=global_admin,
        global_readonly_admin=global_readonly_admin,
        apps=frozenset(apps_set),
        regions=regions,
        store_codes=store_codes,
        store_names=store_names,
        readonly_apps=readonly_apps,
        overrides_path=overrides,
        roles_lib_path=lib,
    )


def principal_from_access_token(
    token: Any,
    *,
    cfg: Any = None,
    role_prefix: str | None = None,
    overrides_path: str | None = None,
    auth_lib_path: str | None = None,
    policy_file: str | None = None,
) -> LanxinPrincipal | None:
    if token is None:
        return None
    claims = getattr(token, "claims", None)
    if not isinstance(claims, Mapping):
        claims = {}
    if not claims:
        subject = str(getattr(token, "subject", "") or getattr(token, "client_id", "") or "")
        if not subject:
            return None
        claims = {"name": subject, "displayName": subject}
    return principal_from_claims(
        claims,
        cfg=cfg,
        role_prefix=role_prefix,
        overrides_path=overrides_path,
        auth_lib_path=auth_lib_path,
        policy_file=policy_file,
    )


@dataclass(frozen=True)
class ToolPolicy:
    system: str | None
    min_role: str
    is_write: bool = False

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


TOOL_POLICIES: dict[str, ToolPolicy] = {
    # 基础与门户（只读）
    "whoami": ToolPolicy(None, "user"),
    "list_stores": ToolPolicy("any", "user"),
    "get_store": ToolPolicy("any", "user"),
    "list_supervisors": ToolPolicy("any", "user"),
    "hub_list_announcements": ToolPolicy(None, "user"),
    "hub_get_announcement": ToolPolicy(None, "user"),
    "hub_list_access_requests": ToolPolicy(None, "user"),
    # 区域报表（只读；单车/单客明细与豁免至少 store，store 锁定本店）
    "report_snapshots": ToolPolicy("report", "user"),
    "report_summary": ToolPolicy("report", "user"),
    "report_exemptions": ToolPolicy("report", "store"),
    "report_detail": ToolPolicy("report", "store"),
    # NSS 问卷提醒（只读）
    "nss_status": ToolPolicy("nss", "user"),
    "nss_sent_log": ToolPolicy("nss", "store"),
    "nss_weekly_reports": ToolPolicy("nss", "user"),
    # VIP 保养提醒（只读）
    "vip_customers": ToolPolicy("vip", "store"),
    "vip_status": ToolPolicy("vip", "user"),
    "vip_recipients": ToolPolicy("vip", "user"),
    # 门店与用户分群（只读）
    "get_store_profile": ToolPolicy("groups", "user"),
    "get_vehicle_profile": ToolPolicy("groups", "store"),
    "get_owner_profile": ToolPolicy("groups", "store"),
    "list_user_cohorts": ToolPolicy("groups", "user"),
    "list_store_mappings": ToolPolicy("groups", "supervisor"),
    # 事故车提醒（只读）
    "accident_summary": ToolPolicy("accident", "user"),
    "accident_orders": ToolPolicy("accident", "store"),
    # 企业微信管理（只读）
    "cleaner_summary": ToolPolicy("cleaner", "user"),
    "cleaner_groups": ToolPolicy("cleaner", "store"),
    # LanClaw 云爪通知中心（只读，仅只读管理员及以上）
    "lanclaw_overview": ToolPolicy("lanclaw", "readonly_admin"),
    "lanclaw_logs": ToolPolicy("lanclaw", "readonly_admin"),
    # DMS 数据同步控制台（只读，仅只读管理员及以上）
    "dms_sync_status": ToolPolicy("district", "readonly_admin"),
    # 超级管理员全系统写工具（严格仅限 global admin，其余 4 类角色均不可见且拒绝调用）
    "admin_publish_announcement": ToolPolicy("hub", "admin", True),
    "admin_recall_announcement": ToolPolicy("hub", "admin", True),
    "admin_review_access_request": ToolPolicy("hub", "admin", True),
    "admin_update_account_permissions": ToolPolicy("hub", "admin", True),
    "admin_review_report_exemption": ToolPolicy("report", "admin", True),
    "admin_update_store_contact": ToolPolicy("contacts", "admin", True),
    "admin_set_store_mapping": ToolPolicy("groups", "admin", True),
    "admin_create_cohort": ToolPolicy("groups", "admin", True),
    "admin_assign_wecom_group": ToolPolicy("cleaner", "admin", True),
    "admin_send_lanclaw_message": ToolPolicy("lanclaw", "admin", True),
}


def can_call_tool(principal: LanxinPrincipal | None, tool_name: str) -> bool:
    if principal is None:
        return False
    policy = TOOL_POLICIES.get(tool_name)
    if policy is None:
        return False
    # 写工具铁律：MCP 中唯独超级管理员（global admin）可写，其余角色（含督导/只读管理员/门店/用户）100% 只读
    if policy.is_write:
        return bool(principal.global_admin and principal.global_role == "admin")
    need_rank = RANK.get(policy.min_role, 0)
    if policy.system is None:
        return RANK.get(principal.global_role, -1) >= need_rank
    if policy.system == "any":
        if not principal.has_any_access():
            return False
        if need_rank <= 0:
            return True
        roles = [principal.global_role, principal.effective_role("hub")]
        roles.extend(principal.effective_role(app) for app in principal.apps)
        return max((RANK.get(r, -1) for r in roles), default=-1) >= need_rank
    if not principal.can_access_app(policy.system):
        return False
    role = principal.effective_role(policy.system)
    return RANK.get(role, -1) >= need_rank


def full_detail_for(principal: LanxinPrincipal | None, app_id: str) -> bool:
    if principal is None:
        return False
    return principal.effective_role(app_id) in FULL_DETAIL_ROLES
