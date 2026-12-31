"""门店与用户分群（lanxin-groups）Flask Web 控制台与 REST API。

权限策略（lanxin_auth）：
- 所有已登录角色（user / readonly_admin / supervisor / admin）可只读浏览全部页面与 API。
- 督导（supervisor）与超级管理员（admin）可维护门店映射、人工指派客户群、维护自定义门店与用户分群、触发同步或导入档案数据。
- 只读管理员（readonly_admin）与普通用户（user）禁止一切写操作（返回 403）。
"""

from __future__ import annotations

import argparse
import gzip
import hmac
import importlib.util
import json
import os
import re
import secrets
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
)

from . import cohorts, config, db, engine, export, ops, watcher

load_dotenv(config.PROJECT_ROOT / ".env")

EDIT_ROLES = frozenset({"admin", "supervisor"})

ROLE_LABEL = {
    "admin": "超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}

_ADMIN_PATHS = [
    "/notifications",
    "/notifications/*",
    "/api/notifications/*",
    "/sync",
    "/api/v1/sync",
    "/owners/sync-dms",
    "/owners/upload",
    "/api/v1/owners/sync-from-dms",
    "/api/v1/groups/import-order-links",
    "/cohorts/migrate-nss",
    "/api/v1/user-cohorts/migrate-nss",
]

_GLOBAL_ADMIN_WRITE_PATHS = frozenset({
    "/sync",
    "/api/v1/sync",
    "/owners/sync-dms",
    "/owners/upload",
    "/api/v1/owners/sync-from-dms",
    "/api/v1/groups/import-order-links",
    "/cohorts/migrate-nss",
    "/api/v1/user-cohorts/migrate-nss",
})

OWNER_TYPE_LABEL = {
    "personal": "个人单车",
    "multi_car": "复购多车(2-4台)",
    "fleet": "集团大客户(≥5台)",
    "test_drive": "试驾车账号",
    "unlinked": "待交车",
}

ACTION_LABEL = {
    "sync_all": "数据同步",
    "sync_owners_dms": "同步车主档案",
    "set_store_mapping": "更新门店关联",
    "assign_group": "指派客户群",
    "batch_assign_groups": "批量指派客户群",
    "create_segment": "新建门店分群",
    "update_segment": "更新门店分群",
    "delete_segment": "删除门店分群",
    "upload_owner_csv": "导入车主数据",
    "import_order_group_links": "导入订单群关联",
    "create_user_cohort": "新建用户分群",
    "import_user_cohort": "导入用户分群",
    "update_user_cohort": "更新用户分群",
    "delete_user_cohort": "删除用户分群",
    "migrate_nss_cohorts": "导入历史分群",
}


_AUDIT_TARGET_MAP = {
    "full_sync": "全量数据",
    "owners_dms": "车主档案",
    "order_group_links": "订单群关联",
    "all-active": "全部在网售后门店",
    "direct-stores": "直营门店",
    "base-person-owners": "车主档案",
    "base-vehicle-files": "车辆档案",
    "default-delivery": "已交付车辆明细（默认）",
    **{slug: f"{reg}门店" for reg, slug in config.REGION_SLUGS.items()},
}


def _audit_target_label(raw: Any) -> str:
    s = str(raw or "").strip()
    if s in _AUDIT_TARGET_MAP:
        return _AUDIT_TARGET_MAP[s]
    if s.startswith("batch:"):
        cnt = s.split(":", 1)[1].strip()
        return f"批量 {cnt} 个客户群" if cnt.isdigit() else "批量客户群"
    if s.startswith("seg-"):
        return "门店分群"
    if s.startswith(("cohort-", "ds-", "builtin-")):
        return "用户分群"
    if s.startswith("wr"):
        return "客户群"
    return s

ACTION_TONE = {
    "sync_all": "processing",
    "sync_owners_dms": "processing",
    "set_store_mapping": "success",
    "assign_group": "success",
    "batch_assign_groups": "success",
    "create_segment": "success",
    "update_segment": "processing",
    "delete_segment": "error",
    "upload_owner_csv": "processing",
    "import_order_group_links": "processing",
    "create_user_cohort": "success",
    "import_user_cohort": "processing",
    "update_user_cohort": "processing",
    "delete_user_cohort": "error",
    "migrate_nss_cohorts": "processing",
}

SEGMENT_COLORS = (
    ("blue", "海蓝"),
    ("purple", "星紫"),
    ("green", "森绿"),
    ("orange", "琥珀"),
    ("red", "赤红"),
    ("geekblue", "深蓝"),
)


def _load_linebreak_filter():
    path = config.DS_DIR / "linebreak.py"
    if not path.exists():
        return lambda value: value
    spec = importlib.util.spec_from_file_location("lanxin_groups_ds_linebreak", path)
    if spec is None or spec.loader is None:
        return lambda value: value
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.nobreak_tail


_nobreak_tail = _load_linebreak_filter()


def _normalize_region(raw: Any) -> str:
    try:
        from lanxin_auth.policy import normalize_region as _auth_norm_region

        return str(_auth_norm_region(raw) or "")
    except Exception:  # noqa: BLE001
        txt = str(raw or "").strip()
        if not txt:
            return ""
        if txt in ("华北", "华东", "华中", "华南", "西南", "西北", "东北"):
            return txt + "区"
        return txt


@dataclass(frozen=True)
class _AuthScope:
    actor: str
    display: str
    role: str
    via: str = "auth-off"
    regions: tuple[str, ...] = ()
    store_codes: tuple[str, ...] = ()
    store_names: tuple[str, ...] = ()
    session: Any = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_readonly_admin(self) -> bool:
        return self.role == "readonly_admin"

    @property
    def is_supervisor(self) -> bool:
        return self.role == "supervisor"

    @property
    def is_store(self) -> bool:
        return self.role == "store"

    @property
    def is_user(self) -> bool:
        return self.role == "user"

    @property
    def can_write(self) -> bool:
        return self.role in EDIT_ROLES

    @property
    def can_write_global(self) -> bool:
        return self.role == "admin"

    @property
    def can_view_config(self) -> bool:
        return self.role in ("admin", "readonly_admin")

    @property
    def can_view_details(self) -> bool:
        return self.role in ("admin", "readonly_admin", "supervisor", "store")

    @property
    def allowed_store_codes(self) -> set[str] | None:
        if self.role == "store":
            return {c.strip().upper() for c in self.store_codes if c.strip()}
        return None

    @property
    def editable_regions_set(self) -> set[str] | None:
        if self.role == "admin":
            return None
        if self.role == "supervisor":
            return {_normalize_region(r) for r in self.regions if _normalize_region(r)}
        return set()

    def can_write_region(self, region: str | None) -> bool:
        if self.role == "admin":
            return True
        if self.role == "supervisor":
            if self.session is not None and hasattr(self.session, "can_write_region"):
                return bool(self.session.can_write_region(region))
            norm = _normalize_region(region)
            if not norm:
                return False
            return norm in {_normalize_region(r) for r in self.regions if _normalize_region(r)}
        return False

    def can_write_store_code(self, conn, store_code: str | None) -> bool:
        if self.role == "admin":
            return True
        if self.role != "supervisor":
            return False
        raw = str(store_code or "").strip().upper()
        if not raw:
            return False
        row = conn.execute(
            "SELECT region FROM canonical_stores WHERE UPPER(code) = ? OR UPPER(legacy_code) = ? LIMIT 1",
            (raw, raw),
        ).fetchone()
        if row is not None and row["region"]:
            return self.can_write_region(str(row["region"]))
        if self.session is not None and hasattr(self.session, "can_write_store"):
            return bool(self.session.can_write_store(raw))
        return False

    def can_read_store_code(self, conn, store_code: str | None) -> bool:
        if self.role in ("admin", "readonly_admin", "supervisor", "user"):
            return True
        if self.role != "store":
            return False
        allowed = self.allowed_store_codes or set()
        raw = str(store_code or "").strip().upper()
        if not raw or not allowed:
            return False
        if raw in allowed:
            return True
        row = conn.execute(
            "SELECT code FROM canonical_stores WHERE UPPER(code) = ? OR UPPER(legacy_code) = ? LIMIT 1",
            (raw, raw),
        ).fetchone()
        if row is not None and str(row["code"] or "").strip().upper() in allowed:
            return True
        if self.session is not None and hasattr(self.session, "can_read_store"):
            return bool(self.session.can_read_store(raw))
        return False


def _init_auth(app: Flask, auth_overrides: dict[str, Any] | None = None):
    mode = (
        os.environ.get("LANXIN_AUTH_GROUPS")
        or os.environ.get("LANXIN_AUTH")
        or "off"
    ).strip().lower()
    if mode not in ("on", "audit", "off", "demo"):
        raise RuntimeError(f"LANXIN_AUTH_GROUPS 模式非法：{mode!r}（仅支持 on|audit|off）")

    overrides: dict[str, Any] = {
        "default_mode": "off",
        "read_role": "user",
        "write_role": "supervisor",
        "user_get_paths": ["/*"],
        "supervisor_write_paths": ["/*"],
        "admin_paths": list(_ADMIN_PATHS),
        "public_get_paths": ["/healthz", "/ds/*", "/favicon.ico"],
        "userbar": True,
    }
    if auth_overrides:
        overrides.update(auth_overrides)
        if "mode" in auth_overrides:
            mode = str(auth_overrides["mode"]).lower()

    try:
        from lanxin_auth.flask_adapter import init_app as lanxin_init_app
    except ImportError:
        if mode != "off":
            raise RuntimeError(
                f"LANXIN_AUTH_GROUPS={mode} 但无法导入 lanxin_auth，拒绝降级启动"
            )
        return None
    auth = lanxin_init_app(app, "groups", **overrides)
    groups_tok = os.environ.get("LANXIN_GROUPS_TOKEN", "").strip()
    if auth is not None and groups_tok and groups_tok not in auth.cfg.service_tokens:
        auth.cfg.service_tokens[groups_tok] = ("groups-service", "admin")
    return auth


def _matches_groups_service_token() -> bool:
    expected = os.environ.get("LANXIN_GROUPS_TOKEN", "").strip()
    if not expected:
        return False
    auth_hdr = request.headers.get("Authorization", "").strip()
    got = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else request.headers.get("X-Lanxin-Token", "").strip()
    if not got:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), got.encode("utf-8"))


def _current_scope() -> _AuthScope:
    sess = getattr(g, "lanxin_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        name = str(getattr(sess, "name", "") or "unknown")
        raw_display = str(getattr(sess, "display", "") or "")
        display = engine.resolve_actor_name(name, display=raw_display) or name
        role = str(getattr(sess, "role", "user") or "user")
        if role not in ROLE_LABEL:
            role = "user"
        raw_regions = tuple(
            _normalize_region(r)
            for r in (getattr(sess, "regions", ()) or ())
            if _normalize_region(r)
        )
        raw_codes = tuple(
            str(c).strip().upper()
            for c in (getattr(sess, "store_codes", ()) or ())
            if str(c).strip()
        )
        raw_names = tuple(
            str(n).strip()
            for n in (getattr(sess, "store_names", ()) or ())
            if str(n).strip()
        )
        return _AuthScope(
            actor=name,
            display=display,
            role=role,
            via=str(getattr(sess, "via", "session") or "session"),
            regions=raw_regions,
            store_codes=raw_codes,
            store_names=raw_names,
            session=sess,
        )
    if _matches_groups_service_token():
        return _AuthScope(
            actor="groups-service",
            display="groups-service",
            role="admin",
            via="service-token",
        )
    dev_user = os.getenv("GROUPS_DEV_USER", "dev-admin").strip() or "dev-admin"
    dev_role = os.getenv("GROUPS_DEV_ROLE", "admin").strip().lower() or "admin"
    if dev_role not in ROLE_LABEL:
        dev_role = "admin"
    dev_display = engine.resolve_actor_name(dev_user) or dev_user
    dev_regions = tuple(
        _normalize_region(r)
        for r in os.getenv("GROUPS_DEV_REGIONS", "").replace("，", ",").split(",")
        if _normalize_region(r)
    )
    dev_stores = tuple(
        str(c).strip().upper()
        for c in os.getenv("GROUPS_DEV_STORE_CODES", "").replace("，", ",").split(",")
        if str(c).strip()
    )
    return _AuthScope(
        actor=dev_user,
        display=dev_display,
        role=dev_role,
        via="auth-off",
        regions=dev_regions,
        store_codes=dev_stores,
    )


def _current_actor() -> tuple[str, str, str]:
    s = _current_scope()
    return s.actor, s.display, s.role


def _can_edit() -> bool:
    return _current_scope().can_write


def _can_write_global() -> bool:
    return _current_scope().can_write_global


def _can_view_config() -> bool:
    return _current_scope().can_view_config


def _wants_json_response() -> bool:
    if request.path.startswith("/api/"):
        return True
    accept = (request.headers.get("Accept") or "").lower()
    if "application/json" in accept and "text/html" not in accept.split(",")[0]:
        return True
    return (request.headers.get("X-Requested-With") or "").lower() == "xmlhttprequest"


def _deny_forbidden(msg: str = "无权限") -> Response:
    if _wants_json_response():
        return jsonify({"error": msg}), 403
    abort(403, description=msg)


class _ScopeForbidden(PermissionError):
    pass


def _store_region_map(conn) -> dict[str, str]:
    return {
        str(r["code"]).strip().upper(): _normalize_region(r["region"])
        for r in conn.execute("SELECT code, region FROM canonical_stores")
    }


def _assert_mapping_write_allowed(
    conn,
    scope: _AuthScope,
    *,
    raw_name: str,
    target_code: str | None,
    status: str,
) -> None:
    if scope.is_admin:
        return
    if not scope.is_supervisor or not scope.regions:
        raise _ScopeForbidden("当前账号无权调整门店关联")
    name = str(raw_name or "").strip()
    reg_by_code = _store_region_map(conn)
    if name:
        prev = conn.execute("SELECT status, target_code FROM store_mappings WHERE raw_name = ?", (name,)).fetchone()
        if prev is not None and prev["target_code"]:
            prev_reg = reg_by_code.get(str(prev["target_code"]).strip().upper(), "")
            if prev_reg and not scope.can_write_region(prev_reg):
                raise _ScopeForbidden(f"该原始门店已关联至其他区域（{prev_reg}），督导无权修改")
    if status == "mapped":
        tc = str(target_code or "").strip().upper()
        if tc:
            t_reg = reg_by_code.get(tc, "")
            if t_reg and not scope.can_write_region(t_reg):
                raise _ScopeForbidden(f"督导仅允许将原始门店关联至本区域标准门店（目标门店属于{t_reg}）")
            if not t_reg:
                row_check = conn.execute(
                    "SELECT region FROM canonical_stores WHERE UPPER(code) = ?", (tc,)
                ).fetchone()
                if row_check is not None and not scope.can_write_region(str(row_check["region"] or "")):
                    raise _ScopeForbidden("督导仅允许将原始门店关联至本区域标准门店")


def _assert_group_assign_allowed(
    conn,
    scope: _AuthScope,
    *,
    room_ids: list[str],
    target_code: str | None,
    status: str,
) -> None:
    if scope.is_admin:
        return
    if not scope.is_supervisor or not scope.regions:
        raise _ScopeForbidden("当前账号无权调整客户群归属")
    reg_by_code = _store_region_map(conn)
    for rid in room_ids:
        r = conn.execute(
            "SELECT status, target_code, target_region FROM group_assignments WHERE room_id = ?",
            (str(rid or "").strip(),),
        ).fetchone()
        if r is not None and r["target_code"]:
            prev_reg = reg_by_code.get(str(r["target_code"]).strip().upper(), "") or _normalize_region(r["target_region"])
            if prev_reg and not scope.can_write_region(prev_reg):
                raise _ScopeForbidden(f"客户群当前归属其他区域（{prev_reg}），督导无权跨区改派")
    if status == "assigned":
        tc = str(target_code or "").strip().upper()
        if tc:
            t_reg = reg_by_code.get(tc, "")
            if t_reg and not scope.can_write_region(t_reg):
                raise _ScopeForbidden(f"督导仅允许将客户群指派至本区域门店（目标门店属于{t_reg}）")


def _assert_store_codes_in_scope(conn, scope: _AuthScope, store_codes: list[str] | None) -> None:
    if scope.is_admin:
        return
    if not scope.is_supervisor or not scope.regions:
        raise _ScopeForbidden("当前账号尚未绑定所辖售后区域，无权维护区域分群")
    codes = [str(c or "").strip().upper() for c in (store_codes or []) if str(c or "").strip()]
    if not codes:
        raise _ScopeForbidden("督导新建或编辑门店分群需至少选择 1 家本区域标准门店")
    reg_by_code = _store_region_map(conn)
    for code in codes:
        reg = reg_by_code.get(code, "")
        if not reg or not scope.can_write_region(reg):
            raise _ScopeForbidden(f"所选门店 {code} 不属于您所辖的售后区域，督导仅可选择本区域门店")


def _can_supervisor_manage_segment(conn, slug: str, scope: _AuthScope) -> bool:
    if scope.is_admin:
        return True
    if not scope.is_supervisor or not scope.regions:
        return False
    s = str(slug or "").strip().lower()
    row = conn.execute("SELECT is_system, created_by FROM segments WHERE slug = ?", (s,)).fetchone()
    if row is None:
        return False
    if int(row["is_system"] or 0) == 1:
        return False
    uc_row = conn.execute("SELECT template_json, created_by FROM user_cohorts WHERE id = ?", (s,)).fetchone()
    if uc_row is not None:
        try:
            tpl = json.loads(uc_row["template_json"] or "{}")
        except ValueError:
            tpl = {}
        owner_regs = tpl.get("owner_regions")
        if isinstance(owner_regs, list) and owner_regs:
            if not all(scope.can_write_region(r) for r in owner_regs):
                return False
    store_regs = [
        _normalize_region(r["region"])
        for r in conn.execute(
            """
            SELECT cs.region FROM segment_stores ss
            JOIN canonical_stores cs ON cs.code = ss.store_code
            WHERE ss.segment_slug = ?
            """,
            (s,),
        )
    ]
    if store_regs:
        return all(r and scope.can_write_region(r) for r in store_regs)
    creator = str(row["created_by"] or "").strip()
    return bool(creator and creator in (scope.actor, scope.display))


def _can_supervisor_manage_cohort(conn, cohort_id: str, scope: _AuthScope) -> bool:
    if scope.is_admin:
        return True
    if not scope.is_supervisor or not scope.regions:
        return False
    cid = str(cohort_id or "").strip()
    if not cid or cid in (
        cohorts.BASE_PERSON_ID,
        cohorts.BASE_VEHICLE_ID,
        cohorts.BASE_STORE_ID,
        cohorts.DEFAULT_COHORT_ID,
        cohorts.BUILTIN_VIP_ID,
        cohorts.BUILTIN_WECHAT_ID,
        "all-active",
        "direct-stores",
        "agency-stores",
    ) or cid in cohorts.BUILTIN_PERSON_IDS or cid.startswith((cohorts.BUILTIN_SERIES_PREFIX, "region-", "func-")):
        return False
    seg = conn.execute("SELECT is_system FROM segments WHERE slug = ?", (cid,)).fetchone()
    if seg is not None:
        return _can_supervisor_manage_segment(conn, cid, scope)
    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        return False
    if str(row["kind"] or "") == "builtin" or int(row["is_default"] or 0) == 1:
        return False
    try:
        tpl = json.loads(row["template_json"] or "{}")
    except ValueError:
        tpl = {}
    owner_regs = tpl.get("owner_regions")
    if isinstance(owner_regs, list) and owner_regs:
        return all(scope.can_write_region(r) for r in owner_regs)
    mode = str(row["cohort_mode"] or "")
    if mode == "filter":
        try:
            fr = json.loads(row["filter_rules_json"] or "{}")
        except ValueError:
            fr = {}
        f_reg = _normalize_region(fr.get("region"))
        f_store = str(fr.get("store_code") or "").strip().upper()
        if not f_reg and not f_store:
            return False
        if f_reg and not scope.can_write_region(f_reg):
            return False
        if f_store and not scope.can_write_store_code(conn, f_store):
            return False
        return True
    if mode == "manual":
        codes = [
            str(r["store_code"]).strip().upper()
            for r in conn.execute("SELECT store_code FROM user_cohort_records WHERE cohort_id = ?", (cid,))
            if str(r["store_code"] or "").strip()
        ]
        if codes:
            return all(scope.can_write_store_code(conn, c) for c in codes)
        creator = str(row["created_by"] or "").strip()
        return bool(creator and creator in (scope.actor, scope.display))
    # upload 模式：记录必须全量属于本区域，且无任何他区记录
    reg_by_code = _store_region_map(conn)
    recs = list(
        conn.execute(
            "SELECT store_code, region FROM user_cohort_records WHERE cohort_id = ?",
            (cid,),
        )
    )
    if not recs:
        creator = str(row["created_by"] or "").strip()
        return bool(creator and creator in (scope.actor, scope.display))
    matched_own = 0
    for rec in recs:
        sc = str(rec["store_code"] or "").strip().upper()
        reg = reg_by_code.get(sc, "") if sc else ""
        if not reg:
            reg = _normalize_region(rec["region"])
        if reg:
            if not scope.can_write_region(reg):
                return False
            matched_own += 1
        elif sc:
            return False
    return matched_own > 0


def _assert_filter_rules_in_scope(conn, scope: _AuthScope, filters: dict[str, Any]) -> None:
    if scope.is_admin:
        return
    if not scope.is_supervisor or not scope.regions:
        raise _ScopeForbidden("当前账号尚未绑定所辖售后区域，无权创建或修改筛选分群")
    f_reg = _normalize_region(filters.get("region"))
    f_store = str(filters.get("store_code") or "").strip().upper()
    if f_reg and not scope.can_write_region(f_reg):
        raise _ScopeForbidden(f"督导仅可限定本区域筛选条件（{f_reg} 不在所辖范围内）")
    if f_store and not scope.can_write_store_code(conn, f_store):
        raise _ScopeForbidden(f"督导仅可选择本区域标准门店（{f_store} 不在所辖范围内）")
    if not f_reg and not f_store:
        raise _ScopeForbidden("督导新建或编辑筛选分群必须限定在所辖售后区域或本区门店范围内")


def _filter_records_for_store_scope(records: list[dict[str, Any]], allowed_codes: set[str]) -> list[dict[str, Any]]:
    if not allowed_codes:
        return []
    out: list[dict[str, Any]] = []
    for r in records:
        sc = str(r.get("store_code") or r.get("code") or "").strip().upper()
        if sc and sc in allowed_codes:
            out.append(r)
    return out


def _owner_in_store_scope(conn, owner_id: str, allowed_codes: set[str]) -> bool:
    if not allowed_codes:
        return False
    oid = str(owner_id or "").strip()
    if not oid:
        return False
    row = conn.execute(
        "SELECT primary_store_code FROM owner_profiles WHERE owner_id = ?",
        (oid,),
    ).fetchone()
    if row is None:
        return False
    if str(row["primary_store_code"] or "").strip().upper() in allowed_codes:
        return True
    ph = ",".join("?" for _ in allowed_codes)
    hit = conn.execute(
        f"""
        SELECT 1 FROM owner_vehicles ov
        JOIN vehicle_attribution v ON v.vin = ov.vin
        WHERE ov.owner_id = ? AND UPPER(ifnull(v.target_code, '')) IN ({ph})
        LIMIT 1
        """,
        [oid, *sorted(allowed_codes)],
    ).fetchone()
    return hit is not None


def _vehicle_in_store_scope(conn, vin: str, allowed_codes: set[str]) -> bool:
    if not allowed_codes:
        return False
    v = str(vin or "").strip().upper()
    if not v:
        return False
    row = conn.execute("SELECT target_code FROM vehicle_attribution WHERE vin = ?", (v,)).fetchone()
    if row is None:
        return False
    return str(row["target_code"] or "").strip().upper() in allowed_codes


def _csrf_token() -> str:
    tok = session.get("_csrf_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        session["_csrf_token"] = tok
    return str(tok)


def _verify_csrf() -> None:
    expected = session.get("_csrf_token", "")
    got = request.form.get("_csrf", "") or request.headers.get("X-CSRF-Token", "")
    if not expected or not got or not hmac.compare_digest(str(expected), str(got)):
        abort(400, description="页面校验已过期，请刷新后重试")


_SAFE_HOST_RE = re.compile(r"^[a-zA-Z0-9.-]+(?::\d+)?$")


def _req_host_header() -> str:
    raw = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",")[0].strip()
    return raw if _SAFE_HOST_RE.match(raw) else ""


def _wechat_base_url() -> str:
    """解析企业微信管理根地址（公网网关下返回 https://<host>/timeout，本地直连返回 http://127.0.0.1:5001）。"""
    explicit = os.getenv("LANXIN_WECHAT_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    explicit_grp = os.getenv("LANXIN_WECHAT_GROUPS_URL", "").strip().rstrip("/")
    if explicit_grp and explicit_grp.endswith("/group-assignments"):
        return explicit_grp[: -len("/group-assignments")]
    raw_host = _req_host_header()
    host_name = raw_host.split(":")[0].lower()
    prefix = (request.headers.get("X-Forwarded-Prefix") or request.script_root or "").strip()
    proto = (request.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "https"
    is_local = not host_name or host_name in ("localhost", "127.0.0.1", "testserver") or host_name.startswith("127.")
    if not is_local or prefix.startswith("/segments"):
        gw_host = raw_host if not is_local else "portal.example.invalid"
        return f"{proto}://{gw_host}/timeout"
    return "http://127.0.0.1:5001"


def _wechat_groups_redirect_url() -> str:
    """构造「企业微信管理」客户群归属页跳转目标（公网网关下返回完整绝对 URL 避免 Nginx proxy_redirect 拼接 /segments/）。"""
    explicit = os.getenv("LANXIN_WECHAT_GROUPS_URL", "").strip().rstrip("/")
    if explicit:
        target = explicit
    else:
        target = f"{_wechat_base_url()}/group-assignments"
    qs = request.query_string.decode("utf-8", errors="ignore").strip()
    if qs:
        sep = "&" if "?" in target else "?"
        target = f"{target}{sep}{qs}"
    return target


def _resolve_api_actor(body: dict[str, Any]) -> tuple[str, str]:
    """解析 API 写入操作人：内部服务令牌或超管可透传真实业务操作人姓名与角色。"""
    _, actor, role = _current_actor()
    sess = getattr(g, "lanxin_session", None)
    trusted = (
        role == "admin"
        or (sess is not None and getattr(sess, "via", "") == "service-token")
        or _matches_groups_service_token()
    )
    if trusted and isinstance(body, dict):
        req_actor = str(body.get("actor") or "").strip()
        if req_actor:
            actor = engine.resolve_actor_name(req_actor) or req_actor
        req_role = str(body.get("actor_role") or "").strip().lower()
        if req_role in ROLE_LABEL:
            role = req_role
    return actor, role


def _safe_next(raw: str | None, fallback: str) -> str:
    target = (raw or "").strip()
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or "\\" in target
        or "\r" in target
        or "\n" in target
    ):
        return fallback
    return target


def create_app(
    *,
    db_path: str | Path | None = None,
    export_path: str | Path | None = None,
    auth_overrides: dict[str, Any] | None = None,
) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
    )
    app.secret_key = (
        os.getenv("GROUPS_SECRET_KEY")
        or os.getenv("LANXIN_AUTH_SESSION_SECRET")
        or secrets.token_hex(24)
    )
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 允许上传 64MB 车主 CSV / 客户车辆关系 XLSX
    app.config["GROUPS_DB_PATH"] = Path(db_path) if db_path else config.db_path()
    app.config["GROUPS_EXPORT_PATH"] = Path(export_path) if export_path else config.export_path()
    app.config["JSON_AS_ASCII"] = False
    if hasattr(app, "json") and hasattr(app.json, "ensure_ascii"):
        app.json.ensure_ascii = False

    # 无筛选全量分群记录与详情 UTF-8 / Gzip 响应缓存（按分群版本键自动失效）
    _cohort_records_cache: dict[str, tuple[tuple[Any, ...], bytes, bytes]] = {}
    _cohort_detail_cache: dict[str, tuple[tuple[Any, ...], bytes, bytes]] = {}
    _cohort_cache_lock = threading.Lock()

    def _compact_json_response(payload: dict[str, Any], *, status: int = 200, allow_gzip: bool = True) -> Response:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
        if allow_gzip and "gzip" in accept_enc:
            gz = gzip.compress(raw, compresslevel=4)
            return Response(
                gz,
                status=status,
                mimetype="application/json; charset=utf-8",
                headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
            )
        return Response(
            raw,
            status=status,
            mimetype="application/json; charset=utf-8",
            headers={"Vary": "Accept-Encoding"},
        )

    # BoardUI 静态资产内联辅助
    _ds_cache: dict[str, str] = {}

    def _ds(name: str) -> str:
        if name not in _ds_cache:
            p = config.DS_DIR / name
            _ds_cache[name] = p.read_text(encoding="utf-8") if p.is_file() else ""
        return _ds_cache[name]

    app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
    app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
    app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
    app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")
    app.jinja_env.filters["nobreak_tail"] = _nobreak_tail
    app.jinja_env.filters["audit_target_label"] = _audit_target_label

    _init_auth(app, auth_overrides=auth_overrides)

    contacts_syncer = watcher.ContactsAutoSyncer(
        app.config["GROUPS_DB_PATH"],
        app.config["GROUPS_EXPORT_PATH"],
    )
    app.extensions["contacts_auto_syncer"] = contacts_syncer

    @app.before_request
    def _enforce_rbac_and_sync_contacts():
        path = request.path
        if path.startswith(("/ds/", "/favicon.ico", "/_auth/")) or path == "/healthz":
            return None
        scope = _current_scope()
        is_safe = request.method in ("GET", "HEAD", "OPTIONS")
        # 1. 通知管理：仅超级管理员与只读管理员可见，仅超级管理员可写
        if path == "/notifications" or path.startswith(("/notifications/", "/api/notifications/")):
            if not scope.can_view_config:
                return _deny_forbidden("无权限访问通知管理")
            if not is_safe and not scope.can_write_global:
                return _deny_forbidden("仅超级管理员可修改通知配置")
        # 2. 全局同步与全局导入接口：仅超级管理员（含内部服务令牌）可写
        if not is_safe and path in _GLOBAL_ADMIN_WRITE_PATHS:
            if not scope.can_write_global:
                return _deny_forbidden("仅超级管理员可执行全量同步或全局导入")
        # 3. 普通用户（user）禁止查看/导出单客与单车明细
        if scope.is_user and (
            path == "/owners"
            or path.startswith("/owners/")
            or path == "/vehicles"
            or path.startswith("/vehicles/")
            or path == "/api/v1/owners"
            or path.startswith("/api/v1/owners/")
            or path == "/api/v1/vehicles"
            or path.startswith("/api/v1/vehicles/")
            or path == "/api/v1/groups"
            or path.startswith("/api/v1/groups/")
        ):
            return _deny_forbidden("当前角色仅支持查看汇总数据，无权查看单客或单车明细")
        # 4. 只读管理员 / 门店 / 用户一律零写入（排除只读查询 /api/v1/resolve）
        if not is_safe and path != "/api/v1/resolve" and not scope.can_write:
            return _deny_forbidden("当前角色为只读权限，禁止写入操作")
        if request.method == "GET":
            contacts_syncer.check_and_sync()
        return None

    def get_db():
        conn = getattr(g, "_groups_db", None)
        if conn is None:
            conn = db.connect(app.config["GROUPS_DB_PATH"])
            g._groups_db = conn
        return conn

    @app.teardown_appcontext
    def _close_db(_exc):
        conn = getattr(g, "_groups_db", None)
        if conn is not None:
            conn.close()

    @app.context_processor
    def _inject_globals():
        scope = _current_scope()
        return {
            "actor_name": scope.actor,
            "actor_display": scope.display,
            "actor_role": scope.role,
            "actor_role_label": ROLE_LABEL.get(scope.role, scope.role),
            "role_label": ROLE_LABEL,
            "can_edit": scope.can_write,
            "can_write_global": scope.can_write_global,
            "can_view_config": scope.can_view_config,
            "can_view_details": scope.can_view_details,
            "is_admin_role": scope.is_admin,
            "is_supervisor_role": scope.is_supervisor,
            "is_store_role": scope.is_store,
            "is_user_role": scope.is_user,
            "scope_regions": scope.regions,
            "scope_store_codes": scope.store_codes,
            "scope_store_names": scope.store_names,
            "csrf_token": _csrf_token,
            "standard_regions": config.STANDARD_REGIONS,
            "owner_type_label": OWNER_TYPE_LABEL,
            "owner_role_label": ops.OWNER_ROLE_LABEL,
            "action_label": ACTION_LABEL,
            "action_tone": ACTION_TONE,
            "segment_colors": SEGMENT_COLORS,
            "lanxin_user": getattr(g, "lanxin_session", None),
        }

    def _after_write(conn) -> None:
        ok, err = export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
        if not ok:
            flash(f"数据已保存，同步导出失败：{err}", "warning")

    # ---------------------------------------------------------------- Static & Health
    @app.get("/ds/brand/<path:name>")
    def ds_brand(name: str):
        return send_from_directory(str(config.DS_DIR / "brand"), name)

    @app.get("/favicon.ico")
    def favicon_ico():
        return send_from_directory(str(config.DS_DIR / "brand"), "favicon.ico")

    @app.get("/healthz")
    def healthz():
        conn = get_db()
        s = engine.summarize(conn)
        return jsonify({
            "ok": True,
            "service": "lanxin-groups",
            "stores_active": s["stores_active"],
            "groups_total": s["groups_total"],
            "groups_pending": s["groups_pending"],
            "owners_total": s["owners_total"],
            "export_version": int(db.get_meta(conn, "export_version", "0") or 0),
        })

    # ---------------------------------------------------------------- Web Pages
    def _render_stores_page():
        conn = get_db()
        scope = _current_scope()
        allowed_codes = scope.allowed_store_codes
        region = (request.args.get("region") or "").strip()
        segment = (request.args.get("segment") or "").strip()
        store_type = (request.args.get("store_type") or "").strip()
        store_func = (request.args.get("store_func") or "").strip()
        supervisor_name = (request.args.get("supervisor_name") or "").strip()
        tech_region = (request.args.get("tech_region") or "").strip()
        status_val = (request.args.get("status") or "active").strip().lower()
        if status_val not in ("active", "retired", "all"):
            status_val = "active"
        q = (request.args.get("q") or "").strip()
        summary = engine.summarize(conn)
        stats = ops.store_stats(conn, allowed_store_codes=allowed_codes)
        entity_overview = ops.entity_overview(conn, allowed_store_codes=allowed_codes)
        stores = ops.list_stores(
            conn,
            region=region,
            segment=segment,
            store_type=store_type,
            store_func=store_func,
            supervisor_name=supervisor_name,
            tech_region=tech_region,
            q=q,
            status=status_val,
            allowed_store_codes=allowed_codes,
        )
        segments = ops.list_segments(conn)
        all_cohorts = cohorts.list_cohorts(conn)
        cohorts_summary = {
            "total": len(all_cohorts),
            "builtin": sum(1 for c in all_cohorts if c.get("kind") == "builtin"),
            "custom": sum(1 for c in all_cohorts if c.get("kind") != "builtin"),
        }
        qs_base = {
            k: v
            for k, v in {
                "region": region,
                "segment": segment,
                "store_type": store_type,
                "store_func": store_func,
                "supervisor_name": supervisor_name,
                "tech_region": tech_region,
                "status": status_val if status_val != "active" else "",
                "q": q,
            }.items()
            if v
        }
        return render_template(
            "stores.html",
            active_entity="store",
            entity_overview=entity_overview,
            summary=summary,
            stats=stats,
            cohorts_summary=cohorts_summary,
            stores=stores,
            segments=segments,
            region=region,
            segment=segment,
            store_type=store_type,
            store_func=store_func,
            supervisor_name=supervisor_name,
            tech_region=tech_region,
            status=status_val,
            q=q,
            qs_base=urlencode(qs_base),
            last_sync_at=db.get_meta(conn, "last_sync_at", ""),
            export_version=db.get_meta(conn, "export_version", "0"),
        )

    @app.get("/")
    def index():
        return _render_stores_page()

    @app.get("/entities")
    def entities_page():
        scope = _current_scope()
        ent = (request.args.get("entity") or request.args.get("tab") or "store").strip().lower()
        if ent in ("person", "owner", "owners"):
            if not scope.can_view_details:
                return _deny_forbidden("当前角色仅支持查看汇总信息，无权查看车主实体明细")
            return _render_owners_page()
        if ent in ("vehicle", "vehicles"):
            if not scope.can_view_details:
                return _deny_forbidden("当前角色仅支持查看汇总信息，无权查看车辆实体明细")
            return _render_vehicles_page()
        return _render_stores_page()

    @app.get("/stores")
    def stores_page():
        return _render_stores_page()

    @app.get("/stores/export.csv")
    @app.get("/api/v1/stores/export.csv")
    def stores_export_csv():
        conn = get_db()
        scope = _current_scope()
        status_val = (request.args.get("status") or "active").strip().lower()
        if status_val not in ("active", "retired", "all"):
            status_val = "active"
        csv_text = ops.export_stores_csv(
            conn,
            region=(request.args.get("region") or "").strip(),
            segment=(request.args.get("segment") or "").strip(),
            store_type=(request.args.get("store_type") or "").strip(),
            store_func=(request.args.get("store_func") or "").strip(),
            supervisor_name=(request.args.get("supervisor_name") or "").strip(),
            tech_region=(request.args.get("tech_region") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            status=status_val,
            allowed_store_codes=scope.allowed_store_codes,
        )
        fname = f"云驰门店档案_{config.now_beijing()[:10].replace('-', '')}.csv"
        resp = Response(csv_text.encode("utf-8"), mimetype="text/csv; charset=utf-8")
        resp.headers["Content-Disposition"] = f"attachment; filename=\"stores.csv\"; filename*=UTF-8''{quote(fname)}"
        return resp

    @app.get("/stores/<path:store_code>")
    def store_detail_page(store_code: str):
        conn = get_db()
        scope = _current_scope()
        if scope.is_store and not scope.can_read_store_code(conn, store_code):
            return _deny_forbidden("无权限查看非本门店档案")
        detail = ops.get_store_detail(
            conn,
            store_code,
            wechat_base_url=_wechat_base_url(),
            host_header=_req_host_header(),
        )
        if scope.is_user:
            detail["vehicles_preview"] = []
            detail["owners_preview"] = []
            detail["linked_groups"] = []
        return render_template(
            "store_detail.html",
            found_in_base=bool(detail.get("found_in_base")),
            store=detail,
        )

    @app.get("/mappings")
    def mappings_page():
        conn = get_db()
        scope = _current_scope()
        status = (request.args.get("status") or "").strip()
        region = (request.args.get("region") or "").strip()
        source = (request.args.get("source") or "").strip()
        q = (request.args.get("q") or "").strip()
        summary = engine.summarize(conn)
        rows = ops.list_mappings(
            conn,
            status=status,
            region=region,
            source=source,
            q=q,
            allowed_store_codes=scope.allowed_store_codes,
        )
        all_active_stores = ops.list_stores(conn, status="active", allowed_store_codes=scope.allowed_store_codes)
        if scope.is_admin:
            editable_stores = all_active_stores
        elif scope.is_supervisor:
            editable_stores = [st for st in all_active_stores if scope.can_write_region(st.get("region"))]
        else:
            editable_stores = []
        for row in rows:
            if scope.is_admin:
                row["can_edit_row"] = True
            elif scope.is_supervisor:
                t_reg = str(row.get("target_region") or "").strip()
                row["can_edit_row"] = bool(scope.regions) and (not row.get("target_code") or scope.can_write_region(t_reg))
            else:
                row["can_edit_row"] = False
        return render_template(
            "mappings.html",
            summary=summary,
            rows=rows,
            active_stores=editable_stores,
            all_active_stores=all_active_stores,
            status=status,
            region=region,
            source=source,
            q=q,
        )

    @app.post("/mappings/update")
    def mappings_update():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        raw_name = (request.form.get("raw_name") or "").strip()
        status = (request.form.get("status") or "mapped").strip()
        target_code = (request.form.get("target_code") or "").strip()
        if target_code == "__non_store__":
            status = "non_store"
            target_code = ""
        elif target_code and status == "pending":
            status = "mapped"
        try:
            _assert_mapping_write_allowed(conn, scope, raw_name=raw_name, target_code=target_code or None, status=status)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        note = (request.form.get("note") or "").strip()
        nxt = _safe_next(request.form.get("next"), "/mappings")
        try:
            ops.set_store_mapping(
                conn,
                raw_name=raw_name,
                target_code=target_code or None,
                status=status,
                note=note,
                actor=scope.display,
                actor_role=scope.role,
            )
            _after_write(conn)
            flash(f"已更新「{raw_name}」门店关联", "success")
        except (ops.ValidationError, ops.NotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(nxt)

    @app.get("/groups")
    def groups_page():
        return redirect(_wechat_groups_redirect_url(), code=302)

    @app.post("/groups/assign")
    def groups_assign():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        room_id = (request.form.get("room_id") or "").strip()
        status = (request.form.get("status") or "assigned").strip()
        target_code = (request.form.get("target_code") or "").strip()
        if target_code == "__non_store__":
            status = "non_store"
            target_code = ""
        elif target_code and status == "pending":
            status = "assigned"
        try:
            _assert_group_assign_allowed(conn, scope, room_ids=[room_id], target_code=target_code or None, status=status)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        note = (request.form.get("note") or "").strip()
        nxt = _safe_next(request.form.get("next"), "/groups")
        try:
            ops.assign_group(
                conn,
                room_id=room_id,
                target_code=target_code or None,
                status=status,
                note=note,
                actor=scope.display,
                actor_role=scope.role,
            )
            _after_write(conn)
            flash("已更新客户群归属", "success")
        except (ops.ValidationError, ops.NotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(nxt)

    @app.post("/groups/batch-assign")
    def groups_batch_assign():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        room_ids = request.form.getlist("room_ids")
        status = (request.form.get("status") or "assigned").strip()
        target_code = (request.form.get("target_code") or "").strip()
        if target_code == "__non_store__":
            status = "non_store"
            target_code = ""
        elif target_code and status == "pending":
            status = "assigned"
        try:
            _assert_group_assign_allowed(conn, scope, room_ids=room_ids, target_code=target_code or None, status=status)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        note = (request.form.get("note") or "").strip()
        nxt = _safe_next(request.form.get("next"), "/groups")
        try:
            cnt = ops.batch_assign_groups(
                conn,
                room_ids=room_ids,
                target_code=target_code or None,
                status=status,
                note=note,
                actor=scope.display,
                actor_role=scope.role,
            )
            _after_write(conn)
            flash(f"已批量更新 {cnt} 个客户群归属", "success")
        except (ops.ValidationError, ops.NotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(nxt)

    @app.get("/segments")
    def segments_page():
        return redirect("/cohorts?entity_type=store", code=302)

    @app.post("/segments/create")
    def segments_create():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        store_codes = request.form.getlist("store_codes")
        try:
            _assert_store_codes_in_scope(conn, scope, store_codes)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        try:
            name_val = (request.form.get("name") or "").strip()
            slug_val = (request.form.get("slug") or "").strip()
            if not slug_val:
                slug_val = f"seg-{secrets.token_hex(4)}"
            ops.create_segment(
                conn,
                slug=slug_val,
                name=name_val,
                description=(request.form.get("description") or "").strip(),
                color=(request.form.get("color") or "blue").strip(),
                store_codes=store_codes,
                actor=scope.display,
                actor_role=scope.role,
                owner_regions=list(scope.regions) if scope.is_supervisor else None,
            )
            _clear_cohort_caches()
            _after_write(conn)
            flash(f"已新建门店分群「{name_val}」", "success")
        except ops.ValidationError as exc:
            flash(str(exc), "error")
        return redirect("/cohorts?entity_type=store")

    @app.post("/segments/<slug>/update")
    def segments_update(slug: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        store_codes = request.form.getlist("store_codes")
        if scope.is_supervisor:
            if not _can_supervisor_manage_segment(conn, slug, scope):
                abort(403, description="督导无权修改内置或非本区域门店分群")
            try:
                _assert_store_codes_in_scope(conn, scope, store_codes)
            except _ScopeForbidden as exc:
                abort(403, description=str(exc))
        try:
            name_val = (request.form.get("name") or "").strip()
            seg = ops.update_segment(
                conn,
                slug=slug,
                name=name_val,
                description=(request.form.get("description") or "").strip(),
                color=(request.form.get("color") or "blue").strip(),
                store_codes=store_codes,
                actor=scope.display,
                actor_role=scope.role,
            )
            _clear_cohort_caches()
            _after_write(conn)
            flash(f"已保存门店分群「{seg['name']}」", "success")
        except (ops.ValidationError, ops.NotFoundError) as exc:
            flash(str(exc), "error")
        return redirect("/cohorts?entity_type=store")

    @app.post("/segments/<slug>/delete")
    def segments_delete(slug: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_segment(conn, slug, scope):
            abort(403, description="督导无权删除内置或非本区域门店分群")
        try:
            row = conn.execute("SELECT name FROM segments WHERE slug = ?", (slug,)).fetchone()
            seg_name = row["name"] if row else "门店分群"
            ops.delete_segment(conn, slug=slug, actor=scope.display, actor_role=scope.role)
            _clear_cohort_caches()
            _after_write(conn)
            flash(f"已删除门店分群「{seg_name}」", "success")
        except (ops.ValidationError, ops.NotFoundError) as exc:
            flash(str(exc), "error")
        return redirect("/cohorts?entity_type=store")

    def _save_cohort_upload(
        file_storage,
        tmp_dir: Path,
        *,
        stem: str,
        allowed_exts: tuple[str, ...] = (".xlsx", ".csv"),
    ) -> tuple[Path, str]:
        if file_storage is None or not (file_storage.filename or "").strip():
            raise cohorts.CohortValidationError("请先选择要上传的数据文件")
        orig_name = Path(file_storage.filename).name
        ext = Path(orig_name).suffix.lower()
        if ext not in allowed_exts:
            allowed_label = " / ".join(allowed_exts)
            raise cohorts.CohortValidationError(f"仅支持上传 {allowed_label} 格式文件")
        dest = tmp_dir / f"{stem}{ext}"
        file_storage.save(str(dest))
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass
        return dest, orig_name

    def _parse_optional_int(raw: Any) -> int | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            val = int(text)
            return val if val >= 1 else None
        except ValueError:
            return None

    @app.get("/cohorts")
    def cohorts_page():
        conn = get_db()
        scope = _current_scope()
        allowed_codes = scope.allowed_store_codes
        all_cohorts = cohorts.list_cohorts(conn)
        entities_summary = cohorts.get_entities_summary(conn, all_cohorts)
        by_id = {c["id"]: c for c in all_cohorts}

        raw_et = (request.args.get("entity_type") or "").strip().lower()
        selected_id = (request.args.get("cohort_id") or "").strip()
        if scope.is_user:
            if raw_et in (cohorts.ENTITY_PERSON, cohorts.ENTITY_VEHICLE):
                return _deny_forbidden("当前角色仅支持查看汇总信息，无权查看单客或单车分群明细")
            if selected_id and selected_id in by_id and by_id[selected_id]["entity_type"] in (cohorts.ENTITY_PERSON, cohorts.ENTITY_VEHICLE):
                return _deny_forbidden("当前角色仅支持查看汇总信息，无权查看单客或单车分群明细")
            entity_type = cohorts.ENTITY_STORE
        elif raw_et in (cohorts.ENTITY_PERSON, cohorts.ENTITY_VEHICLE, cohorts.ENTITY_STORE):
            entity_type = raw_et
        elif selected_id and selected_id in by_id:
            entity_type = by_id[selected_id]["entity_type"]
        else:
            entity_type = cohorts.ENTITY_PERSON

        entity_cohorts = [c for c in all_cohorts if c["entity_type"] == entity_type]
        for c in entity_cohorts:
            if scope.is_admin:
                c["can_manage"] = c.get("cohort_mode") in ("manual", "filter", "upload")
            elif scope.is_supervisor:
                c["can_manage"] = _can_supervisor_manage_cohort(conn, c["id"], scope)
            else:
                c["can_manage"] = False
        base_cohorts = [c for c in entity_cohorts if c["cohort_mode"] == "base"]
        builtin_cohorts = [c for c in entity_cohorts if c["cohort_mode"] == "builtin"]
        custom_cohorts = [c for c in entity_cohorts if c["cohort_mode"] in ("manual", "filter", "upload")]

        valid_ids = {c["id"] for c in entity_cohorts}
        if not selected_id or selected_id not in valid_ids:
            if base_cohorts:
                selected_id = base_cohorts[0]["id"]
            elif entity_cohorts:
                selected_id = entity_cohorts[0]["id"]
            elif entity_type == cohorts.ENTITY_STORE:
                selected_id = cohorts.BASE_STORE_ID
            else:
                selected_id = cohorts.BASE_PERSON_ID if entity_type == cohorts.ENTITY_PERSON else cohorts.BASE_VEHICLE_ID
        selected_cohort = cohorts.get_cohort_detail(conn, selected_id)
        if scope.is_admin:
            selected_cohort["can_manage"] = bool(selected_cohort.get("is_default") or selected_cohort.get("cohort_mode") in ("manual", "filter", "upload"))
        elif scope.is_supervisor:
            selected_cohort["can_manage"] = _can_supervisor_manage_cohort(conn, selected_cohort["id"], scope)
        else:
            selected_cohort["can_manage"] = False

        region = (request.args.get("region") or "").strip()
        q = (request.args.get("q") or "").strip()
        try:
            page = max(1, int(request.args.get("page") or 1))
        except ValueError:
            page = 1
        size = 50
        if allowed_codes is not None:
            raw_rec = cohorts.get_cohort_records(
                conn,
                selected_cohort["id"],
                region=region,
                q=q,
                limit=0,
                offset=0,
                host_header=_req_host_header(),
            )
            scoped_recs = _filter_records_for_store_scope(raw_rec["records"], allowed_codes)
            off = (page - 1) * size
            sliced = scoped_recs[off: off + size]
            rec_data = {**raw_rec, "total": len(scoped_recs), "count": len(sliced), "offset": off, "limit": size, "records": sliced}
        else:
            rec_data = cohorts.get_cohort_records(
                conn,
                selected_cohort["id"],
                region=region,
                q=q,
                limit=size,
                offset=(page - 1) * size,
                host_header=_req_host_header(),
            )
        total_pages = max(1, (rec_data["total"] + size - 1) // size)
        qs_base = {
            k: v
            for k, v in {
                "entity_type": entity_type,
                "cohort_id": selected_cohort["id"],
                "region": region,
                "q": q,
            }.items()
            if v
        }
        nss_dir = config.nss_data_dir()
        has_nss_source = bool(
            scope.can_write_global
            and nss_dir is not None
            and ((nss_dir / "vehicles.json").is_file() or (nss_dir / "datasets.json").is_file())
        )
        active_stores = ops.list_stores(conn, status="active", allowed_store_codes=allowed_codes)
        if scope.is_admin:
            editable_stores = active_stores
            editable_regions = list(config.STANDARD_REGIONS)
        elif scope.is_supervisor:
            editable_stores = [s for s in active_stores if scope.can_write_region(s.get("region"))]
            editable_regions = [r for r in config.STANDARD_REGIONS if scope.can_write_region(r)]
            for r in scope.regions:
                if r and r not in editable_regions:
                    editable_regions.append(r)
        else:
            editable_stores = []
            editable_regions = []
        stores_by_region: dict[str, list[dict[str, Any]]] = {}
        for r in editable_regions:
            stores_by_region[r] = [s for s in editable_stores if _normalize_region(s.get("region")) == _normalize_region(r)]
        others = [s for s in editable_stores if _normalize_region(s.get("region")) not in {_normalize_region(k) for k in stores_by_region}]
        if others:
            stores_by_region["其他"] = others
        st_stats = ops.store_stats(conn, allowed_store_codes=allowed_codes)
        v_stats = ops.vehicle_stats(conn, allowed_store_codes=allowed_codes)
        series_options = list(dict.fromkeys([
            *list(v_stats.get("by_aftersales_series", {}).keys()),
            *list(v_stats.get("by_series", {}).keys()),
        ]))
        data_type_options = [k for k in v_stats.get("by_data_type", {}).keys() if k and k != "未标注"]
        return render_template(
            "cohorts.html",
            entity_type=entity_type,
            entities_summary=entities_summary,
            all_cohorts=all_cohorts,
            entity_cohorts=entity_cohorts,
            base_cohorts=base_cohorts,
            builtin_cohorts=builtin_cohorts,
            custom_cohorts=custom_cohorts,
            selected_cohort=selected_cohort,
            rec_data=rec_data,
            active_stores=editable_stores,
            all_active_stores=active_stores,
            editable_regions=editable_regions,
            stores_by_region=stores_by_region,
            store_stats=st_stats,
            series_options=series_options,
            data_type_options=data_type_options,
            page=page,
            total_pages=total_pages,
            region=region,
            q=q,
            qs_base=urlencode(qs_base),
            has_nss_source=has_nss_source,
        )

    @app.post("/cohorts/create-manual-store")
    def cohorts_create_manual_store():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        store_codes = request.form.getlist("store_codes")
        try:
            _assert_store_codes_in_scope(conn, scope, store_codes)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        try:
            res = cohorts.create_manual_store_cohort(
                conn,
                name=(request.form.get("name") or "").strip(),
                description=(request.form.get("description") or "").strip(),
                color=(request.form.get("color") or "blue").strip(),
                store_codes=store_codes,
                slug=(request.form.get("slug") or "").strip(),
                actor=scope.display,
                actor_role=scope.role,
                owner_regions=list(scope.regions) if scope.is_supervisor else None,
            )
            _clear_cohort_caches()
            _after_write(conn)
            cohort = res["cohort"]
            ops._notify_segment_updated(cohort["name"], actor=scope.display, entity_type=cohort["entity_type"], slug=cohort["id"])
            flash(f"已手动勾选新建门店分群「{cohort['name']}」，包含 {cohort['record_count']} 家门店", "success")
            return redirect(f"/cohorts?entity_type=store&cohort_id={quote(cohort['id'])}#cohort-records")
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        return redirect("/cohorts?entity_type=store")

    @app.post("/cohorts/<cohort_id>/update-manual-store")
    def cohorts_update_manual_store(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        store_codes = request.form.getlist("store_codes")
        if scope.is_supervisor:
            if not _can_supervisor_manage_cohort(conn, cohort_id, scope):
                abort(403, description="督导无权修改内置或非本区域分群")
            try:
                _assert_store_codes_in_scope(conn, scope, store_codes)
            except _ScopeForbidden as exc:
                abort(403, description=str(exc))
        try:
            cohort = cohorts.update_manual_store_cohort(
                conn,
                cohort_id,
                name=(request.form.get("name") or "").strip(),
                description=(request.form.get("description") or "").strip(),
                color=(request.form.get("color") or "blue").strip(),
                store_codes=store_codes,
                actor=scope.display,
                actor_role=scope.role,
            )
            _clear_cohort_caches()
            _after_write(conn)
            ops._notify_segment_updated(cohort["name"], actor=scope.display, entity_type=cohort["entity_type"], slug=cohort["id"])
            flash(f"已保存门店分群「{cohort['name']}」，包含 {cohort['record_count']} 家门店", "success")
            return redirect(f"/cohorts?entity_type=store&cohort_id={quote(cohort['id'])}#cohort-records")
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(f"/cohorts?entity_type=store&cohort_id={quote(cohort_id)}")

    @app.post("/cohorts/create-from-base")
    def cohorts_create_from_base():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        entity_type = (request.form.get("entity_type") or cohorts.ENTITY_PERSON).strip()
        all_filter_keys = tuple(dict.fromkeys([
            *cohorts.PERSON_FILTER_KEYS,
            *cohorts.VEHICLE_FILTER_KEYS,
            *cohorts.STORE_FILTER_KEYS,
        ]))
        raw_filters = {
            k: (request.form.get(k) or "").strip()
            for k in all_filter_keys
            if (request.form.get(k) or "").strip()
        }
        try:
            _assert_filter_rules_in_scope(conn, scope, raw_filters)
        except _ScopeForbidden as exc:
            abort(403, description=str(exc))
        try:
            res = cohorts.create_cohort_from_base_filter(
                conn,
                name=(request.form.get("name") or "").strip(),
                description=(request.form.get("description") or "").strip(),
                entity_type=entity_type,
                filters=raw_filters,
                actor=scope.display,
                actor_role=scope.role,
                owner_regions=list(scope.regions) if scope.is_supervisor else None,
            )
            _clear_cohort_caches()
            cohort = res["cohort"]
            if cohort["entity_type"] == cohorts.ENTITY_STORE:
                _after_write(conn)
            ops._notify_segment_updated(cohort["name"], actor=scope.display, entity_type=cohort["entity_type"], slug=cohort["id"])
            flash(f"已按实体条件筛选新建分群「{cohort['name']}」，当前命中 {cohort['record_count']} 条", "success")
            return redirect(f"/cohorts?entity_type={cohort['entity_type']}&cohort_id={quote(cohort['id'])}#cohort-records")
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        except Exception as exc:  # noqa: BLE001
            flash(f"创建条件筛选分群失败：{exc}", "error")
        return redirect(f"/cohorts?entity_type={quote(entity_type)}")

    @app.post("/cohorts/create")
    def cohorts_create():
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        entity_type = (request.form.get("entity_type") or cohorts.ENTITY_VEHICLE).strip()
        try:
            with tempfile.TemporaryDirectory(prefix="lanxin_groups-cohort-") as td:
                tmp_dir = Path(td)
                custom_fs = request.files.get("custom_file") or request.files.get("file")
                custom_path, custom_name = _save_cohort_upload(custom_fs, tmp_dir, stem="custom")
                rel_fs = request.files.get("relation_file")
                rel_path = None
                if rel_fs and (rel_fs.filename or "").strip():
                    rel_path, _ = _save_cohort_upload(rel_fs, tmp_dir, stem="relation", allowed_exts=(".xlsx",))
                raw_date_col = request.form.get("default_date_column")
                res = cohorts.create_cohort_from_file(
                    conn,
                    name=(request.form.get("name") or "").strip(),
                    description=(request.form.get("description") or "").strip(),
                    custom_path=custom_path,
                    custom_display_name=custom_name,
                    relation_path=rel_path,
                    entity_type=entity_type,
                    sheet_name=(request.form.get("sheet_name") or "").strip() or None,
                    header_row=_parse_optional_int(request.form.get("header_row")),
                    id_column=(request.form.get("id_column") or request.form.get("vin_column") or "").strip() or None,
                    default_date_column=raw_date_col if raw_date_col is not None else None,
                    dedupe_mode=(request.form.get("dedupe_mode") or "vin").strip(),
                    record_key_column=(request.form.get("record_key_column") or "").strip(),
                    actor=scope.display,
                    actor_role=scope.role,
                    allowed_regions=scope.editable_regions_set,
                    owner_regions=list(scope.regions) if scope.is_supervisor else None,
                )
            _clear_cohort_caches()
            cohort = res["cohort"]
            if cohort["entity_type"] == cohorts.ENTITY_STORE:
                _after_write(conn)
            ops._notify_segment_updated(cohort["name"], actor=scope.display, entity_type=cohort["entity_type"], slug=cohort["id"])
            flash(f"已新建分群「{cohort['name']}」，共导入 {cohort['record_count']} 条记录", "success")
            return redirect(f"/cohorts?entity_type={cohort['entity_type']}&cohort_id={quote(cohort['id'])}#cohort-records")
        except cohorts.CohortForbiddenError as exc:
            abort(403, description=str(exc))
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        except Exception as exc:  # noqa: BLE001
            flash(f"创建用户分群失败：{exc}", "error")
        return redirect(f"/cohorts?entity_type={quote(entity_type)}")

    @app.post("/cohorts/<cohort_id>/import")
    def cohorts_import(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_cohort(conn, cohort_id, scope):
            abort(403, description="督导无权导入或覆盖内置及非本区域分群")
        try:
            with tempfile.TemporaryDirectory(prefix="lanxin_groups-cohort-") as td:
                tmp_dir = Path(td)
                custom_fs = (
                    request.files.get("custom_file")
                    or request.files.get("delivery_file")
                    or request.files.get("file")
                )
                custom_path, custom_name = _save_cohort_upload(custom_fs, tmp_dir, stem="import")
                rel_fs = request.files.get("relation_file")
                rel_path = None
                if rel_fs and (rel_fs.filename or "").strip():
                    rel_path, _ = _save_cohort_upload(rel_fs, tmp_dir, stem="relation", allowed_exts=(".xlsx",))
                expand_flag = (request.form.get("expand_template") or "").strip().lower() in ("1", "true", "on", "yes")
                res = cohorts.import_cohort_from_file(
                    conn,
                    cohort_id,
                    custom_path=custom_path,
                    custom_display_name=custom_name,
                    relation_path=rel_path,
                    expand_template=expand_flag,
                    actor=scope.display,
                    actor_role=scope.role,
                    allowed_regions=scope.editable_regions_set,
                )
            _clear_cohort_caches()
            cohort = res["cohort"]
            if cohort["entity_type"] == cohorts.ENTITY_STORE:
                _after_write(conn)
            flash(f"已更新分群「{cohort['name']}」，当前共 {cohort['record_count']} 条记录", "success")
            return redirect(f"/cohorts?entity_type={cohort['entity_type']}&cohort_id={quote(cohort['id'])}#cohort-records")
        except cohorts.CohortForbiddenError as exc:
            abort(403, description=str(exc))
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        except Exception as exc:  # noqa: BLE001
            flash(f"导入失败：{exc}", "error")
        return redirect(f"/cohorts?cohort_id={quote(cohort_id)}")

    @app.post("/cohorts/<cohort_id>/update")
    def cohorts_update(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_cohort(conn, cohort_id, scope):
            abort(403, description="督导无权修改内置或非本区域分群")
        try:
            cohort = cohorts.update_cohort_meta(
                conn,
                cohort_id,
                name=(request.form.get("name") or "").strip(),
                description=(request.form.get("description") or "").strip(),
                actor=scope.display,
                actor_role=scope.role,
            )
            _clear_cohort_caches()
            if cohort["entity_type"] == cohorts.ENTITY_STORE:
                _after_write(conn)
            ops._notify_segment_updated(cohort["name"], actor=scope.display, entity_type=cohort["entity_type"], slug=cohort["id"])
            flash(f"已保存分群「{cohort['name']}」", "success")
            return redirect(f"/cohorts?entity_type={cohort['entity_type']}&cohort_id={quote(cohort_id)}")
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(f"/cohorts?cohort_id={quote(cohort_id)}")

    @app.post("/cohorts/<cohort_id>/delete")
    def cohorts_delete(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            abort(403)
        _verify_csrf()
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_cohort(conn, cohort_id, scope):
            abort(403, description="督导无权删除内置或非本区域分群")
        et_redir = cohorts.ENTITY_PERSON
        try:
            row = conn.execute("SELECT name, entity_type FROM user_cohorts WHERE id = ?", (cohort_id,)).fetchone()
            cname = row["name"] if row else "用户分群"
            if row and row["entity_type"]:
                et_redir = str(row["entity_type"])
            cohorts.delete_cohort(conn, cohort_id, actor=scope.display, actor_role=scope.role)
            _clear_cohort_caches()
            if et_redir == cohorts.ENTITY_STORE:
                _after_write(conn)
            flash(f"已删除分群「{cname}」", "success")
        except (cohorts.CohortValidationError, cohorts.CohortNotFoundError) as exc:
            flash(str(exc), "error")
        return redirect(f"/cohorts?entity_type={quote(et_redir)}")

    @app.post("/cohorts/migrate-nss")
    def cohorts_migrate_nss():
        if not _can_write_global():
            abort(403)
        _verify_csrf()
        conn = get_db()
        _, actor, role = _current_actor()
        overwrite = (request.form.get("overwrite") or "").strip().lower() in ("1", "true", "on", "yes")
        res = cohorts.migrate_nss_data(
            conn,
            actor=actor,
            actor_role=role,
            overwrite_existing=overwrite,
        )
        _clear_cohort_caches()
        if res.get("migrated"):
            if res.get("cohorts", 0) > 0:
                flash(f"已导入历史用户分群 {res['cohorts']} 个（共 {res['records']} 条记录）", "success")
            else:
                flash("历史用户分群均已存在，未发生重复覆盖", "success")
        else:
            flash(str(res.get("reason") or "未检测到可导入的历史分群数据"), "warning")
        return redirect("/cohorts?entity_type=vehicle")

    def _clear_cohort_caches() -> None:
        with _cohort_cache_lock:
            _cohort_records_cache.clear()
            _cohort_detail_cache.clear()

    def _run_owners_sync(
        conn,
        *,
        vehicle_files_xlsx: Path | None = None,
        customer_info_xlsx: Path | None = None,
        relations_xlsx: Path | None = None,
        vehicles_csv: Path | None = None,
        users_csv: Path | None = None,
        reset_from_dms: bool = False,
        actor: str = "system",
        actor_role: str = "",
        audit_action: str = "",
        source_label: str = "DMS",
    ) -> dict[str, Any]:
        has_contacts = bool(
            config.contacts_db_path() or config.contacts_export_path() or config.contacts_url()
        )
        if has_contacts:
            res = engine.full_sync(
                conn,
                vehicle_files_xlsx_path=vehicle_files_xlsx,
                customer_info_xlsx_path=customer_info_xlsx,
                relations_xlsx_path=relations_xlsx,
                vehicles_csv_path=vehicles_csv,
                users_csv_path=users_csv,
                reset_from_dms=reset_from_dms,
                actor=actor,
                actor_role=actor_role,
            )
            v_stats = res["vehicles"]
            summary = res["summary"]
        else:
            v_stats = engine.sync_vehicles(
                conn,
                vehicle_files_xlsx_path=vehicle_files_xlsx,
                customer_info_xlsx_path=customer_info_xlsx,
                relations_xlsx_path=relations_xlsx,
                vehicles_csv_path=vehicles_csv,
                users_csv_path=users_csv,
                reset_from_dms=reset_from_dms,
            )
            summary = engine.sync_mappings_and_groups(conn)
            res = {"contacts": None, "vehicles": v_stats, "summary": summary}

        if audit_action:
            with conn:
                db.log_audit(
                    conn,
                    actor=actor,
                    actor_role=actor_role,
                    action=audit_action,
                    target_type="owners_dms",
                    target_key="owners_dms",
                    summary=(
                        f"同步车主档案（来源：{source_label}）：车主 {summary['owners_total']} 人，"
                        f"车辆 {summary['vehicles_total']} 台（已归属门店 {summary['vehicles_resolved']} 台），"
                        f"VIP {summary['owners_vip']} 人，已关联企微 {summary['owners_ewid_linked']} 人"
                    ),
                    diff={"reset_from_dms": reset_from_dms, "vehicles": v_stats, "summary": summary},
                )
        _clear_cohort_caches()
        return res

    def _pick_valid_xlsx(raw: Any) -> Path | None:
        text = str(raw or "").strip()
        if not text:
            return None
        p = Path(text).expanduser()
        if p.is_file() and p.suffix.lower() == ".xlsx":
            return p
        return None

    def _render_owners_page():
        conn = get_db()
        scope = _current_scope()
        allowed_codes = scope.allowed_store_codes
        owner_type = (request.args.get("owner_type") or "").strip()
        customer_type = (request.args.get("customer_type") or "").strip()
        role = (request.args.get("role") or "").strip()
        ewid = (request.args.get("ewid") or "").strip()
        vip_level = (request.args.get("vip_level") or "").strip()
        region = (request.args.get("region") or "").strip()
        store_code = (request.args.get("store_code") or "").strip()
        series = (request.args.get("series") or "").strip()
        channel = (request.args.get("channel") or "").strip()
        in_group = (request.args.get("in_group") or "all").strip()
        q = (request.args.get("q") or "").strip()
        try:
            page = max(1, int(request.args.get("page") or 1))
        except ValueError:
            page = 1
        size = 50
        stats = ops.owner_stats(conn, allowed_store_codes=allowed_codes)
        entity_overview = ops.entity_overview(conn, allowed_store_codes=allowed_codes)
        active_stores = ops.list_stores(conn, status="active", allowed_store_codes=allowed_codes)
        data = ops.list_owners(
            conn,
            owner_type=owner_type,
            customer_type=customer_type,
            role=role,
            ewid=ewid,
            vip_level=vip_level,
            region=region,
            store_code=store_code,
            series=series,
            channel=channel,
            in_group=in_group,
            q=q,
            page=page,
            size=size,
            allowed_store_codes=allowed_codes,
        )
        total_pages = max(1, (data["total"] + size - 1) // size)
        series_options = list(dict.fromkeys([
            *list(stats.get("by_aftersales_series", {}).keys()),
            *list(stats.get("by_series", {}).keys()),
        ]))
        qs_base = {
            k: v
            for k, v in {
                "owner_type": owner_type,
                "customer_type": customer_type,
                "role": role,
                "ewid": ewid,
                "vip_level": vip_level,
                "region": region,
                "store_code": store_code,
                "series": series,
                "channel": channel,
                "in_group": in_group if in_group != "all" else "",
                "q": q,
            }.items()
            if v
        }
        return render_template(
            "owners.html",
            active_entity="person",
            entity_overview=entity_overview,
            stats=stats,
            data=data,
            active_stores=active_stores,
            series_options=series_options,
            total_pages=total_pages,
            owner_type=owner_type,
            customer_type=customer_type,
            role=role,
            ewid=ewid,
            vip_level=vip_level,
            region=region,
            store_code=store_code,
            series=series,
            channel=channel,
            in_group=in_group,
            q=q,
            qs_base=urlencode(qs_base),
        )

    @app.get("/owners")
    def owners_page():
        return _render_owners_page()

    @app.get("/owners/export.csv")
    @app.get("/api/v1/owners/export.csv")
    def owners_export_csv():
        conn = get_db()
        scope = _current_scope()
        content = ops.export_owners_csv(
            conn,
            owner_type=(request.args.get("owner_type") or "").strip(),
            customer_type=(request.args.get("customer_type") or "").strip(),
            role=(request.args.get("role") or "").strip(),
            ewid=(request.args.get("ewid") or "").strip(),
            vip_level=(request.args.get("vip_level") or "").strip(),
            region=(request.args.get("region") or "").strip(),
            store_code=(request.args.get("store_code") or "").strip(),
            series=(request.args.get("series") or "").strip(),
            channel=(request.args.get("channel") or "").strip(),
            in_group=(request.args.get("in_group") or "all").strip(),
            q=(request.args.get("q") or "").strip(),
            allowed_store_codes=scope.allowed_store_codes,
        )
        fname = f"车主档案明细_{config.now_beijing()[:10].replace('-', '')}.csv"
        resp = Response(content.encode("utf-8"), mimetype="text/csv; charset=utf-8")
        resp.headers["Content-Disposition"] = (
            f"attachment; filename=\"owners.csv\"; filename*=UTF-8''{quote(fname)}"
        )
        return resp

    @app.post("/owners/sync-dms")
    def owners_sync_dms_form():
        abort(403, description="系统已启用自动同步，不支持页面手动同步")

    @app.post("/owners/upload")
    def owners_upload():
        if not _can_write_global():
            abort(403)
        _verify_csrf()
        conn = get_db()
        _, actor, role = _current_actor()
        import_dir = Path(
            os.getenv("GROUPS_IMPORTS_DIR", "").strip()
            or str(Path(app.config["GROUPS_DB_PATH"]).parent / "imports")
        ).expanduser()
        import_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(import_dir, 0o700)
        except OSError:
            pass

        saved = []
        vf_file = request.files.get("vehicle_files_xlsx")
        ci_file = request.files.get("customer_info_xlsx")
        r_file = request.files.get("relations_xlsx")
        v_file = request.files.get("vehicles_csv")
        u_file = request.files.get("users_csv")

        vf_dest = import_dir / "owner_vehicle_files_latest.xlsx"
        ci_dest = import_dir / "owner_customer_info_latest.xlsx"
        r_dest = import_dir / "owner_customer_vehicles_latest.xlsx"
        v_dest = import_dir / "owner_vehicles_latest.csv"
        u_dest = import_dir / "owner_users_latest.csv"

        uploaded_dms = False
        uploaded_legacy = False
        if vf_file and vf_file.filename:
            vf_file.save(str(vf_dest))
            os.chmod(vf_dest, 0o600)
            saved.append("车辆档案表")
            uploaded_dms = True
        if ci_file and ci_file.filename:
            ci_file.save(str(ci_dest))
            os.chmod(ci_dest, 0o600)
            saved.append("客户信息表")
            uploaded_dms = True
        if r_file and r_file.filename:
            r_file.save(str(r_dest))
            os.chmod(r_dest, 0o600)
            saved.append("客户车辆关系表")
            uploaded_dms = True
        if v_file and v_file.filename:
            v_file.save(str(v_dest))
            os.chmod(v_dest, 0o600)
            saved.append("已交车车辆表")
            uploaded_legacy = True
        if u_file and u_file.filename:
            u_file.save(str(u_dest))
            os.chmod(u_dest, 0o600)
            saved.append("车主用户表")
            uploaded_legacy = True
        if not saved:
            flash("请至少选择一份数据文件上传", "error")
            return redirect("/owners")

        try:
            reset_flag = uploaded_dms and not uploaded_legacy
            res = _run_owners_sync(
                conn,
                vehicle_files_xlsx=vf_dest if vf_dest.is_file() else None,
                customer_info_xlsx=ci_dest if ci_dest.is_file() else None,
                relations_xlsx=r_dest if r_dest.is_file() else None,
                vehicles_csv=None if reset_flag else (v_dest if v_dest.is_file() else None),
                users_csv=None if reset_flag else (u_dest if u_dest.is_file() else None),
                reset_from_dms=reset_flag,
                actor=actor,
                actor_role=role,
                audit_action="upload_owner_csv",
                source_label="手动上传",
            )
            _after_write(conn)
            s = res["summary"]
            flash(
                f"已导入 {' / '.join(saved)} 并完成数据更新：车主 {s['owners_total']} 人（已关联企微 {s['owners_ewid_linked']}，VIP {s['owners_vip']}），"
                f"车辆 {s['vehicles_total']} 台",
                "success",
            )
        except Exception as exc:  # noqa: BLE001
            flash(f"导入失败：{exc}", "error")
        return redirect("/owners")

    @app.get("/owners/by-vin/<path:vin>")
    def owner_by_vin_redirect(vin: str):
        conn = get_db()
        scope = _current_scope()
        clean_vin = str(vin or "").strip().upper()
        if scope.is_store and not _vehicle_in_store_scope(conn, clean_vin, scope.allowed_store_codes or set()):
            return _deny_forbidden("无权限查看非本门店车辆与车主信息")
        oid = ops.resolve_primary_owner_for_vin(conn, clean_vin)
        if oid:
            return redirect(f"/owners/{quote(oid, safe='')}", code=302)
        return redirect(f"/vehicles/{quote(clean_vin, safe='')}", code=302)

    @app.get("/owners/<path:owner_id>")
    def owner_detail_page(owner_id: str):
        conn = get_db()
        scope = _current_scope()
        clean_oid = str(owner_id or "").strip()
        if scope.is_store and not _owner_in_store_scope(conn, clean_oid, scope.allowed_store_codes or set()):
            return _deny_forbidden("无权限查看非本门店车主档案")
        try:
            detail = ops.get_owner_detail(conn, clean_oid, wechat_base_url=_wechat_base_url())
            vins = [str(v.get("vin") or "") for v in (detail.get("vehicles") or []) if v.get("vin")]
            memberships = cohorts.get_entity_cohort_memberships(conn, owner_id=detail["owner_id"], vins=vins)
            return render_template(
                "owner_detail.html",
                found_in_base=True,
                owner=detail,
                cohort_memberships=memberships,
            )
        except ops.NotFoundError:
            return render_template(
                "owner_detail.html",
                found_in_base=False,
                owner={"owner_id": clean_oid},
                cohort_memberships=[],
            )

    def _render_vehicles_page():
        conn = get_db()
        scope = _current_scope()
        allowed_codes = scope.allowed_store_codes
        region = (request.args.get("region") or "").strip()
        store_code = (request.args.get("store_code") or "").strip()
        series = (request.args.get("series") or "").strip()
        model = (request.args.get("model") or "").strip()
        data_type = (request.args.get("data_type") or "").strip()
        vip_level = (request.args.get("vip_level") or "").strip()
        delivered = (request.args.get("delivered") or "").strip()
        in_group = (request.args.get("in_group") or "all").strip()
        q = (request.args.get("q") or "").strip()
        try:
            page = max(1, int(request.args.get("page") or 1))
        except ValueError:
            page = 1
        size = 50
        stats = ops.vehicle_stats(conn, allowed_store_codes=allowed_codes)
        entity_overview = ops.entity_overview(conn, allowed_store_codes=allowed_codes)
        active_stores = ops.list_stores(conn, status="active", allowed_store_codes=allowed_codes)
        data = ops.list_vehicles(
            conn,
            region=region,
            store_code=store_code,
            series=series,
            model=model,
            data_type=data_type,
            vip_level=vip_level,
            delivered=delivered,
            in_group=in_group,
            q=q,
            page=page,
            size=size,
            allowed_store_codes=allowed_codes,
        )
        total_pages = max(1, (data["total"] + size - 1) // size)
        series_options = list(dict.fromkeys([
            *list(stats.get("by_aftersales_series", {}).keys()),
            *list(stats.get("by_series", {}).keys()),
        ]))
        data_type_options = [k for k in stats.get("by_data_type", {}).keys() if k and k != "未标注"]
        qs_base = {
            k: v
            for k, v in {
                "region": region,
                "store_code": store_code,
                "series": series,
                "model": model,
                "data_type": data_type,
                "vip_level": vip_level,
                "delivered": delivered,
                "in_group": in_group if in_group != "all" else "",
                "q": q,
            }.items()
            if v
        }
        return render_template(
            "vehicles.html",
            active_entity="vehicle",
            entity_overview=entity_overview,
            stats=stats,
            data=data,
            active_stores=active_stores,
            series_options=series_options,
            data_type_options=data_type_options,
            total_pages=total_pages,
            region=region,
            store_code=store_code,
            series=series,
            model=model,
            data_type=data_type,
            vip_level=vip_level,
            delivered=delivered,
            in_group=in_group,
            q=q,
            qs_base=urlencode(qs_base),
        )

    @app.get("/vehicles")
    def vehicles_page():
        return _render_vehicles_page()

    @app.get("/vehicles/export.csv")
    @app.get("/api/v1/vehicles/export.csv")
    def vehicles_export_csv():
        conn = get_db()
        scope = _current_scope()
        content = ops.export_vehicles_csv(
            conn,
            region=(request.args.get("region") or "").strip(),
            store_code=(request.args.get("store_code") or "").strip(),
            series=(request.args.get("series") or "").strip(),
            model=(request.args.get("model") or "").strip(),
            data_type=(request.args.get("data_type") or "").strip(),
            vip_level=(request.args.get("vip_level") or "").strip(),
            delivered=(request.args.get("delivered") or "").strip(),
            in_group=(request.args.get("in_group") or "all").strip(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            allowed_store_codes=scope.allowed_store_codes,
        )
        fname = f"车辆档案明细_{config.now_beijing()[:10].replace('-', '')}.csv"
        resp = Response(content.encode("utf-8"), mimetype="text/csv; charset=utf-8")
        resp.headers["Content-Disposition"] = (
            f"attachment; filename=\"vehicles.csv\"; filename*=UTF-8''{quote(fname)}"
        )
        return resp

    @app.get("/vehicles/<path:vin>")
    def vehicle_detail_page(vin: str):
        conn = get_db()
        scope = _current_scope()
        if scope.is_store and not _vehicle_in_store_scope(conn, vin, scope.allowed_store_codes or set()):
            return _deny_forbidden("无权限查看非本门店车辆档案")
        detail = ops.get_vehicle_detail(conn, vin, wechat_base_url=_wechat_base_url())
        memberships = (
            cohorts.get_entity_cohort_memberships(conn, vins=[detail["vin"]])
            if detail.get("found_in_base") and detail.get("vin")
            else []
        )
        return render_template(
            "vehicle_detail.html",
            found_in_base=bool(detail.get("found_in_base")),
            vehicle=detail,
            cohort_memberships=memberships,
        )

    @app.post("/sync")
    def trigger_sync():
        abort(403, description="系统已启用自动同步，不支持页面手动同步")

    @app.get("/audit")
    def audit_page():
        conn = get_db()
        rows = ops.list_audit(conn, limit=150)
        return render_template("audit.html", rows=rows)

    # ---------------------------------------------------------------- REST API v1
    @app.get("/api/v1/export")
    def api_export():
        conn = get_db()
        scope = _current_scope()
        payload = export.build_export_payload(conn)
        if scope.is_store:
            allowed = scope.allowed_store_codes or set()
            payload["stores"] = [s for s in payload["stores"] if str(s.get("code") or "").upper() in allowed]
            payload["store_count"] = len(payload["stores"])
            payload["store_mappings"] = {
                k: v for k, v in payload["store_mappings"].items() if str(v.get("target_code") or "").upper() in allowed
            }
            payload["group_assignments"] = {
                k: v for k, v in payload["group_assignments"].items() if str(v.get("target_code") or "").upper() in allowed
            }
            for seg in payload["segments"]:
                seg["store_codes"] = [c for c in seg.get("store_codes") or [] if str(c).upper() in allowed]
                seg["store_count"] = len(seg["store_codes"])
        elif scope.is_user:
            payload["group_assignments"] = {}
        return jsonify(payload)

    @app.get("/api/v1/stores")
    def api_stores():
        conn = get_db()
        scope = _current_scope()
        rows = ops.list_stores(
            conn,
            region=(request.args.get("region") or "").strip(),
            segment=(request.args.get("segment") or "").strip(),
            store_type=(request.args.get("store_type") or "").strip(),
            store_func=(request.args.get("store_func") or "").strip(),
            supervisor_name=(request.args.get("supervisor_name") or "").strip(),
            tech_region=(request.args.get("tech_region") or "").strip(),
            province=(request.args.get("province") or "").strip(),
            city=(request.args.get("city") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            status=(request.args.get("status") or "active").strip(),
            allowed_store_codes=scope.allowed_store_codes,
        )
        return jsonify({
            "count": len(rows),
            "stores": rows,
            "stats": ops.store_stats(conn, allowed_store_codes=scope.allowed_store_codes),
        })

    @app.get("/api/v1/stores/<path:store_code>")
    def api_store_detail(store_code: str):
        conn = get_db()
        scope = _current_scope()
        if scope.is_store and not scope.can_read_store_code(conn, store_code):
            return jsonify({"error": "无权限查看非本门店档案"}), 403
        detail = ops.get_store_detail(
            conn,
            store_code,
            wechat_base_url=_wechat_base_url(),
            host_header=_req_host_header(),
        )
        if scope.is_user:
            detail["vehicles_preview"] = []
            detail["owners_preview"] = []
            detail["linked_groups"] = []
        return jsonify({
            "ok": True,
            "found_in_base": bool(detail.get("found_in_base")),
            "store": detail,
        })

    @app.get("/api/v1/mappings")
    def api_mappings():
        conn = get_db()
        scope = _current_scope()
        rows = ops.list_mappings(
            conn,
            status=(request.args.get("status") or "").strip(),
            region=(request.args.get("region") or "").strip(),
            source=(request.args.get("source") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            allowed_store_codes=scope.allowed_store_codes,
        )
        return jsonify({"count": len(rows), "mappings": rows})

    @app.post("/api/v1/mappings")
    def api_mappings_set():
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        raw_name = str(body.get("raw_name") or "")
        status = str(body.get("status") or "mapped")
        target_code = body.get("target_code")
        try:
            _assert_mapping_write_allowed(conn, scope, raw_name=raw_name, target_code=target_code, status=status)
        except _ScopeForbidden as exc:
            return jsonify({"error": str(exc)}), 403
        try:
            rec = ops.set_store_mapping(
                conn,
                raw_name=raw_name,
                target_code=target_code,
                status=status,
                note=str(body.get("note") or ""),
                actor=scope.display,
                actor_role=scope.role,
            )
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "mapping": rec})
        except (ops.ValidationError, ops.NotFoundError) as exc:
            return jsonify({"error": str(exc)}), 400

    @app.get("/api/v1/groups")
    def api_groups():
        conn = get_db()
        scope = _current_scope()
        try:
            page = max(1, int(request.args.get("page") or 1))
            size = max(1, min(200, int(request.args.get("size") or 50)))
        except ValueError:
            page, size = 1, 50
        data = ops.list_groups(
            conn,
            status=(request.args.get("status") or "").strip(),
            region=(request.args.get("region") or "").strip(),
            store_code=(request.args.get("store_code") or "").strip(),
            raw_store=(request.args.get("raw_store") or "").strip(),
            method=(request.args.get("method") or "").strip(),
            robot=(request.args.get("robot") or "all").strip(),
            q=(request.args.get("q") or "").strip(),
            page=page,
            size=size,
            allowed_store_codes=scope.allowed_store_codes,
        )
        data["summary"] = engine.summarize(conn)
        data["stores"] = ops.list_stores(conn, status="active", allowed_store_codes=scope.allowed_store_codes)
        data["regions"] = list(config.STANDARD_REGIONS)
        return jsonify(data)

    @app.post("/api/v1/groups/<room_id>/assign")
    def api_group_assign(room_id: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        actor, role = _resolve_api_actor(body)
        status = str(body.get("status") or "assigned").strip()
        target_code = str(body.get("target_code") or "").strip()
        if target_code == "__non_store__":
            status = "non_store"
            target_code = ""
        elif target_code and status == "pending":
            status = "assigned"
        try:
            _assert_group_assign_allowed(conn, scope, room_ids=[room_id], target_code=target_code or None, status=status)
        except _ScopeForbidden as exc:
            return jsonify({"error": str(exc)}), 403
        try:
            rec = ops.assign_group(
                conn,
                room_id=room_id,
                target_code=target_code or None,
                status=status,
                note=str(body.get("note") or ""),
                actor=actor,
                actor_role=role,
            )
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "group": rec})
        except ops.NotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except ops.ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/v1/groups/batch-assign")
    def api_groups_batch_assign():
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        actor, role = _resolve_api_actor(body)
        room_ids = body.get("room_ids") or []
        if not isinstance(room_ids, list):
            return jsonify({"error": "room_ids 必须为数组"}), 400
        status = str(body.get("status") or "assigned").strip()
        target_code = str(body.get("target_code") or "").strip()
        if target_code == "__non_store__":
            status = "non_store"
            target_code = ""
        elif target_code and status == "pending":
            status = "assigned"
        try:
            _assert_group_assign_allowed(conn, scope, room_ids=room_ids, target_code=target_code or None, status=status)
        except _ScopeForbidden as exc:
            return jsonify({"error": str(exc)}), 403
        try:
            cnt = ops.batch_assign_groups(
                conn,
                room_ids=room_ids,
                target_code=target_code or None,
                status=status,
                note=str(body.get("note") or ""),
                actor=actor,
                actor_role=role,
            )
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "updated": cnt})
        except (ops.ValidationError, ops.NotFoundError) as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/v1/groups/import-order-links")
    def api_groups_import_order_links():
        if not _can_write_global():
            return jsonify({"error": "无权限"}), 403
        upload = request.files.get("file")
        if upload is None or not (upload.filename or "").strip():
            return jsonify({"error": "请选择需要导入的 Excel 或 CSV 文件"}), 400
        orig_name = Path(upload.filename).name
        suffix = Path(orig_name).suffix.lower()
        if suffix not in (".xlsx", ".xlsm", ".csv"):
            return jsonify({"error": "仅支持上传 Excel（.xlsx）或 CSV（.csv）文件"}), 400
        conn = get_db()
        actor, role = _resolve_api_actor(
            {
                "actor": request.form.get("actor") or "",
                "actor_role": request.form.get("actor_role") or "",
            }
        )
        import_dir = Path(
            os.getenv("GROUPS_IMPORTS_DIR", "").strip()
            or str(Path(app.config["GROUPS_DB_PATH"]).parent / "imports")
        ).expanduser()
        import_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix="order_group_links_", suffix=suffix, dir=str(import_dir))
        os.close(fd)
        try:
            upload.save(tmp_path)
            os.chmod(tmp_path, 0o600)
            result = engine.import_order_group_links(
                conn,
                tmp_path,
                source_name=orig_name,
                actor=actor,
                actor_role=role,
            )
            _after_write(conn)
            return jsonify({"ok": True, "result": result})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"导入失败：{exc}"}), 500
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    @app.get("/api/v1/owners")
    def api_owners():
        conn = get_db()
        scope = _current_scope()
        try:
            page = max(1, int(request.args.get("page") or 1))
            size = max(1, min(200, int(request.args.get("size") or 50)))
        except ValueError:
            page, size = 1, 50
        data = ops.list_owners(
            conn,
            owner_type=(request.args.get("owner_type") or "").strip(),
            customer_type=(request.args.get("customer_type") or "").strip(),
            role=(request.args.get("role") or "").strip(),
            ewid=(request.args.get("ewid") or "").strip(),
            vip_level=(request.args.get("vip_level") or "").strip(),
            region=(request.args.get("region") or "").strip(),
            store_code=(request.args.get("store_code") or "").strip(),
            series=(request.args.get("series") or "").strip(),
            channel=(request.args.get("channel") or "").strip(),
            in_group=(request.args.get("in_group") or "all").strip(),
            q=(request.args.get("q") or "").strip(),
            page=page,
            size=size,
            allowed_store_codes=scope.allowed_store_codes,
        )
        data["stats"] = ops.owner_stats(conn, allowed_store_codes=scope.allowed_store_codes)
        return jsonify(data)

    @app.get("/api/v1/owners/<owner_id>")
    def api_owner_detail(owner_id: str):
        conn = get_db()
        scope = _current_scope()
        if scope.is_store and not _owner_in_store_scope(conn, owner_id, scope.allowed_store_codes or set()):
            return jsonify({"error": "无权限查看非本门店车主档案"}), 403
        try:
            detail = ops.get_owner_detail(conn, owner_id)
            return jsonify({"ok": True, "owner": detail})
        except ops.NotFoundError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.get("/api/v1/vehicles")
    def api_vehicles():
        conn = get_db()
        scope = _current_scope()
        try:
            page = max(1, int(request.args.get("page") or 1))
            size = max(1, min(200, int(request.args.get("size") or 50)))
        except ValueError:
            page, size = 1, 50
        data = ops.list_vehicles(
            conn,
            region=(request.args.get("region") or "").strip(),
            store_code=(request.args.get("store_code") or "").strip(),
            series=(request.args.get("series") or "").strip(),
            model=(request.args.get("model") or "").strip(),
            data_type=(request.args.get("data_type") or "").strip(),
            vip_level=(request.args.get("vip_level") or "").strip(),
            delivered=(request.args.get("delivered") or "").strip(),
            in_group=(request.args.get("in_group") or "all").strip(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            page=page,
            size=size,
            allowed_store_codes=scope.allowed_store_codes,
        )
        data["stats"] = ops.vehicle_stats(conn, allowed_store_codes=scope.allowed_store_codes)
        return jsonify(data)

    @app.get("/api/v1/vehicles/<path:vin>")
    def api_vehicle_detail(vin: str):
        conn = get_db()
        scope = _current_scope()
        if scope.is_store and not _vehicle_in_store_scope(conn, vin, scope.allowed_store_codes or set()):
            return jsonify({"error": "无权限查看非本门店车辆档案"}), 403
        detail = ops.get_vehicle_detail(conn, vin)
        return jsonify({
            "ok": True,
            "found_in_base": bool(detail.get("found_in_base")),
            "vehicle": detail,
        })

    @app.post("/api/v1/owners/sync-from-dms")
    def api_owners_sync_from_dms():
        if not _can_write_global():
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        actor, role = _resolve_api_actor(body)
        source = str(body.get("source") or "dms").strip() or "dms"
        reset_flag = True if body.get("reset") is None else bool(body.get("reset"))
        files_in = body.get("files") if isinstance(body.get("files"), dict) else {}

        vf_p = _pick_valid_xlsx(
            files_in.get("vehicle_files")
            or files_in.get("owner_vehicle_files")
            or files_in.get("vehicle_files_xlsx")
        )
        ci_p = _pick_valid_xlsx(
            files_in.get("customer_info")
            or files_in.get("owner_customer_info")
            or files_in.get("customer_info_xlsx")
        )
        rel_p = _pick_valid_xlsx(
            files_in.get("customer_vehicles")
            or files_in.get("owner_customer_vehicles")
            or files_in.get("customer_vehicle_relations")
            or files_in.get("relations_xlsx")
        )
        if not (vf_p and ci_p and rel_p):
            discovered = config.owner_csv_paths(force_http=bool(body.get("force_http")))
            vf_p = vf_p or discovered.get("vehicle_files_xlsx")
            ci_p = ci_p or discovered.get("customer_info_xlsx")
            rel_p = rel_p or discovered.get("relations_xlsx")

        if not any(p and p.is_file() for p in (vf_p, ci_p, rel_p)):
            return jsonify({"ok": False, "error": "未找到可用的 DMS 车主档案工作簿"}), 400

        try:
            res = _run_owners_sync(
                conn,
                vehicle_files_xlsx=vf_p,
                customer_info_xlsx=ci_p,
                relations_xlsx=rel_p,
                reset_from_dms=reset_flag,
                actor=actor,
                actor_role=role,
                audit_action="sync_owners_dms",
                source_label=source,
            )
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({
                "ok": True,
                "source": source,
                "reset": reset_flag,
                "files_used": {
                    "vehicle_files": bool(vf_p and vf_p.is_file()),
                    "customer_info": bool(ci_p and ci_p.is_file()),
                    "customer_vehicles": bool(rel_p and rel_p.is_file()),
                },
                "vehicles": res["vehicles"],
                "summary": res["summary"],
                "owner_stats": ops.owner_stats(conn),
            })
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"同步失败：{exc}"}), 500

    @app.get("/api/v1/segments")
    def api_segments():
        conn = get_db()
        scope = _current_scope()
        segs = ops.list_segments(conn)
        if scope.is_store:
            allowed = scope.allowed_store_codes or set()
            for seg in segs:
                seg["stores"] = [s for s in seg.get("stores") or [] if str(s.get("code") or "").upper() in allowed]
                seg["store_codes"] = [s["code"] for s in seg["stores"]]
                seg["store_count"] = len(seg["stores"])
        return jsonify({"count": len(segs), "segments": segs})

    @app.post("/api/v1/segments")
    def api_segments_create():
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        store_codes = body.get("store_codes") or []
        try:
            _assert_store_codes_in_scope(conn, scope, store_codes)
        except _ScopeForbidden as exc:
            return jsonify({"error": str(exc)}), 403
        try:
            seg = ops.create_segment(
                conn,
                slug=str(body.get("slug") or ""),
                name=str(body.get("name") or ""),
                description=str(body.get("description") or ""),
                color=str(body.get("color") or "blue"),
                store_codes=store_codes,
                actor=scope.display,
                actor_role=scope.role,
                owner_regions=list(scope.regions) if scope.is_supervisor else None,
            )
            _clear_cohort_caches()
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "segment": seg}), 201
        except ops.ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.put("/api/v1/segments/<slug>")
    def api_segments_update(slug: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        if scope.is_supervisor:
            if not _can_supervisor_manage_segment(conn, slug, scope):
                return jsonify({"error": "督导无权修改内置或非本区域门店分群"}), 403
            if "store_codes" in body and body.get("store_codes") is not None:
                try:
                    _assert_store_codes_in_scope(conn, scope, body.get("store_codes"))
                except _ScopeForbidden as exc:
                    return jsonify({"error": str(exc)}), 403
        try:
            seg = ops.update_segment(
                conn,
                slug=slug,
                name=body.get("name"),
                description=body.get("description"),
                color=body.get("color"),
                store_codes=body.get("store_codes"),
                actor=scope.display,
                actor_role=scope.role,
            )
            _clear_cohort_caches()
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "segment": seg})
        except ops.NotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except ops.ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.delete("/api/v1/segments/<slug>")
    def api_segments_delete(slug: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_segment(conn, slug, scope):
            return jsonify({"error": "督导无权删除内置或非本区域门店分群"}), 403
        try:
            ops.delete_segment(conn, slug=slug, actor=scope.display, actor_role=scope.role)
            _clear_cohort_caches()
            export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True})
        except ops.NotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except ops.ValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/v1/resolve")
    def api_resolve():
        conn = get_db()
        body = request.get_json(silent=True) or {}
        return jsonify(
            ops.resolve_batch(
                conn,
                raw_stores=body.get("raw_stores") or [],
                room_ids=body.get("room_ids") or [],
            )
        )

    @app.post("/api/v1/sync")
    def api_sync():
        if not _can_write_global():
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        _, actor, role = _current_actor()
        res = engine.full_sync(conn, actor=actor, actor_role=role)
        export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
        return jsonify({"ok": True, **res})

    # ---------------------------------------------------------------- User Cohorts REST API v1
    @app.get("/api/v1/user-cohorts")
    def api_user_cohorts_list():
        conn = get_db()
        scope = _current_scope()
        et_filter = (request.args.get("entity_type") or "").strip()
        try:
            all_items = cohorts.list_cohorts(conn)
            summary = cohorts.get_entities_summary(conn, all_items)
            if et_filter:
                norm_et = cohorts.normalize_entity_type(et_filter, strict=True)
                items = [c for c in all_items if c["entity_type"] == norm_et]
            else:
                norm_et = ""
                items = all_items
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        if scope.is_store:
            allowed = scope.allowed_store_codes or set()
            for item in items:
                if item.get("entity_type") == cohorts.ENTITY_STORE and isinstance(item.get("store_codes"), list):
                    item["store_codes"] = [c for c in item["store_codes"] if str(c).upper() in allowed]
                    item["record_count"] = len(item["store_codes"])
        return _compact_json_response({
            "ok": True,
            "count": len(items),
            "entity_type": norm_et,
            "manage_url": cohorts.MANAGE_URL,
            "entities_summary": summary,
            "cohorts": items,
        })

    @app.get("/api/v1/user-cohorts/<cohort_id>")
    def api_user_cohort_detail(cohort_id: str):
        conn = get_db()
        scope = _current_scope()
        accept_gzip = "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
        use_cache = not scope.is_store and not scope.is_user
        if use_cache:
            ver_key = cohorts.get_cohort_version_key(conn, cohort_id)
            if ver_key is not None:
                with _cohort_cache_lock:
                    cached = _cohort_detail_cache.get(cohort_id)
                if cached is not None and cached[0] == ver_key:
                    _, raw_bytes, gz_bytes = cached
                    if accept_gzip:
                        return Response(
                            gz_bytes,
                            status=200,
                            mimetype="application/json; charset=utf-8",
                            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                        )
                    return Response(
                        raw_bytes,
                        status=200,
                        mimetype="application/json; charset=utf-8",
                        headers={"Vary": "Accept-Encoding"},
                    )
        try:
            detail = cohorts.get_cohort_detail(conn, cohort_id)
            if scope.is_user and detail.get("entity_type") in (cohorts.ENTITY_PERSON, cohorts.ENTITY_VEHICLE):
                return jsonify({"error": "当前角色仅支持查看汇总信息，无权查看单客或单车分群详情"}), 403
            if scope.is_store:
                allowed = scope.allowed_store_codes or set()
                if detail.get("entity_type") == cohorts.ENTITY_STORE and isinstance(detail.get("store_codes"), list):
                    detail["store_codes"] = [c for c in detail["store_codes"] if str(c).upper() in allowed]
                    detail["record_count"] = len(detail["store_codes"])
            payload = {"ok": True, "cohort": detail}
            raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            gz_bytes = gzip.compress(raw_bytes, compresslevel=4) if (accept_gzip or use_cache) else b""
            if use_cache:
                ver_key = cohorts.get_cohort_version_key(conn, cohort_id)
                if ver_key is not None:
                    with _cohort_cache_lock:
                        if len(_cohort_detail_cache) >= 20 and cohort_id not in _cohort_detail_cache:
                            _cohort_detail_cache.pop(next(iter(_cohort_detail_cache)))
                        _cohort_detail_cache[cohort_id] = (ver_key, raw_bytes, gz_bytes)
            if accept_gzip:
                return Response(
                    gz_bytes,
                    status=200,
                    mimetype="application/json; charset=utf-8",
                    headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                )
            return Response(
                raw_bytes,
                status=200,
                mimetype="application/json; charset=utf-8",
                headers={"Vary": "Accept-Encoding"},
            )
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.get("/api/v1/user-cohorts/<cohort_id>/records")
    def api_user_cohort_records(cohort_id: str):
        conn = get_db()
        scope = _current_scope()
        try:
            limit = int(request.args.get("limit") or 0)
            offset = int(request.args.get("offset") or 0)
        except ValueError:
            limit, offset = 0, 0
        region = (request.args.get("region") or "").strip()
        store_code = (request.args.get("store_code") or "").strip()
        q = (request.args.get("q") or "").strip()
        accept_gzip = "gzip" in (request.headers.get("Accept-Encoding") or "").lower()
        host_hdr = _req_host_header()
        cache_key = f"{cohort_id}@{host_hdr}"

        is_full_unfiltered = (
            not scope.is_store
            and not scope.is_user
            and not region
            and not store_code
            and not q
            and limit <= 0
            and offset <= 0
        )
        if is_full_unfiltered:
            ver_key = cohorts.get_cohort_version_key(conn, cohort_id)
            if ver_key is not None:
                with _cohort_cache_lock:
                    cached = _cohort_records_cache.get(cache_key)
                if cached is not None and cached[0] == ver_key:
                    _, raw_bytes, gz_bytes = cached
                    if accept_gzip:
                        return Response(
                            gz_bytes,
                            status=200,
                            mimetype="application/json; charset=utf-8",
                            headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                        )
                    return Response(
                        raw_bytes,
                        status=200,
                        mimetype="application/json; charset=utf-8",
                        headers={"Vary": "Accept-Encoding"},
                    )
        try:
            if scope.is_store:
                data = cohorts.get_cohort_records(
                    conn,
                    cohort_id,
                    region=region,
                    store_code=store_code,
                    q=q,
                    limit=0,
                    offset=0,
                    host_header=host_hdr,
                )
                scoped = _filter_records_for_store_scope(data["records"], scope.allowed_store_codes or set())
                off = max(0, offset)
                lim = max(0, limit)
                sliced = scoped[off: off + lim] if lim > 0 else scoped[off:]
                data = {**data, "total": len(scoped), "count": len(sliced), "offset": off, "limit": lim, "records": sliced}
            else:
                data = cohorts.get_cohort_records(
                    conn,
                    cohort_id,
                    region=region,
                    store_code=store_code,
                    q=q,
                    limit=limit,
                    offset=offset,
                    host_header=host_hdr,
                )
                if scope.is_user and data.get("entity_type") in (cohorts.ENTITY_PERSON, cohorts.ENTITY_VEHICLE):
                    return jsonify({"error": "当前角色仅支持查看汇总信息，无权查看单客或单车分群明细记录"}), 403
            payload = {"ok": True, **data}
            raw_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            gz_bytes = gzip.compress(raw_bytes, compresslevel=4) if (accept_gzip or is_full_unfiltered) else b""
            if is_full_unfiltered:
                ver_key = cohorts.get_cohort_version_key(conn, cohort_id)
                if ver_key is not None:
                    with _cohort_cache_lock:
                        if len(_cohort_records_cache) >= 16 and cache_key not in _cohort_records_cache:
                            _cohort_records_cache.pop(next(iter(_cohort_records_cache)))
                        _cohort_records_cache[cache_key] = (ver_key, raw_bytes, gz_bytes)
            if accept_gzip:
                return Response(
                    gz_bytes,
                    status=200,
                    mimetype="application/json; charset=utf-8",
                    headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                )
            return Response(
                raw_bytes,
                status=200,
                mimetype="application/json; charset=utf-8",
                headers={"Vary": "Accept-Encoding"},
            )
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404

    @app.get("/api/v1/user-cohorts/<cohort_id>/template.xlsx")
    def api_user_cohort_template(cohort_id: str):
        conn = get_db()
        try:
            content, filename = cohorts.export_template_xlsx(conn, cohort_id)
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        resp = Response(
            content,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp.headers["Content-Disposition"] = (
            f"attachment; filename=\"template.xlsx\"; filename*=UTF-8''{quote(filename)}"
        )
        return resp

    @app.post("/api/v1/user-cohorts/preview-filter")
    def api_user_cohort_preview_filter():
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        flt = body.get("filters") if isinstance(body.get("filters"), dict) else body
        try:
            _assert_filter_rules_in_scope(conn, scope, flt)
        except _ScopeForbidden as exc:
            return jsonify({"error": str(exc)}), 403
        try:
            preview = cohorts.preview_base_filter(
                conn,
                entity_type=str(body.get("entity_type") or cohorts.ENTITY_PERSON),
                filters=flt,
                sample_limit=int(body.get("sample_limit") or 8),
                host_header=_req_host_header(),
            )
            return jsonify({"ok": True, "preview": preview})
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/v1/user-cohorts/inspect")
    def api_user_cohort_inspect():
        if not _can_edit():
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        try:
            with tempfile.TemporaryDirectory(prefix="lanxin_groups-inspect-") as td:
                tmp_dir = Path(td)
                custom_fs = request.files.get("custom_file") or request.files.get("file")
                custom_path, _ = _save_cohort_upload(custom_fs, tmp_dir, stem="inspect")
                rel_fs = request.files.get("relation_file")
                rel_path = None
                if rel_fs and (rel_fs.filename or "").strip():
                    rel_path, _ = _save_cohort_upload(rel_fs, tmp_dir, stem="relation", allowed_exts=(".xlsx",))
                raw_date_col = request.form.get("default_date_column")
                info = cohorts.inspect_upload(
                    conn,
                    custom_path=custom_path,
                    relation_path=rel_path,
                    entity_type=(request.form.get("entity_type") or cohorts.ENTITY_VEHICLE).strip(),
                    sheet_name=(request.form.get("sheet_name") or "").strip() or None,
                    header_row=_parse_optional_int(request.form.get("header_row")),
                    id_column=(request.form.get("id_column") or request.form.get("vin_column") or "").strip() or None,
                    default_date_column=raw_date_col if raw_date_col is not None else None,
                    dedupe_mode=(request.form.get("dedupe_mode") or "vin").strip(),
                    record_key_column=(request.form.get("record_key_column") or "").strip() or None,
                )
            return jsonify({"ok": True, "inspect": info})
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"解析文件失败：{exc}"}), 400

    @app.post("/api/v1/user-cohorts")
    def api_user_cohorts_create():
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        try:
            if request.files:
                with tempfile.TemporaryDirectory(prefix="lanxin_groups-cohort-") as td:
                    tmp_dir = Path(td)
                    custom_fs = request.files.get("custom_file") or request.files.get("file")
                    custom_path, custom_name = _save_cohort_upload(custom_fs, tmp_dir, stem="custom")
                    rel_fs = request.files.get("relation_file")
                    rel_path = None
                    if rel_fs and (rel_fs.filename or "").strip():
                        rel_path, _ = _save_cohort_upload(rel_fs, tmp_dir, stem="relation", allowed_exts=(".xlsx",))
                    raw_date_col = request.form.get("default_date_column")
                    res = cohorts.create_cohort_from_file(
                        conn,
                        name=(request.form.get("name") or "").strip(),
                        description=(request.form.get("description") or "").strip(),
                        custom_path=custom_path,
                        custom_display_name=custom_name,
                        relation_path=rel_path,
                        entity_type=(request.form.get("entity_type") or cohorts.ENTITY_VEHICLE).strip(),
                        sheet_name=(request.form.get("sheet_name") or "").strip() or None,
                        header_row=_parse_optional_int(request.form.get("header_row")),
                        id_column=(request.form.get("id_column") or request.form.get("vin_column") or "").strip() or None,
                        default_date_column=raw_date_col if raw_date_col is not None else None,
                        dedupe_mode=(request.form.get("dedupe_mode") or "vin").strip(),
                        record_key_column=(request.form.get("record_key_column") or "").strip(),
                        actor=scope.display,
                        actor_role=scope.role,
                        allowed_regions=scope.editable_regions_set,
                        owner_regions=list(scope.regions) if scope.is_supervisor else None,
                    )
                _clear_cohort_caches()
                if res.get("cohort", {}).get("entity_type") == cohorts.ENTITY_STORE:
                    export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
                return jsonify({"ok": True, **res}), 201

            body = request.get_json(silent=True) or {}
            name_val = str(body.get("name") or "").strip()
            if not name_val:
                return jsonify({"error": "请填写用户分群名称"}), 400
            mode_val = str(body.get("cohort_mode") or "").strip().lower()
            et_val = str(body.get("entity_type") or cohorts.ENTITY_VEHICLE).strip()
            if mode_val == "manual" or (cohorts.normalize_entity_type(et_val) == cohorts.ENTITY_STORE and isinstance(body.get("store_codes"), list)):
                store_codes = body.get("store_codes") or []
                _assert_store_codes_in_scope(conn, scope, store_codes)
                res = cohorts.create_manual_store_cohort(
                    conn,
                    name=name_val,
                    description=str(body.get("description") or ""),
                    color=str(body.get("color") or "blue"),
                    store_codes=store_codes,
                    slug=str(body.get("slug") or body.get("id") or ""),
                    actor=scope.display,
                    actor_role=scope.role,
                    owner_regions=list(scope.regions) if scope.is_supervisor else None,
                )
                _clear_cohort_caches()
                export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
                return jsonify({"ok": True, **res}), 201
            if mode_val == "filter" or (isinstance(body.get("filters"), dict) and "records" not in body and "vehicles" not in body):
                flt = body.get("filters") if isinstance(body.get("filters"), dict) else {}
                _assert_filter_rules_in_scope(conn, scope, flt)
                res = cohorts.create_cohort_from_base_filter(
                    conn,
                    name=name_val,
                    description=str(body.get("description") or ""),
                    entity_type=et_val,
                    filters=flt,
                    actor=scope.display,
                    actor_role=scope.role,
                    owner_regions=list(scope.regions) if scope.is_supervisor else None,
                )
                _clear_cohort_caches()
                if res.get("cohort", {}).get("entity_type") == cohorts.ENTITY_STORE:
                    export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
                return jsonify({"ok": True, **res}), 201

            cid = str(body.get("id") or "").strip() or cohorts._generate_cohort_id(name_val)
            recs = body.get("records") if isinstance(body.get("records"), list) else (body.get("vehicles") or [])
            headers = body.get("delivery_headers") or body.get("custom_headers")
            res = cohorts.import_cohort_from_records(
                conn,
                cid,
                records=recs,
                entity_type=et_val,
                delivery_headers=headers if isinstance(headers, list) else None,
                template_override=body.get("template") if isinstance(body.get("template"), dict) else None,
                source_name=str(body.get("source") or ""),
                relation_source=str(body.get("relation_source") or ""),
                name=name_val,
                description=str(body.get("description") or ""),
                create_if_missing=True,
                actor=scope.display,
                actor_role=scope.role,
                allowed_regions=scope.editable_regions_set,
                owner_regions=list(scope.regions) if scope.is_supervisor else None,
            )
            _clear_cohort_caches()
            return jsonify({"ok": True, **res}), 201
        except (_ScopeForbidden, cohorts.CohortForbiddenError) as exc:
            return jsonify({"error": str(exc)}), 403
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"创建用户分群失败：{exc}"}), 400

    @app.post("/api/v1/user-cohorts/<cohort_id>/import")
    def api_user_cohort_import(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_cohort(conn, cohort_id, scope):
            return jsonify({"error": "督导无权导入或覆盖内置及非本区域分群"}), 403
        try:
            if request.files:
                with tempfile.TemporaryDirectory(prefix="lanxin_groups-cohort-") as td:
                    tmp_dir = Path(td)
                    custom_fs = (
                        request.files.get("custom_file")
                        or request.files.get("delivery_file")
                        or request.files.get("file")
                    )
                    custom_path, custom_name = _save_cohort_upload(custom_fs, tmp_dir, stem="import")
                    rel_fs = request.files.get("relation_file")
                    rel_path = None
                    if rel_fs and (rel_fs.filename or "").strip():
                        rel_path, _ = _save_cohort_upload(rel_fs, tmp_dir, stem="relation", allowed_exts=(".xlsx",))
                    raw_expand = request.form.get("expand_template")
                    if raw_expand is None and cohort_id == cohorts.DEFAULT_COHORT_ID:
                        expand_flag = True
                    else:
                        expand_flag = str(raw_expand or "").strip().lower() in ("1", "true", "on", "yes")
                    res = cohorts.import_cohort_from_file(
                        conn,
                        cohort_id,
                        custom_path=custom_path,
                        custom_display_name=custom_name,
                        relation_path=rel_path,
                        expand_template=expand_flag,
                        actor=scope.display,
                        actor_role=scope.role,
                        allowed_regions=scope.editable_regions_set,
                    )
                _clear_cohort_caches()
                return jsonify({"ok": True, **res})

            body = request.get_json(silent=True) or {}
            recs = body.get("records") if isinstance(body.get("records"), list) else body.get("vehicles")
            if not isinstance(recs, list):
                return jsonify({"error": "请上传文件或提供记录列表"}), 400
            headers = body.get("delivery_headers") or body.get("custom_headers")
            res = cohorts.import_cohort_from_records(
                conn,
                cohort_id,
                records=recs,
                entity_type=str(body.get("entity_type") or cohorts.ENTITY_VEHICLE),
                delivery_headers=headers if isinstance(headers, list) else None,
                template_override=body.get("template") if isinstance(body.get("template"), dict) else None,
                source_name=str(body.get("source") or ""),
                relation_source=str(body.get("relation_source") or ""),
                name=str(body.get("name") or ""),
                description=str(body.get("description") or ""),
                create_if_missing=False,
                actor=scope.display,
                actor_role=scope.role,
                allowed_regions=scope.editable_regions_set,
            )
            _clear_cohort_caches()
            return jsonify({"ok": True, **res})
        except (_ScopeForbidden, cohorts.CohortForbiddenError) as exc:
            return jsonify({"error": str(exc)}), 403
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"导入失败：{exc}"}), 400

    @app.put("/api/v1/user-cohorts/<cohort_id>")
    def api_user_cohort_update(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        body = request.get_json(silent=True) or {}
        if scope.is_supervisor:
            if not _can_supervisor_manage_cohort(conn, cohort_id, scope):
                return jsonify({"error": "督导无权修改内置或非本区域分群"}), 403
            try:
                if "store_codes" in body and body.get("store_codes") is not None:
                    _assert_store_codes_in_scope(conn, scope, body.get("store_codes"))
                if "filters" in body and isinstance(body.get("filters"), dict):
                    _assert_filter_rules_in_scope(conn, scope, body.get("filters"))
            except _ScopeForbidden as exc:
                return jsonify({"error": str(exc)}), 403
        try:
            detail = cohorts.update_cohort_meta(
                conn,
                cohort_id,
                name=body.get("name"),
                description=body.get("description"),
                filters=body.get("filters") if "filters" in body else None,
                color=body.get("color") if "color" in body else None,
                store_codes=body.get("store_codes") if "store_codes" in body else None,
                actor=scope.display,
                actor_role=scope.role,
            )
            _clear_cohort_caches()
            if detail.get("entity_type") == cohorts.ENTITY_STORE:
                export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True, "cohort": detail})
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.delete("/api/v1/user-cohorts/<cohort_id>")
    def api_user_cohort_delete(cohort_id: str):
        scope = _current_scope()
        if not scope.can_write:
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        if scope.is_supervisor and not _can_supervisor_manage_cohort(conn, cohort_id, scope):
            return jsonify({"error": "督导无权删除内置或非本区域分群"}), 403
        try:
            row_et = conn.execute("SELECT entity_type FROM user_cohorts WHERE id = ?", (cohort_id,)).fetchone()
            cohorts.delete_cohort(conn, cohort_id, actor=scope.display, actor_role=scope.role)
            _clear_cohort_caches()
            if row_et and str(row_et["entity_type"]) == cohorts.ENTITY_STORE:
                export.try_export_payload(conn, app.config["GROUPS_EXPORT_PATH"])
            return jsonify({"ok": True})
        except cohorts.CohortNotFoundError as exc:
            return jsonify({"error": str(exc)}), 404
        except cohorts.CohortValidationError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/v1/user-cohorts/migrate-nss")
    def api_user_cohorts_migrate_nss():
        if not _can_write_global():
            return jsonify({"error": "无权限"}), 403
        conn = get_db()
        _, actor, role = _current_actor()
        body = request.get_json(silent=True) or {}
        res = cohorts.migrate_nss_data(
            conn,
            nss_dir=body.get("nss_dir") or None,
            actor=actor,
            actor_role=role,
            overwrite_existing=bool(body.get("overwrite_existing")),
        )
        _clear_cohort_caches()
        return jsonify({"ok": True, **res})

    # ------------------------------------------------------------------ LanClaw 统一通知管理
    try:
        from lanxin_auth.lanclaw import NotifyConfigStore as _HcNotifyStore
        from lanxin_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

        notify_rules_path = config.notify_rules_path(app.config["GROUPS_DB_PATH"])
        engine.purge_legacy_group_assignment_notify_rules(notify_rules_path)
        notify_store = _HcNotifyStore("groups", notify_rules_path)
        app.extensions["lanclaw_notify_store"] = notify_store

        _hc_register_routes(
            app,
            notify_store,
            render_page=lambda panel_html: render_template("notifications.html", notify_panel_html=panel_html),
            can_edit_fn=_can_write_global,
            actor_fn=lambda: _current_actor()[1],
        )
    except Exception:  # noqa: BLE001
        pass

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="启动门店与用户分群 Web 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9016)
    parser.add_argument("--db", default=None)
    parser.add_argument("--export", default=None)
    args = parser.parse_args()
    app = create_app(db_path=args.db, export_path=args.export)
    app.extensions["contacts_auto_syncer"].start_background(interval_seconds=5.0)
    app.run(host=args.host, port=args.port, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
