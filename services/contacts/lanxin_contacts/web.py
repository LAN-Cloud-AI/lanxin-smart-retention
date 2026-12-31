"""兰芯联络人（lanxin-contacts）Flask Web 应用与 REST API。

权限与隐私策略（lanxin_auth）：
- 所有已登录角色（user / readonly_admin / supervisor / admin）均可只读查看全部页面与接口。
- 所有 Web HTML 页面、面向浏览器用户的 JSON API 以及导出的 Excel / CSV 均静默对手机号（138****5678）与
  18 位身份证号（420101********123X）脱敏；其余所有业务字段（姓名、角色、门店、区域等）原样展示。
- 磁盘导出（store_directory.json）与携带内部 service-token 的 `/api/v1/directory` 保留原始手机号，
  供下游后台飞书 open_id 匹配使用。
- 督导（supervisor）与系统管理员（admin）可新增门店、编辑门店与联系人、退网/恢复在网、补全飞书 open_id。
- 仅超级管理员（admin）可变更督导（新增、编辑、删除督导及督导区域）。
- 只读管理员（readonly_admin）与普通用户（user）禁止一切写操作（返回 403）。
"""

from __future__ import annotations

import argparse
import csv
import hmac
import importlib.util
import io
import os
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import openpyxl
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

from . import config, db, export, feishu, geo, ops, webhook

try:
    from lanxin_auth.policy import normalize_region, normalize_regions
    from lanxin_auth.privacy import mask_phone, mask_sensitive_obj, mask_sensitive_text
    from lanxin_auth.store_groups import build_store_cross_links
except ImportError:
    _auth_pkg_dir = Path(__file__).resolve().parents[2] / "lanxin-1" / "lanxin-auth"
    if _auth_pkg_dir.is_dir() and str(_auth_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_auth_pkg_dir))
    from lanxin_auth.policy import normalize_region, normalize_regions
    from lanxin_auth.privacy import mask_phone, mask_sensitive_obj, mask_sensitive_text
    from lanxin_auth.store_groups import build_store_cross_links

load_dotenv(config.PROJECT_ROOT / ".env")

ADMIN_ROLES = frozenset({"admin"})
EDIT_ROLES = frozenset({"admin", "supervisor"})
CONFIG_VIEW_ROLES = frozenset({"admin", "readonly_admin"})

ROLE_LABEL = {
    "admin": "超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}

ACTION_LABEL = {
    "create_store": "新增门店",
    "update_store": "编辑门店",
    "retire_store": "门店退网",
    "restore_store": "恢复在网",
    "resolve_open_ids": "同步飞书账号",
    "normalize_geo": "省市区规范化",
    "create_supervisor": "新增督导",
    "update_supervisor": "编辑督导",
    "delete_supervisor": "删除督导",
    "update_todo_settings": "待办配置",
    "seed": "初始化导入",
}

ACTION_TONE = {
    "create_store": "success",
    "update_store": "processing",
    "retire_store": "error",
    "restore_store": "warning",
    "resolve_open_ids": "processing",
    "normalize_geo": "processing",
    "create_supervisor": "success",
    "update_supervisor": "processing",
    "delete_supervisor": "error",
    "update_todo_settings": "processing",
    "seed": "default",
}

FIELD_LABEL = {
    "name": "店名称",
    "full_name": "门店全称",
    "legacy_code": "原代码",
    "legacy_name": "原门店名称",
    "store_type": "门店类型",
    "store_func": "门店功能",
    "region": "区域",
    "regions": "负责区域",
    "province": "门店省",
    "city": "门店市",
    "district": "门店区",
    "address": "门店地址",
    "email": "门店邮箱",
    "joined_at": "入网时间",
    "tech_support": "技术支援",
    "tech_director": "技术大区",
    "tech_region": "技术援助区域",
    "status": "状态",
    "note": "备注",
    "phone": "手机号",
    "supervisor": "服务督导",
    "service_managers": "售后业务负责人",
    "retired_reason": "退网原因",
    "transferred_to": "移交至",
    "reason": "说明",
}

ACTOR_DISPLAY_MAP = {
    "": "系统",
    "system": "系统",
    "auto-sync": "系统",
    "seed": "系统初始化",
    "bitable-sync": "多维表格定时同步",
    "bitable-webhook": "多维表格实时同步",
}

_LEGACY_SEED_SUMMARY_RE = re.compile(r"^种子导入\s*(\d+)\s*家门店(?:（来源：[^）]*）)?$")
_RE_PHONE_PURE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")
_RE_PHONE_MASKED = re.compile(r"^1[3-9]\d\*+\d{2,4}$")
_RE_ACTOR_WITH_PHONE = re.compile(r"^(.+?)\s*[(（]\s*(?:\+?86)?1[3-9]\d(?:\d{4}|\*{4})\d{4}\s*[)）]$")
_DEFAULT_CASDOOR_DB = "/var/lib/lanxin-retention/data/casdoor/casdoor.db"


def _normalize_phone_digits(raw: Any) -> str:
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits if (len(digits) == 11 and digits.startswith("1")) else ""


def _is_phone_like(raw: Any) -> bool:
    s = re.sub(r"[\s\-()（）]", "", str(raw or "").strip())
    return bool(_RE_PHONE_PURE.fullmatch(s) or _RE_PHONE_MASKED.fullmatch(s))


def _load_phone_name_map(conn: Any = None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if conn is not None:
        try:
            for row in conn.execute("SELECT name, phone FROM supervisors").fetchall():
                ph = _normalize_phone_digits(row["phone"])
                nm = str(row["name"] or "").strip()
                if ph and nm and not _is_phone_like(nm):
                    mapping.setdefault(ph, nm)
        except Exception:  # noqa: BLE001
            pass
        try:
            for row in conn.execute("SELECT name, phone FROM store_contacts").fetchall():
                ph = _normalize_phone_digits(row["phone"])
                nm = str(row["name"] or "").strip()
                if ph and nm and not _is_phone_like(nm):
                    mapping.setdefault(ph, nm)
        except Exception:  # noqa: BLE001
            pass

    casdoor_path = Path((os.getenv("LANXIN_CASDOOR_DB") or _DEFAULT_CASDOOR_DB).strip()).expanduser()
    if casdoor_path.is_file():
        c_conn = None
        try:
            c_conn = sqlite3.connect(f"file:{casdoor_path}?mode=ro", uri=True, timeout=3.0)
            c_conn.row_factory = sqlite3.Row
            cols = {str(r["name"]) for r in c_conn.execute('PRAGMA table_info("user")').fetchall()}
            sel = [c for c in ("name", "display_name", "phone") if c in cols]
            if sel:
                for row in c_conn.execute(f'SELECT {", ".join(sel)} FROM "user"').fetchall():
                    uname = str(row["name"] or "").strip() if "name" in cols else ""
                    dname = str(row["display_name"] or "").strip() if "display_name" in cols else ""
                    phone = str(row["phone"] or "").strip() if "phone" in cols else ""
                    ph = _normalize_phone_digits(phone) or _normalize_phone_digits(uname)
                    nm = dname if (dname and not _is_phone_like(dname)) else (uname if (uname and not _is_phone_like(uname)) else "")
                    if ph and nm:
                        mapping.setdefault(ph, nm)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if c_conn is not None:
                c_conn.close()
    return mapping


def _format_actor(raw: Any, phone_map: dict[str, str] | None = None) -> str:
    text = str(raw or "").strip()
    if text.lower() in ACTOR_DISPLAY_MAP:
        return ACTOR_DISPLAY_MAP[text.lower()]
    m_pair = _RE_ACTOR_WITH_PHONE.match(text)
    if m_pair:
        clean_head = m_pair.group(1).strip()
        if clean_head and not _is_phone_like(clean_head):
            return clean_head
    ph = _normalize_phone_digits(text)
    if ph:
        if phone_map and ph in phone_map:
            return phone_map[ph]
        return "管理员"
    if _is_phone_like(text):
        return "管理员"
    return text


def _resolve_actor_label(conn: Any, actor_name: str, actor_display: str) -> str:
    dn = str(actor_display or "").strip()
    nm = str(actor_name or "").strip()
    if dn and not _is_phone_like(dn):
        return dn
    pmap = _load_phone_name_map(conn)
    for cand in (dn, nm):
        ph = _normalize_phone_digits(cand)
        if ph and ph in pmap:
            return pmap[ph]
    if nm and not _is_phone_like(nm):
        return nm
    return "管理员"


def _format_audit_summary(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    m_seed = _LEGACY_SEED_SUMMARY_RE.match(text)
    if m_seed:
        return f"初始化导入 {m_seed.group(1)} 家门店"
    if text.startswith("编辑门店 ") and "：" in text:
        prefix, tail = text.split("：", 1)
        if tail == "无业务字段变更（刷新联系人）":
            return mask_sensitive_text(f"{prefix}：刷新联系人信息")
        parts = [p.strip() for p in tail.split("、") if p.strip()]
        if parts and all(p in FIELD_LABEL for p in parts):
            return mask_sensitive_text(f"{prefix}：" + "、".join(FIELD_LABEL[p] for p in parts))
    return mask_sensitive_text(text)


def _is_service_token_request() -> bool:
    sess = getattr(g, "lanxin_session", None)
    return bool(sess is not None and getattr(sess, "via", "") == "service-token")


def _mask_person_dict(person: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(person, dict):
        return {"name": "", "phone": "", "open_id": ""}
    out = dict(person)
    if "phone" in out:
        out["phone"] = mask_phone(out.get("phone") or "")
    return out


def _mask_store_for_client(store: dict[str, Any]) -> dict[str, Any]:
    out = dict(store)
    if "supervisor" in out and isinstance(out["supervisor"], dict):
        out["supervisor"] = _mask_person_dict(out["supervisor"])
    if "service_manager" in out and isinstance(out["service_manager"], dict):
        out["service_manager"] = _mask_person_dict(out["service_manager"])
    if "service_managers" in out and isinstance(out["service_managers"], list):
        out["service_managers"] = [_mask_person_dict(m) for m in out["service_managers"]]
    for text_field in (
        "note",
        "retired_reason",
        "address",
        "email",
        "full_name",
        "legacy_name",
        "tech_support",
        "tech_director",
        "tech_region",
    ):
        if text_field in out:
            out[text_field] = mask_sensitive_text(out.get(text_field) or "")
    for actor_field in ("created_by", "updated_by", "retired_by"):
        if actor_field in out and isinstance(out[actor_field], str):
            out[actor_field] = mask_sensitive_text(out[actor_field])
    return out


def _mask_supervisor_for_client(sp: dict[str, Any]) -> dict[str, Any]:
    out = dict(sp)
    if "phone" in out:
        out["phone"] = mask_phone(out.get("phone") or "")
    if "note" in out:
        out["note"] = mask_sensitive_text(out.get("note") or "")
    if isinstance(out.get("stores"), list):
        masked_stores: list[dict[str, Any]] = []
        for s in out["stores"]:
            if isinstance(s, dict):
                masked_stores.append(_mask_store_for_client(s))
        out["stores"] = masked_stores
    return out


def _mask_audit_for_client(lg: dict[str, Any], phone_map: dict[str, str] | None = None) -> dict[str, Any]:
    out = dict(lg)
    if "actor" in out:
        out["actor"] = mask_sensitive_text(_format_actor(out.get("actor"), phone_map))
    if "summary" in out:
        out["summary"] = mask_sensitive_text(out.get("summary") or "")
    if "diff" in out:
        out["diff"] = mask_sensitive_obj(out.get("diff"))
    return out


def _restore_masked_supervisor_phone(
    conn: sqlite3.Connection,
    submitted_phone: str,
    *,
    existing_phone: str = "",
    supervisor_name: str = "",
) -> str:
    raw = str(submitted_phone or "").strip()
    if not raw or "*" not in raw:
        return raw
    if existing_phone and raw == mask_phone(existing_phone):
        return existing_phone
    # 从督导主表及门店联系人表中反查匹配该脱敏值的真实号码（例如下拉选中已有督导后表单自动带入脱敏值）
    sup_name = str(supervisor_name or "").strip()
    candidates_named: list[str] = []
    candidates_all: list[str] = []
    for table_sql in (
        "SELECT name, phone FROM supervisors WHERE phone != ''",
        "SELECT name, phone FROM store_contacts WHERE role = 'supervisor' AND phone != ''",
    ):
        for row in conn.execute(table_sql).fetchall():
            ph = str(row["phone"] or "").strip()
            if not ph or mask_phone(ph) != raw:
                continue
            if ph not in candidates_all:
                candidates_all.append(ph)
            if sup_name and str(row["name"] or "").strip() == sup_name and ph not in candidates_named:
                candidates_named.append(ph)
    if len(candidates_named) == 1:
        return candidates_named[0]
    if len(candidates_all) == 1:
        return candidates_all[0]
    return raw


def _restore_masked_manager_phones(
    submitted_managers: list[dict[str, Any]] | None,
    existing_managers: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not submitted_managers:
        return []
    existing = list(existing_managers or [])
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(submitted_managers):
        if not isinstance(item, dict):
            continue
        rec = dict(item)
        raw_p = str(rec.get("phone") or "").strip()
        if raw_p and "*" in raw_p:
            restored = ""
            if idx < len(existing):
                ex_p = str(existing[idx].get("phone") or "").strip()
                if ex_p and mask_phone(ex_p) == raw_p:
                    restored = ex_p
            if not restored:
                rec_name = str(rec.get("name") or "").strip()
                named_hits = [
                    str(m.get("phone") or "").strip()
                    for m in existing
                    if str(m.get("phone") or "").strip()
                    and mask_phone(m.get("phone")) == raw_p
                    and rec_name
                    and str(m.get("name") or "").strip() == rec_name
                ]
                if len(set(named_hits)) == 1:
                    restored = named_hits[0]
                else:
                    any_hits = [
                        str(m.get("phone") or "").strip()
                        for m in existing
                        if str(m.get("phone") or "").strip() and mask_phone(m.get("phone")) == raw_p
                    ]
                    if len(set(any_hits)) == 1:
                        restored = any_hits[0]
            if restored:
                rec["phone"] = restored
        out.append(rec)
    return out


def _restore_store_payload_phones(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    existing_store: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out = dict(payload)
    ex_sup_phone = str(((existing_store or {}).get("supervisor") or {}).get("phone") or "").strip()
    ex_mgrs = list((existing_store or {}).get("service_managers") or [])
    if isinstance(out.get("supervisor"), dict):
        sup = dict(out["supervisor"])
        sup["phone"] = _restore_masked_supervisor_phone(
            conn,
            str(sup.get("phone") or ""),
            existing_phone=ex_sup_phone,
            supervisor_name=str(sup.get("name") or ""),
        )
        out["supervisor"] = sup
    if isinstance(out.get("service_managers"), list):
        out["service_managers"] = _restore_masked_manager_phones(out["service_managers"], ex_mgrs)
    if existing_store:
        for text_field in ("email", "address", "note"):
            if text_field in out and out[text_field] is not None:
                sub_val = str(out[text_field])
                ex_val = str(existing_store.get(text_field) or "")
                if ex_val and "*" in sub_val and sub_val == mask_sensitive_text(ex_val):
                    out[text_field] = ex_val
    return out


def _load_linebreak_filter():
    path = config.DS_DIR / "linebreak.py"
    if not path.exists():
        return lambda value: value
    spec = importlib.util.spec_from_file_location("lanxin_contacts_ds_linebreak", path)
    if spec is None or spec.loader is None:
        return lambda value: value
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.nobreak_tail


_nobreak_tail = _load_linebreak_filter()


def _init_auth(app: Flask, auth_overrides: dict[str, Any] | None = None):
    mode = (
        os.environ.get("LANXIN_AUTH_CONTACTS")
        or os.environ.get("LANXIN_AUTH")
        or "off"
    ).strip().lower()
    if mode not in ("on", "audit", "off", "demo"):
        raise RuntimeError(f"LANXIN_AUTH_CONTACTS 模式非法：{mode!r}（仅支持 on|audit|off）")

    overrides: dict[str, Any] = {
        "default_mode": "off",
        "read_role": "user",
        "write_role": "admin",
        "user_get_paths": ["/*"],
        "supervisor_write_paths": [
            "/stores/new",
            "/stores/*/edit",
            "/stores/*/retire",
            "/stores/*/restore",
            "/api/v1/stores",
            "/api/v1/stores/*",
        ],
        "admin_paths": [
            "/notifications",
            "/notifications/*",
            "/api/notifications/*",
            "/actions/resolve-open-ids",
            "/api/v1/resolve-open-ids",
            "/api/v1/webhooks/bitable-sync/status",
        ],
        "public_paths": ["/api/v1/webhooks/bitable-sync"],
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
                f"LANXIN_AUTH_CONTACTS={mode} 但无法导入 lanxin_auth，拒绝降级启动"
            )
        return None
    return lanxin_init_app(app, "contacts", **overrides)


def _current_actor() -> tuple[str, str, str]:
    """返回 (login_name, display_name, role)。"""
    sess = getattr(g, "lanxin_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        name = str(getattr(sess, "name", "") or "unknown")
        display = str(getattr(sess, "display", "") or name)
        role = str(getattr(sess, "role", "user") or "user")
        return name, display, role
    # 开发模式（LANXIN_AUTH_CONTACTS=off）
    dev_user = os.getenv("CONTACTS_DEV_USER", "dev-admin").strip() or "dev-admin"
    dev_role = os.getenv("CONTACTS_DEV_ROLE", "admin").strip().lower() or "admin"
    if dev_role not in ROLE_LABEL:
        dev_role = "admin"
    return dev_user, dev_user, dev_role


def _can_edit() -> bool:
    _, _, role = _current_actor()
    return role in EDIT_ROLES


def _is_admin() -> bool:
    _, _, role = _current_actor()
    return role in ADMIN_ROLES


def _can_view_config() -> bool:
    _, _, role = _current_actor()
    return role in CONFIG_VIEW_ROLES


def _lookup_db_supervisor_regions(conn: Any, actor_name: str, actor_display: str) -> tuple[str, ...]:
    if conn is None:
        return ()
    phone_digits = _normalize_phone_digits(actor_name)
    display_clean = str(actor_display or "").strip()
    name_clean = str(actor_name or "").strip()
    found: list[str] = []
    try:
        sups = ops.list_supervisors(conn, status="all")
    except Exception:  # noqa: BLE001
        return ()
    for sp in sups:
        sp_phone = _normalize_phone_digits(sp.get("phone") or "")
        sp_name = str(sp.get("name") or "").strip()
        if (phone_digits and sp_phone == phone_digits) or (display_clean and sp_name == display_clean) or (name_clean and sp_name == name_clean):
            found.extend(sp.get("managed_regions") or [])
            found.extend(sp.get("regions") or [])
    return tuple(normalize_regions(found))


def _actor_regions(conn: Any = None) -> tuple[str, ...] | None:
    """返回当前登录账号的可写区域元组；None 表示全局无区域限制（admin 或未限区的开发模式督导）。"""
    actor_name, actor_display, role = _current_actor()
    if role == "admin":
        return None
    if role != "supervisor":
        return ()
    sess = getattr(g, "lanxin_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        sess_regions = tuple(normalize_regions(getattr(sess, "regions", ()) or ()))
        if sess_regions:
            return sess_regions
        return _lookup_db_supervisor_regions(conn, actor_name, actor_display)
    # 开发模式（LANXIN_AUTH_CONTACTS=off）：如显式配置 CONTACTS_DEV_REGIONS 则按区域限制，否则保持向后兼容
    dev_regs_raw = os.getenv("CONTACTS_DEV_REGIONS")
    if dev_regs_raw is not None:
        cleaned = dev_regs_raw.strip()
        if not cleaned or cleaned.lower() in ("none", "__none__"):
            return ()
        parts = [p for p in re.split(r"[,，、;\s]+", cleaned) if p]
        return tuple(normalize_regions(parts))
    return None


def _can_write_region(region: str, conn: Any = None) -> bool:
    _, _, role = _current_actor()
    if role == "admin":
        return True
    if role != "supervisor":
        return False
    regs = _actor_regions(conn)
    if regs is None:
        return True
    if not regs:
        return False
    nr = normalize_region(region)
    return bool(nr and nr in regs)


def _can_create_store(conn: Any = None) -> bool:
    _, _, role = _current_actor()
    if role == "admin":
        return True
    if role != "supervisor":
        return False
    regs = _actor_regions(conn)
    return regs is None or len(regs) > 0


def _filter_regions_for_actor(regions: list[str], conn: Any = None) -> list[str]:
    _, _, role = _current_actor()
    if role != "supervisor":
        return list(regions)
    regs = _actor_regions(conn)
    if regs is None:
        return list(regions)
    allowed = [r for r in regions if normalize_region(r) in regs]
    for r in regs:
        if r not in allowed and not any(normalize_region(x) == r for x in allowed):
            allowed.append(r)
    return allowed


def _safe_next_url(raw: str | None, fallback: str) -> str:
    """只允许安全的站内相对路径，拒绝协议相对、反斜杠或换行注入。"""
    target = (raw or "").strip()
    if (
        not target
        or not target.startswith("/")
        or target.startswith("//")
        or target.startswith("/\\")
        or "\\" in target
        or "\r" in target
        or "\n" in target
    ):
        return fallback
    return target


def _clean_status(raw: str | None) -> str:
    status = (raw or "active").strip().lower()
    return status if status in ("active", "retired", "all") else "active"


def _parse_regions_form(form) -> list[str]:
    items = list(form.getlist("regions"))
    custom = (form.get("regions_custom") or "").strip()
    if custom:
        items.extend(part for part in re.split(r"[,，、;\s]+", custom) if part)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _parse_regions_json(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p for p in re.split(r"[,，、;\s]+", raw.strip()) if p]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p or "").strip() for p in raw if str(p or "").strip()]
    else:
        raise ops.ValidationError("负责区域必须为区域名称列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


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


def _extract_form_payload(form, *, partial_ext: bool = False) -> dict[str, Any]:
    managers = []
    for slot in range(1, 5):
        m_name = (form.get(f"manager_name_{slot}") or "").strip()
        m_phone = (form.get(f"manager_phone_{slot}") or "").strip()
        if m_name or m_phone:
            managers.append({"name": m_name, "phone": m_phone})
    region = (form.get("region") or "").strip()
    if region == "__custom__":
        region = (form.get("region_custom") or "").strip()
    out: dict[str, Any] = {
        "code": (form.get("code") or "").strip(),
        "name": (form.get("name") or "").strip(),
        "region": region,
        "province": (form.get("province") or "").strip(),
        "city": (form.get("city") or "").strip(),
        "district": (form.get("district") or "").strip(),
        "note": (form.get("note") or "").strip(),
        "supervisor": {
            "name": (form.get("supervisor_name") or "").strip(),
            "phone": (form.get("supervisor_phone") or "").strip(),
        },
        "service_managers": managers,
    }
    for ext_field in ops.STORE_EXT_FIELDS:
        if partial_ext and ext_field not in form:
            out[ext_field] = None
        else:
            out[ext_field] = (form.get(ext_field) or "").strip()
    return out


def _form_values_from_store(store: dict[str, Any] | None = None) -> dict[str, Any]:
    if not store:
        base: dict[str, Any] = {
            "code": "",
            "name": "",
            "region": "",
            "province": "",
            "city": "",
            "district": "",
            "note": "",
            "supervisor_name": "",
            "supervisor_phone": "",
            "managers": [{"name": "", "phone": "", "open_id": ""} for _ in range(4)],
        }
        for ext_field in ops.STORE_EXT_FIELDS:
            base[ext_field] = ""
        return base
    mgrs = list(store.get("service_managers") or [])
    while len(mgrs) < 4:
        mgrs.append({"name": "", "phone": "", "open_id": ""})
    vals: dict[str, Any] = {
        "code": store["code"],
        "name": store["name"],
        "region": store["region"],
        "province": store["province"],
        "city": store["city"],
        "district": store["district"],
        "note": store["note"],
        "supervisor_name": store["supervisor"]["name"],
        "supervisor_phone": store["supervisor"]["phone"],
        "supervisor_open_id": store["supervisor"]["open_id"],
        "managers": mgrs[:4],
    }
    for ext_field in ops.STORE_EXT_FIELDS:
        vals[ext_field] = str(store.get(ext_field) or "")
    return vals


def _geo_form_context(form_vals: dict[str, Any]) -> dict[str, Any]:
    divs = geo.load_divisions()
    provs = list(divs.keys())
    cur_p = str(form_vals.get("province") or "").strip()
    cur_c = str(form_vals.get("city") or "").strip()
    cur_d = str(form_vals.get("district") or "").strip()
    cities = list(divs.get(cur_p, {}).keys()) if cur_p in divs else []
    districts = list(divs.get(cur_p, {}).get(cur_c, [])) if cur_p in divs and cur_c in divs[cur_p] else []
    geo_matched = bool(cur_p and cur_c and cur_d and geo.is_valid_pcd(cur_p, cur_c, cur_d))
    return {
        "geo_provinces": provs,
        "geo_cities": cities,
        "geo_districts": districts,
        "geo_matched": geo_matched,
    }


def _filter_params_from_args() -> dict[str, Any]:
    status = (request.args.get("status") or "active").strip().lower()
    if status not in ("active", "retired", "all"):
        status = "active"
    return {
        "status": status,
        "region": (request.args.get("region") or "").strip(),
        "supervisor": (request.args.get("supervisor") or "").strip(),
        "q": (request.args.get("q") or "").strip(),
        "missing_manager": request.args.get("missing_manager") in ("1", "true", "on"),
        "missing_open_id": request.args.get("missing_open_id") in ("1", "true", "on"),
    }


def create_app(
    *,
    db_file: str | Path | None = None,
    export_file: str | Path | None = None,
    auth_overrides: dict[str, Any] | None = None,
    phone_resolver: feishu.PhoneResolver | None = None,
    webhook_token: str | None = None,
    webhook_debounce: float | None = None,
    webhook_sync_runner: webhook.SyncRunner | None = None,
) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
    )
    secret = os.getenv("CONTACTS_SECRET_KEY", "").strip()
    if not secret:
        secret = secrets.token_hex(32)
    app.secret_key = secret
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["CONTACTS_DB"] = config.db_path(db_file)
    app.config["CONTACTS_EXPORT_PATH"] = config.export_path(export_file)
    app.config["PHONE_RESOLVER"] = phone_resolver
    app.config["BITABLE_WEBHOOK_TOKEN"] = webhook_token

    webhook_scheduler = webhook.BitableWebhookScheduler(
        app.config["CONTACTS_DB"],
        app.config["CONTACTS_EXPORT_PATH"],
        debounce_seconds=webhook_debounce,
        sync_runner=webhook_sync_runner,
    )
    app.extensions["bitable_webhook_scheduler"] = webhook_scheduler

    # 确保库和 schema 就绪
    init_conn = db.connect(app.config["CONTACTS_DB"])
    init_conn.close()

    # 设计系统静态资源缓存
    ds_cache: dict[str, str] = {}

    def _ds(name: str) -> str:
        if name not in ds_cache:
            ds_cache[name] = (config.DS_DIR / name).read_text(encoding="utf-8")
        return ds_cache[name]

    app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
    app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
    app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
    app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")
    app.jinja_env.globals["csrf_token"] = _csrf_token
    app.jinja_env.globals["ACTION_LABEL"] = ACTION_LABEL
    app.jinja_env.globals["ACTION_TONE"] = ACTION_TONE
    app.jinja_env.globals["FIELD_LABEL"] = FIELD_LABEL
    app.jinja_env.globals["ROLE_LABEL"] = ROLE_LABEL
    def _format_actor_ctx(raw: Any) -> str:
        text = str(raw or "").strip()
        if text.lower() in ACTOR_DISPLAY_MAP:
            return ACTOR_DISPLAY_MAP[text.lower()]
        m_pair = _RE_ACTOR_WITH_PHONE.match(text)
        if m_pair and not _is_phone_like(m_pair.group(1)):
            return m_pair.group(1).strip()
        if _is_phone_like(text):
            pmap = getattr(g, "_mc_phone_name_map", None)
            if pmap is None:
                try:
                    pmap = _load_phone_name_map(get_db())
                except Exception:  # noqa: BLE001
                    pmap = {}
                g._mc_phone_name_map = pmap
            return _format_actor(text, pmap)
        return text

    app.jinja_env.filters["nobreak_tail"] = _nobreak_tail
    app.jinja_env.filters["format_actor"] = _format_actor_ctx
    app.jinja_env.filters["format_audit_summary"] = _format_audit_summary

    auth = _init_auth(app, auth_overrides)
    app.extensions["lanxin_contacts_auth"] = auth

    def get_db():
        if "db_conn" not in g:
            g.db_conn = db.connect(app.config["CONTACTS_DB"])
        return g.db_conn

    @app.teardown_appcontext
    def _close_db(_exc=None):
        conn = g.pop("db_conn", None)
        if conn is not None:
            conn.close()

    @app.context_processor
    def _ctx():
        actor_name, actor_display, actor_role = _current_actor()
        conn = get_db()
        clean_display = _resolve_actor_label(conn, actor_name, actor_display) if _is_phone_like(actor_display) else actor_display
        actor_regs = _actor_regions(conn)
        return {
            "actor_name": actor_name,
            "actor_display": clean_display,
            "actor_role": actor_role,
            "actor_role_label": ROLE_LABEL.get(actor_role, actor_role),
            "can_edit": actor_role in EDIT_ROLES,
            "can_create_store": _can_create_store(conn),
            "can_view_config": actor_role in CONFIG_VIEW_ROLES,
            "can_write_region": lambda r: _can_write_region(r, conn),
            "actor_regions": actor_regs,
            "is_admin": actor_role in ADMIN_ROLES,
            "feishu_ready": feishu.feishu_enabled() or app.config["PHONE_RESOLVER"] is not None,
        }

    @app.before_request
    def _guard_config_routes():
        p = request.path or ""
        if p == "/notifications" or p.startswith("/notifications/") or p.startswith("/api/notifications"):
            if not _can_view_config():
                msg = "权限不足：仅超级管理员与只读管理员可访问通知管理"
                if p.startswith("/api/"):
                    return jsonify({"ok": False, "error": "forbidden", "message": msg}), 403
                abort(403, description=msg)
        return None

    def _require_edit(as_json: bool = False):
        if _can_edit():
            return None
        _, _, role = _current_actor()
        msg = f"权限不足：仅督导和系统管理员可编辑（当前角色：{ROLE_LABEL.get(role, role)}）"
        if as_json:
            return jsonify({"ok": False, "error": "forbidden", "message": msg}), 403
        abort(403, description=msg)

    def _require_region_edit(region: str, *, as_json: bool = False):
        denied = _require_edit(as_json=as_json)
        if denied is not None:
            return denied
        if _can_write_region(region, get_db()):
            return None
        msg = f"权限不足：督导仅可编辑本人所辖区域的门店（当前门店区域：{region or '未指定'}）"
        if as_json:
            return jsonify({"ok": False, "error": "forbidden", "message": msg}), 403
        abort(403, description=msg)

    def _require_admin(as_json: bool = False):
        if _is_admin():
            return None
        _, _, role = _current_actor()
        msg = f"权限不足：仅超级管理员可执行该操作（当前角色：{ROLE_LABEL.get(role, role)}）"
        if as_json:
            return jsonify({"ok": False, "error": "forbidden", "message": msg}), 403
        abort(403, description=msg)

    def _after_write_export(conn) -> str:
        ok, _err = export.try_export_directory(conn, app.config["CONTACTS_EXPORT_PATH"])
        return "" if ok else "（数据已保存，通讯录同步暂未完成，请稍后重试）"

    # ------------------------------------------------------------------ 静态 & 健康检查
    @app.get("/ds/brand/<path:name>")
    def ds_brand(name: str):
        return send_from_directory(str(config.DS_DIR / "brand"), name)

    @app.get("/ds/<path:name>")
    def ds_static(name: str):
        return send_from_directory(str(config.DS_DIR), name)

    @app.get("/favicon.ico")
    def favicon_ico():
        return send_from_directory(str(config.DS_DIR / "brand"), "favicon.ico")

    @app.get("/api/geo/divisions")
    def api_geo_divisions():
        resp = jsonify(geo.load_divisions())
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @app.get("/api/geo/search")
    def api_geo_search():
        q = (request.args.get("q") or "").strip()
        try:
            limit = int(request.args.get("limit") or 20)
        except ValueError:
            limit = 20
        return jsonify({"ok": True, "items": geo.search_divisions(q, limit=limit)})

    @app.get("/healthz")
    def healthz():
        conn = get_db()
        stats = ops.get_stats(conn)
        meta = db.all_meta(conn)
        return jsonify({
            "ok": True,
            "service": "lanxin-contacts",
            "store_count": stats["active_count"],
            "retired_count": stats["retired_count"],
            "region_count": stats["region_count"],
            "export_version": int(meta.get("export_version") or 0),
            "exported_at": meta.get("exported_at") or "",
            "export_pending": meta.get("export_pending") == "1",
            "export_error": meta.get("export_error") or "",
            "feishu_enabled": feishu.feishu_enabled(),
        })

    # ------------------------------------------------------------------ 页面：总览
    @app.get("/")
    def index():
        conn = get_db()
        filters = _filter_params_from_args()
        stores = [_mask_store_for_client(s) for s in ops.list_stores(conn, **filters)]
        stats = ops.get_stats(conn)
        regions = ops.list_regions(conn)
        supervisors = [_mask_supervisor_for_client(sp) for sp in ops.list_supervisors(conn, status="all")]
        meta = db.all_meta(conn)
        query_str = urlencode({k: v for k, v in request.args.items() if v})
        return render_template(
            "index.html",
            stores=stores,
            stats=stats,
            regions=regions,
            supervisors=supervisors,
            filters=filters,
            meta=meta,
            query_str=query_str,
        )

    # ------------------------------------------------------------------ 页面：新增门店
    @app.route("/stores/new", methods=["GET", "POST"])
    def store_new():
        denied = _require_edit(as_json=False)
        if denied is not None:
            return denied
        conn = get_db()
        if not _can_create_store(conn):
            abort(403, description="权限不足：当前督导账号尚未绑定负责区域，无法新增门店")
        regions = _filter_regions_for_actor(ops.list_regions(conn), conn)
        supervisors = [_mask_supervisor_for_client(sp) for sp in ops.list_supervisors(conn, status="all")]

        if request.method == "POST":
            _verify_csrf()
            payload = _extract_form_payload(request.form)
            resolved_payload = _restore_store_payload_phones(conn, payload, None)
            reg_denied = _require_region_edit(resolved_payload["region"], as_json=False)
            if reg_denied is not None:
                return reg_denied
            actor_name, actor_display, actor_role = _current_actor()
            actor_label = _resolve_actor_label(conn, actor_name, actor_display)
            try:
                created, warnings = ops.create_store(
                    conn,
                    code=resolved_payload["code"],
                    name=resolved_payload["name"],
                    region=resolved_payload["region"],
                    province=resolved_payload["province"],
                    city=resolved_payload["city"],
                    district=resolved_payload["district"],
                    note=resolved_payload["note"],
                    **{f: resolved_payload[f] for f in ops.STORE_EXT_FIELDS},
                    supervisor=resolved_payload["supervisor"],
                    service_managers=resolved_payload["service_managers"],
                    actor=actor_label,
                    actor_role=actor_role,
                    resolver=app.config["PHONE_RESOLVER"],
                )
                exp_warn = _after_write_export(conn)
                msg = f"已新增门店：{created['code']} {created['name']}{exp_warn}"
                flash(msg, "success")
                for w in warnings:
                    flash(mask_sensitive_text(w), "warning")
                return redirect(f"/stores/{created['code']}", code=303)
            except (ops.ValidationError, ops.ConflictError) as exc:
                flash(mask_sensitive_text(str(exc)), "error")
                masked_mgrs = [
                    {**m, "phone": mask_phone(m.get("phone") or "")}
                    for m in payload["service_managers"]
                ]
                form_vals = {
                    "code": payload["code"],
                    "name": payload["name"],
                    "region": payload["region"],
                    "province": payload["province"],
                    "city": payload["city"],
                    "district": payload["district"],
                    "note": mask_sensitive_text(payload["note"]),
                    **{f: mask_sensitive_text(payload[f] or "") for f in ops.STORE_EXT_FIELDS},
                    "supervisor_name": payload["supervisor"]["name"],
                    "supervisor_phone": mask_phone(payload["supervisor"]["phone"]),
                    "managers": (masked_mgrs + [{"name": "", "phone": "", "open_id": ""}] * 4)[:4],
                }
                return render_template(
                    "store_form.html",
                    mode="create",
                    store=None,
                    form_vals=form_vals,
                    regions=regions,
                    supervisors=supervisors,
                    **_geo_form_context(form_vals),
                ), 400

        empty_vals = _form_values_from_store(None)
        return render_template(
            "store_form.html",
            mode="create",
            store=None,
            form_vals=empty_vals,
            regions=regions,
            supervisors=supervisors,
            **_geo_form_context(empty_vals),
        )

    # ------------------------------------------------------------------ 页面：门店详情
    @app.get("/stores/<code>")
    def store_detail(code: str):
        conn = get_db()
        host_header = request.headers.get("X-Forwarded-Host") or request.host
        store = ops.get_store(conn, code)
        if store is None:
            norm_q = ops.normalize_code(code)
            if norm_q:
                leg_row = conn.execute(
                    "SELECT code FROM stores WHERE UPPER(legacy_code) = ? LIMIT 1",
                    (norm_q,),
                ).fetchone()
                if leg_row is not None:
                    store = ops.get_store(conn, str(leg_row["code"]))
        if store is None:
            missing_code = ops.normalize_code(code) or str(code or "").strip().upper()
            cross_links = build_store_cross_links(
                missing_code,
                current_system="contacts",
                host_header=host_header,
            )
            return render_template(
                "store_detail.html",
                store=None,
                missing_code=missing_code,
                logs=[],
                cross_links=cross_links,
            )
        pmap = _load_phone_name_map(conn)
        logs = [_mask_audit_for_client(lg, pmap) for lg in ops.list_audit_logs(conn, store_code=store["code"], limit=50)]
        cross_links = build_store_cross_links(
            store["code"],
            current_system="contacts",
            host_header=host_header,
        )
        return render_template(
            "store_detail.html",
            store=_mask_store_for_client(store),
            missing_code="",
            logs=logs,
            cross_links=cross_links,
        )

    # ------------------------------------------------------------------ 页面：编辑门店
    @app.route("/stores/<code>/edit", methods=["GET", "POST"])
    def store_edit(code: str):
        denied = _require_edit(as_json=False)
        if denied is not None:
            return denied
        conn = get_db()
        store = ops.get_store(conn, code)
        if store is None:
            abort(404, description=f"未找到门店：{code}")
        reg_denied = _require_region_edit(store["region"], as_json=False)
        if reg_denied is not None:
            return reg_denied
        masked_store = _mask_store_for_client(store)
        regions = _filter_regions_for_actor(ops.list_regions(conn), conn)
        supervisors = [_mask_supervisor_for_client(sp) for sp in ops.list_supervisors(conn, status="all")]

        if request.method == "POST":
            _verify_csrf()
            payload = _extract_form_payload(request.form, partial_ext=True)
            resolved_payload = _restore_store_payload_phones(conn, payload, store)
            target_reg_denied = _require_region_edit(resolved_payload["region"], as_json=False)
            if target_reg_denied is not None:
                return target_reg_denied
            actor_name, actor_display, actor_role = _current_actor()
            actor_label = _resolve_actor_label(conn, actor_name, actor_display)
            try:
                updated, warnings = ops.update_store(
                    conn,
                    store["code"],
                    name=resolved_payload["name"],
                    region=resolved_payload["region"],
                    province=resolved_payload["province"],
                    city=resolved_payload["city"],
                    district=resolved_payload["district"],
                    note=resolved_payload["note"],
                    **{f: resolved_payload[f] for f in ops.STORE_EXT_FIELDS},
                    supervisor=resolved_payload["supervisor"],
                    service_managers=resolved_payload["service_managers"],
                    actor=actor_label,
                    actor_role=actor_role,
                    resolver=app.config["PHONE_RESOLVER"],
                )
                exp_warn = _after_write_export(conn)
                flash(f"已保存门店修改：{updated['code']} {updated['name']}{exp_warn}", "success")
                for w in warnings:
                    flash(mask_sensitive_text(w), "warning")
                return redirect(f"/stores/{updated['code']}", code=303)
            except ops.ValidationError as exc:
                flash(mask_sensitive_text(str(exc)), "error")
                masked_mgrs = [
                    {**m, "phone": mask_phone(m.get("phone") or "")}
                    for m in payload["service_managers"]
                ]
                form_vals = {
                    "code": store["code"],
                    "name": payload["name"],
                    "region": payload["region"],
                    "province": payload["province"],
                    "city": payload["city"],
                    "district": payload["district"],
                    "note": mask_sensitive_text(payload["note"]),
                    **{
                        f: mask_sensitive_text(
                            payload[f] if payload[f] is not None else str(masked_store.get(f) or "")
                        )
                        for f in ops.STORE_EXT_FIELDS
                    },
                    "supervisor_name": payload["supervisor"]["name"],
                    "supervisor_phone": mask_phone(payload["supervisor"]["phone"]),
                    "supervisor_open_id": store["supervisor"]["open_id"],
                    "managers": (masked_mgrs + [{"name": "", "phone": "", "open_id": ""}] * 4)[:4],
                }
                return render_template(
                    "store_form.html",
                    mode="edit",
                    store=masked_store,
                    form_vals=form_vals,
                    regions=regions,
                    supervisors=supervisors,
                    **_geo_form_context(form_vals),
                ), 400

        init_vals = _form_values_from_store(masked_store)
        return render_template(
            "store_form.html",
            mode="edit",
            store=masked_store,
            form_vals=init_vals,
            regions=regions,
            supervisors=supervisors,
            **_geo_form_context(init_vals),
        )

    # ------------------------------------------------------------------ 动作：退网 / 恢复 / 补全飞书 ID
    @app.post("/stores/<code>/retire")
    def store_retire(code: str):
        denied = _require_edit(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        existing = ops.get_store(conn, code)
        if existing is not None:
            reg_denied = _require_region_edit(existing["region"], as_json=False)
            if reg_denied is not None:
                return reg_denied
        reason = (request.form.get("reason") or "").strip()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated = ops.retire_store(conn, code, reason=reason, actor=actor_label, actor_role=actor_role)
            exp_warn = _after_write_export(conn)
            flash(f"门店 {updated['code']} {updated['name']} 已标记退网{exp_warn}", "success")
        except (ops.NotFoundError, ops.ValidationError, ops.ConflictError) as exc:
            flash(mask_sensitive_text(str(exc)), "error")
        fallback = f"/stores/{ops.normalize_code(code)}"
        return redirect(_safe_next_url(request.form.get("next"), fallback), code=303)

    @app.post("/stores/<code>/restore")
    def store_restore(code: str):
        denied = _require_edit(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        existing = ops.get_store(conn, code)
        if existing is not None:
            reg_denied = _require_region_edit(existing["region"], as_json=False)
            if reg_denied is not None:
                return reg_denied
        reason = (request.form.get("reason") or "").strip()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated = ops.restore_store(conn, code, reason=reason, actor=actor_label, actor_role=actor_role)
            exp_warn = _after_write_export(conn)
            flash(f"门店 {updated['code']} {updated['name']} 已恢复在网{exp_warn}", "success")
        except (ops.NotFoundError, ops.ValidationError, ops.ConflictError) as exc:
            flash(mask_sensitive_text(str(exc)), "error")
        fallback = f"/stores/{ops.normalize_code(code)}"
        return redirect(_safe_next_url(request.form.get("next"), fallback), code=303)

    @app.post("/actions/resolve-open-ids")
    def action_resolve_open_ids():
        denied = _require_admin(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            res = ops.resolve_missing_open_ids(
                conn,
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            exp_warn = _after_write_export(conn)
            flash(res["message"] + exp_warn, "success")
        except Exception as exc:  # noqa: BLE001
            flash(f"同步飞书账号失败：{mask_sensitive_text(str(exc))}", "error")
        return redirect("/", code=303)

    # ------------------------------------------------------------------ 页面：督导汇总与超级管理员变更 / 变更记录
    @app.get("/supervisors")
    def supervisors_page():
        conn = get_db()
        status = _clean_status(request.args.get("status"))
        supervisors = [_mask_supervisor_for_client(sp) for sp in ops.list_supervisors(conn, status=status)]
        all_source = supervisors if status == "active" else [
            _mask_supervisor_for_client(sp) for sp in ops.list_supervisors(conn, status="active")
        ]
        all_supervisors = [
            sp for sp in all_source if sp.get("managed") and sp.get("id") is not None
        ]
        regions = ops.list_regions(conn, include_standard=True)
        region_owners: dict[str, str] = {}
        active_count_by_id: dict[int, int] = {}
        for sp in all_supervisors:
            active_count_by_id[int(sp["id"])] = int(sp.get("store_count") or 0)
            for r in sp.get("managed_regions") or []:
                region_owners[r] = sp["name"]
        supervisors_modal_data = [
            {
                "id": sp["id"],
                "name": sp["name"],
                "phone": mask_phone(sp.get("phone") or ""),
                "managed_regions": sp.get("managed_regions", []),
                "regions": sp.get("regions", []),
                "note": mask_sensitive_text(sp.get("note") or ""),
                "store_count": active_count_by_id.get(int(sp["id"]), int(sp.get("store_count") or 0)),
            }
            for sp in supervisors
            if sp.get("id") is not None
        ]
        stats = ops.get_stats(conn)
        todo_settings = ops.get_todo_settings(conn)
        return render_template(
            "supervisors.html",
            supervisors=supervisors,
            all_supervisors=all_supervisors,
            supervisors_modal_data=supervisors_modal_data,
            regions=regions,
            region_owners=region_owners,
            stats=stats,
            todo_settings=todo_settings,
            status=status,
        )

    @app.post("/supervisors/todo-settings")
    def supervisor_todo_settings():
        denied = _require_admin(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        status = _clean_status(request.form.get("status"))
        todo_for_supervisor = bool(request.form.get("todo_for_supervisor"))
        todo_for_store = bool(request.form.get("todo_for_store"))
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        updated = ops.update_todo_settings(
            conn,
            todo_for_supervisor=todo_for_supervisor,
            todo_for_store=todo_for_store,
            actor=actor_label,
            actor_role=actor_role,
        )
        _sync_todo_flags_to_notify_store(
            updated["todo_for_supervisor"],
            updated["todo_for_store"],
            actor=actor_label,
        )
        flash(
            f"已保存飞书待办配置：督导{'开启' if updated['todo_for_supervisor'] else '关闭'}，"
            f"门店联络人{'开启' if updated['todo_for_store'] else '关闭'}",
            "success",
        )
        return redirect(f"/supervisors?status={status}", code=303)

    @app.post("/supervisors/new")
    def supervisor_create():
        denied = _require_admin(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        status = _clean_status(request.form.get("status"))
        name = (request.form.get("name") or "").strip()
        phone = (request.form.get("phone") or "").strip()
        regions = _parse_regions_form(request.form)
        note = (request.form.get("note") or "").strip()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            created, warnings, meta_info = ops.create_supervisor(
                conn,
                name=name,
                phone=phone,
                regions=regions,
                note=note,
                sync_stores=True,
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            exp_warn = _after_write_export(conn)
            parts = [f"已新增督导：{created['name']}"]
            if meta_info.get("updated_stores"):
                parts.append(f"已同步更新 {meta_info['updated_stores']} 家在网门店")
            reassigned = meta_info.get("reassigned_regions") or {}
            if reassigned:
                detail = "、".join(f"{r}（原：{old}）" for r, old in reassigned.items())
                parts.append(f"接管区域：{detail}")
            flash("，".join(parts) + exp_warn, "success")
            for w in warnings:
                flash(mask_sensitive_text(w), "warning")
        except (ops.ValidationError, ops.ConflictError) as exc:
            flash(mask_sensitive_text(str(exc)), "error")
        return redirect(f"/supervisors?status={status}", code=303)

    @app.post("/supervisors/<int:sup_id>/edit")
    def supervisor_edit(sup_id: int):
        denied = _require_admin(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        status = _clean_status(request.form.get("status"))
        name = (request.form.get("name") or "").strip()
        raw_phone = (request.form.get("phone") or "").strip()
        existing_sup = ops.get_supervisor(conn, sup_id)
        phone = _restore_masked_supervisor_phone(
            conn,
            raw_phone,
            existing_phone=str((existing_sup or {}).get("phone") or ""),
            supervisor_name=str((existing_sup or {}).get("name") or name),
        )
        regions = _parse_regions_form(request.form)
        note = (request.form.get("note") or "").strip()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated, warnings, meta_info = ops.update_supervisor(
                conn,
                sup_id,
                name=name,
                phone=phone,
                regions=regions,
                note=note,
                sync_stores=True,
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            exp_warn = _after_write_export(conn)
            parts = [f"已保存督导修改：{updated['name']}"]
            if meta_info.get("updated_stores"):
                parts.append(f"同步更新 {meta_info['updated_stores']} 家在网门店")
            if meta_info.get("cleared_stores"):
                parts.append(f"移出 {meta_info['cleared_stores']} 家原区域门店")
            reassigned = meta_info.get("reassigned_regions") or {}
            if reassigned:
                detail = "、".join(f"{r}（原：{old}）" for r, old in reassigned.items())
                parts.append(f"接管区域：{detail}")
            flash("，".join(parts) + exp_warn, "success")
            for w in warnings:
                flash(mask_sensitive_text(w), "warning")
        except (ops.NotFoundError, ops.ValidationError, ops.ConflictError) as exc:
            flash(mask_sensitive_text(str(exc)), "error")
        return redirect(f"/supervisors?status={status}", code=303)

    @app.post("/supervisors/<int:sup_id>/delete")
    def supervisor_delete(sup_id: int):
        denied = _require_admin(as_json=False)
        if denied is not None:
            return denied
        _verify_csrf()
        conn = get_db()
        status = _clean_status(request.form.get("status"))
        raw_transfer = (request.form.get("transfer_to_id") or "").strip()
        transfer_to_id: int | None = None
        if raw_transfer:
            try:
                transfer_to_id = int(raw_transfer)
            except ValueError:
                flash("移交目标督导参数无效", "error")
                return redirect(f"/supervisors?status={status}", code=303)
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            res = ops.delete_supervisor(
                conn,
                sup_id,
                transfer_to_id=transfer_to_id,
                actor=actor_label,
                actor_role=actor_role,
            )
            exp_warn = _after_write_export(conn)
            deleted_name = (res.get("deleted") or {}).get("name") or f"#{sup_id}"
            affected = int(res.get("affected_stores") or 0)
            transferred_to = str(res.get("transferred_to") or "").strip()
            if transferred_to:
                flash(
                    f"已删除督导「{deleted_name}」，名下区域及 {affected} 家在网门店已移交至「{transferred_to}」{exp_warn}",
                    "success",
                )
            else:
                flash(
                    f"已删除督导「{deleted_name}」，已清理 {affected} 家在网门店的督导配置{exp_warn}",
                    "success",
                )
        except (ops.NotFoundError, ops.ValidationError, ops.ConflictError) as exc:
            flash(str(exc), "error")
        return redirect(f"/supervisors?status={status}", code=303)

    @app.get("/audit")
    def audit_page():
        conn = get_db()
        store_code = (request.args.get("store_code") or "").strip()
        action = (request.args.get("action") or "").strip()
        actor = (request.args.get("actor") or "").strip()
        pmap = _load_phone_name_map(conn)
        logs = [
            _mask_audit_for_client(lg, pmap)
            for lg in ops.list_audit_logs(conn, store_code=store_code, action=action, actor=actor, limit=200)
        ]
        return render_template(
            "audit.html",
            logs=logs,
            filters={"store_code": store_code, "action": action, "actor": actor},
        )

    # ------------------------------------------------------------------ 导出 Excel / CSV（手机号与 18 位身份证号统一脱敏）
    def _export_rows(stores: list[dict[str, Any]]) -> tuple[list[str], list[list[str]]]:
        headers = [
            "店代码", "店名称", "门店全称", "门店类型", "门店功能",
            "状态", "区域", "门店省", "门店市", "门店区", "门店地址",
            "门店邮箱", "入网时间", "原代码", "原门店名称",
            "技术支援", "技术大区", "技术援助区域",
            "督导", "督导手机号",
            "门店售后业务负责人 1", "售后业务负责人手机号 1",
            "门店售后业务负责人 2", "售后业务负责人手机号 2",
            "门店售后业务负责人 3", "售后业务负责人手机号 3",
            "门店售后业务负责人 4", "售后业务负责人手机号 4",
            "退网时间", "退网原因", "备注",
        ]
        rows = []
        for s in stores:
            mgrs = s["service_managers"]
            slot_vals: list[str] = []
            for idx in range(4):
                if idx < len(mgrs):
                    slot_vals.extend([mgrs[idx]["name"], mask_phone(mgrs[idx]["phone"])])
                else:
                    slot_vals.extend(["", ""])
            rows.append([
                s["code"],
                s["name"],
                mask_sensitive_text(s.get("full_name") or ""),
                s.get("store_type") or "",
                s.get("store_func") or "",
                "在网" if s["status"] == "active" else "已退网",
                s["region"],
                s["province"],
                s["city"],
                s["district"],
                mask_sensitive_text(s.get("address") or ""),
                mask_sensitive_text(s.get("email") or ""),
                s.get("joined_at") or "",
                s.get("legacy_code") or "",
                mask_sensitive_text(s.get("legacy_name") or ""),
                mask_sensitive_text(s.get("tech_support") or ""),
                mask_sensitive_text(s.get("tech_director") or ""),
                mask_sensitive_text(s.get("tech_region") or ""),
                s["supervisor"]["name"],
                mask_phone(s["supervisor"]["phone"]),
                *slot_vals,
                s["retired_at"],
                mask_sensitive_text(s["retired_reason"]),
                mask_sensitive_text(s["note"]),
            ])
        return headers, rows

    @app.get("/export.xlsx")
    def export_xlsx():
        conn = get_db()
        filters = _filter_params_from_args()
        stores = ops.list_stores(conn, **filters)
        headers, rows = _export_rows(stores)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "兰芯联络人"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        ts = config.now_beijing().replace("-", "").replace(":", "").replace(" ", "_")
        return Response(
            buf.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="lanxin-contacts-{ts}.xlsx"'},
        )

    @app.get("/export.csv")
    def export_csv():
        conn = get_db()
        filters = _filter_params_from_args()
        stores = ops.list_stores(conn, **filters)
        headers, rows = _export_rows(stores)
        buf = io.StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(headers)
        writer.writerows(rows)
        ts = config.now_beijing().replace("-", "").replace(":", "").replace(" ", "_")
        return Response(
            buf.getvalue().encode("utf-8"),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="lanxin-contacts-{ts}.csv"'},
        )

    # ------------------------------------------------------------------ REST API /api/v1/*
    @app.get("/api/v1/directory")
    def api_directory():
        conn = get_db()
        include_retired = request.args.get("include_retired") in ("1", "true", "yes")
        payload = export.build_directory_payload(conn, include_retired=include_retired)
        if not _is_service_token_request():
            payload = {
                **payload,
                "stores": [_mask_store_for_client(s) for s in (payload.get("stores") or [])],
            }
        return jsonify(payload)

    @app.get("/api/v1/stores")
    def api_stores_list():
        conn = get_db()
        filters = _filter_params_from_args()
        items = [_mask_store_for_client(s) for s in ops.list_stores(conn, **filters)]
        return jsonify({
            "ok": True,
            "source": "lanxin-contacts",
            "total": len(items),
            "stores": items,
            "items": items,
        })

    @app.get("/api/v1/stores/<code>")
    def api_store_get(code: str):
        conn = get_db()
        store = ops.get_store(conn, code)
        if store is None:
            return jsonify({"ok": False, "error": "not_found", "message": f"未找到门店：{code}"}), 404
        return jsonify({"ok": True, "store": _mask_store_for_client(store)})

    @app.post("/api/v1/stores")
    def api_store_create():
        denied = _require_edit(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
        conn = get_db()
        resolved = _restore_store_payload_phones(conn, data, None)
        reg_denied = _require_region_edit(str(resolved.get("region") or ""), as_json=True)
        if reg_denied is not None:
            return reg_denied
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            created, warnings = ops.create_store(
                conn,
                code=resolved.get("code", ""),
                name=resolved.get("name", ""),
                region=resolved.get("region", ""),
                province=resolved.get("province", ""),
                city=resolved.get("city", ""),
                district=resolved.get("district", ""),
                note=resolved.get("note", ""),
                **{f: resolved.get(f, "") for f in ops.STORE_EXT_FIELDS},
                supervisor=resolved.get("supervisor"),
                service_managers=resolved.get("service_managers"),
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            _after_write_export(conn)
            return jsonify({
                "ok": True,
                "store": _mask_store_for_client(created),
                "warnings": [mask_sensitive_text(w) for w in warnings],
            }), 201
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400
        except ops.ConflictError as exc:
            return jsonify({"ok": False, "error": "conflict", "message": mask_sensitive_text(str(exc))}), 409

    @app.route("/api/v1/stores/<code>", methods=["PUT", "PATCH"])
    def api_store_update(code: str):
        denied = _require_edit(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
        conn = get_db()
        existing = ops.get_store(conn, code)
        if existing is None:
            return jsonify({"ok": False, "error": "not_found", "message": f"未找到门店：{code}"}), 404
        reg_denied = _require_region_edit(existing["region"], as_json=True)
        if reg_denied is not None:
            return reg_denied
        resolved = _restore_store_payload_phones(conn, data, existing)
        target_reg_denied = _require_region_edit(str(resolved.get("region", existing["region"]) or ""), as_json=True)
        if target_reg_denied is not None:
            return target_reg_denied
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated, warnings = ops.update_store(
                conn,
                existing["code"],
                name=resolved.get("name", existing["name"]),
                region=resolved.get("region", existing["region"]),
                province=resolved.get("province", existing["province"]),
                city=resolved.get("city", existing["city"]),
                district=resolved.get("district", existing["district"]),
                note=resolved.get("note", existing["note"]),
                **{
                    f: resolved[f] if f in resolved else None
                    for f in ops.STORE_EXT_FIELDS
                },
                supervisor=resolved.get("supervisor", existing["supervisor"]),
                service_managers=resolved.get("service_managers", existing["service_managers"]),
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            _after_write_export(conn)
            return jsonify({
                "ok": True,
                "store": _mask_store_for_client(updated),
                "warnings": [mask_sensitive_text(w) for w in warnings],
            })
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400

    @app.post("/api/v1/stores/<code>/retire")
    def api_store_retire(code: str):
        denied = _require_edit(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True) or {}
        conn = get_db()
        existing = ops.get_store(conn, code)
        if existing is not None:
            reg_denied = _require_region_edit(existing["region"], as_json=True)
            if reg_denied is not None:
                return reg_denied
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated = ops.retire_store(
                conn,
                code,
                reason=str(data.get("reason") or ""),
                actor=actor_label,
                actor_role=actor_role,
            )
            _after_write_export(conn)
            return jsonify({"ok": True, "store": _mask_store_for_client(updated)})
        except ops.NotFoundError as exc:
            return jsonify({"ok": False, "error": "not_found", "message": mask_sensitive_text(str(exc))}), 404
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400
        except ops.ConflictError as exc:
            return jsonify({"ok": False, "error": "conflict", "message": mask_sensitive_text(str(exc))}), 409

    @app.post("/api/v1/stores/<code>/restore")
    def api_store_restore(code: str):
        denied = _require_edit(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True) or {}
        conn = get_db()
        existing = ops.get_store(conn, code)
        if existing is not None:
            reg_denied = _require_region_edit(existing["region"], as_json=True)
            if reg_denied is not None:
                return reg_denied
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            updated = ops.restore_store(
                conn,
                code,
                reason=str(data.get("reason") or ""),
                actor=actor_label,
                actor_role=actor_role,
            )
            _after_write_export(conn)
            return jsonify({"ok": True, "store": _mask_store_for_client(updated)})
        except ops.NotFoundError as exc:
            return jsonify({"ok": False, "error": "not_found", "message": mask_sensitive_text(str(exc))}), 404
        except ops.ConflictError as exc:
            return jsonify({"ok": False, "error": "conflict", "message": mask_sensitive_text(str(exc))}), 409

    @app.get("/api/v1/supervisors")
    def api_supervisors():
        conn = get_db()
        status = _clean_status(request.args.get("status"))
        items = ops.list_supervisors(conn, status=status)
        return jsonify({
            "ok": True,
            "total": len(items),
            "supervisors": [
                {
                    "id": item.get("id"),
                    "managed": bool(item.get("managed")),
                    "name": item["name"],
                    "phone": mask_phone(item.get("phone") or ""),
                    "open_id": item["open_id"],
                    "note": mask_sensitive_text(item.get("note", "")),
                    "managed_regions": item.get("managed_regions", []),
                    "regions": item["regions"],
                    "store_count": item["store_count"],
                    "stores": [
                        {"code": s["code"], "name": s["name"], "region": s["region"]}
                        for s in item["stores"]
                    ],
                }
                for item in items
            ],
        })

    @app.post("/api/v1/supervisors")
    def api_supervisor_create():
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
        conn = get_db()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            regions = _parse_regions_json(data.get("regions")) if "regions" in data else []
            created, warnings, meta_info = ops.create_supervisor(
                conn,
                name=str(data.get("name") or ""),
                phone=str(data.get("phone") or ""),
                regions=regions,
                note=str(data.get("note") or ""),
                sync_stores=bool(data.get("sync_stores", True)),
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            _after_write_export(conn)
            return jsonify({
                "ok": True,
                "supervisor": _mask_supervisor_for_client(created),
                "warnings": [mask_sensitive_text(w) for w in warnings],
                **meta_info,
            }), 201
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400
        except ops.ConflictError as exc:
            return jsonify({"ok": False, "error": "conflict", "message": mask_sensitive_text(str(exc))}), 409

    @app.route("/api/v1/supervisors/<int:sup_id>", methods=["PUT", "PATCH"])
    def api_supervisor_update(sup_id: int):
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
        conn = get_db()
        existing = ops.get_supervisor(conn, sup_id)
        if existing is None:
            return jsonify({"ok": False, "error": "not_found", "message": f"未找到督导：{sup_id}"}), 404
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            regions = (
                _parse_regions_json(data.get("regions"))
                if "regions" in data
                else list(existing.get("managed_regions") or [])
            )
            raw_phone = str(data.get("phone", existing["phone"]) or "")
            resolved_phone = _restore_masked_supervisor_phone(
                conn,
                raw_phone,
                existing_phone=str(existing.get("phone") or ""),
                supervisor_name=str(existing.get("name") or ""),
            )
            updated, warnings, meta_info = ops.update_supervisor(
                conn,
                sup_id,
                name=str(data.get("name", existing["name"]) or ""),
                phone=resolved_phone,
                regions=regions,
                note=str(data.get("note", existing.get("note", "")) or ""),
                sync_stores=bool(data.get("sync_stores", True)),
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            _after_write_export(conn)
            return jsonify({
                "ok": True,
                "supervisor": _mask_supervisor_for_client(updated),
                "warnings": [mask_sensitive_text(w) for w in warnings],
                **meta_info,
            })
        except ops.NotFoundError as exc:
            return jsonify({"ok": False, "error": "not_found", "message": mask_sensitive_text(str(exc))}), 404
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400
        except ops.ConflictError as exc:
            return jsonify({"ok": False, "error": "conflict", "message": mask_sensitive_text(str(exc))}), 409

    @app.delete("/api/v1/supervisors/<int:sup_id>")
    def api_supervisor_delete(sup_id: int):
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        raw_transfer: Any = None
        if isinstance(data, dict) and "transfer_to_id" in data:
            raw_transfer = data.get("transfer_to_id")
        elif "transfer_to_id" in request.args:
            raw_transfer = request.args.get("transfer_to_id")
        transfer_to_id: int | None = None
        if raw_transfer not in (None, ""):
            try:
                transfer_to_id = int(raw_transfer)
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "validation_error", "message": "移交目标督导参数无效"}), 400
        conn = get_db()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            res = ops.delete_supervisor(
                conn,
                sup_id,
                transfer_to_id=transfer_to_id,
                actor=actor_label,
                actor_role=actor_role,
            )
            _after_write_export(conn)
            safe_res = dict(res)
            if isinstance(safe_res.get("deleted"), dict):
                safe_res["deleted"] = _mask_supervisor_for_client(safe_res["deleted"])
            return jsonify({"ok": True, **safe_res})
        except ops.NotFoundError as exc:
            return jsonify({"ok": False, "error": "not_found", "message": mask_sensitive_text(str(exc))}), 404
        except ops.ValidationError as exc:
            return jsonify({"ok": False, "error": "validation_error", "message": mask_sensitive_text(str(exc))}), 400

    @app.get("/api/v1/todo-settings")
    def api_todo_settings_get():
        conn = get_db()
        return jsonify({"ok": True, **ops.get_todo_settings(conn)})

    @app.post("/api/v1/todo-settings")
    def api_todo_settings_update():
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_request", "message": "请求参数格式不正确"}), 400
        conn = get_db()
        current = ops.get_todo_settings(conn)
        sup_flag = (
            ops._parse_meta_bool(data.get("todo_for_supervisor"), current["todo_for_supervisor"])
            if "todo_for_supervisor" in data
            else current["todo_for_supervisor"]
        )
        store_flag = (
            ops._parse_meta_bool(data.get("todo_for_store"), current["todo_for_store"])
            if "todo_for_store" in data
            else current["todo_for_store"]
        )
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        updated = ops.update_todo_settings(
            conn,
            todo_for_supervisor=sup_flag,
            todo_for_store=store_flag,
            actor=actor_label,
            actor_role=actor_role,
        )
        _sync_todo_flags_to_notify_store(
            updated["todo_for_supervisor"],
            updated["todo_for_store"],
            actor=actor_label,
        )
        return jsonify({"ok": True, **updated})

    @app.get("/api/v1/audit")
    def api_audit():
        conn = get_db()
        pmap = _load_phone_name_map(conn)
        logs = [
            _mask_audit_for_client(lg, pmap)
            for lg in ops.list_audit_logs(
                conn,
                store_code=(request.args.get("store_code") or "").strip(),
                action=(request.args.get("action") or "").strip(),
                actor=(request.args.get("actor") or "").strip(),
                limit=int(request.args.get("limit") or 100),
            )
        ]
        return jsonify({"ok": True, "total": len(logs), "logs": logs})

    @app.post("/api/v1/webhooks/bitable-sync")
    def api_webhook_bitable_sync():
        expected = webhook.configured_webhook_token(app.config.get("BITABLE_WEBHOOK_TOKEN"))
        if not expected:
            return jsonify({"ok": False, "error": "webhook_disabled", "message": "多维表格实时同步未启用"}), 503
        provided = webhook.extract_request_token(request.headers)
        if not webhook.verify_webhook_token(provided, expected):
            return jsonify({"ok": False, "error": "unauthorized", "message": "Webhook 凭证校验失败"}), 401
        payload = request.get_json(silent=True)
        sched = webhook_scheduler.schedule(payload if isinstance(payload, dict) else {})
        return jsonify({"ok": True, **sched}), 202

    @app.get("/api/v1/webhooks/bitable-sync/status")
    def api_webhook_bitable_status():
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        expected = webhook.configured_webhook_token(app.config.get("BITABLE_WEBHOOK_TOKEN"))
        return jsonify({"ok": True, "enabled": bool(expected), **webhook_scheduler.status()})

    @app.post("/api/v1/resolve-open-ids")
    def api_resolve_open_ids():
        denied = _require_admin(as_json=True)
        if denied is not None:
            return denied
        conn = get_db()
        actor_name, actor_display, actor_role = _current_actor()
        actor_label = _resolve_actor_label(conn, actor_name, actor_display)
        try:
            res = ops.resolve_missing_open_ids(
                conn,
                actor=actor_label,
                actor_role=actor_role,
                resolver=app.config["PHONE_RESOLVER"],
            )
            _after_write_export(conn)
            return jsonify({"ok": True, **res})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": "feishu_error", "message": mask_sensitive_text(str(exc))}), 502

    # ------------------------------------------------------------------ LanClaw 统一通知管理
    def _sync_todo_flags_to_notify_store(todo_for_supervisor: bool, todo_for_store: bool, *, actor: str) -> None:
        store = app.extensions.get("lanclaw_notify_store")
        if store is None or app.config.get("_HC_SYNCING_TODO"):
            return
        app.config["_HC_SYNCING_TODO"] = True
        try:
            store.sync_from_todo_flags(todo_for_supervisor, todo_for_store, actor=actor)
        except Exception:  # noqa: BLE001
            pass
        finally:
            app.config["_HC_SYNCING_TODO"] = False

    try:
        from lanxin_auth.lanclaw import NotifyConfigStore as _HcNotifyStore
        from lanxin_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

        notify_rules_path = config.notify_rules_path(app.config["CONTACTS_DB"])

        def _sync_contacts_todo_settings(rules: list[dict[str, Any]]) -> None:
            if app.config.get("_HC_SYNCING_TODO"):
                return
            app.config["_HC_SYNCING_TODO"] = True
            try:
                flags = notify_store.derive_todo_flags("contact_incomplete_patrol")
                conn = get_db()
                actor_name, actor_display, actor_role = _current_actor()
                actor_label = _resolve_actor_label(conn, actor_name, actor_display)
                ops.update_todo_settings(
                    conn,
                    todo_for_supervisor=flags["todo_for_supervisor"],
                    todo_for_store=flags["todo_for_store"],
                    actor=actor_label,
                    actor_role=actor_role,
                )
            except Exception:  # noqa: BLE001
                pass
            finally:
                app.config["_HC_SYNCING_TODO"] = False

        notify_store = _HcNotifyStore("contacts", notify_rules_path, on_change=_sync_contacts_todo_settings)
        app.extensions["lanclaw_notify_store"] = notify_store

        _hc_register_routes(
            app,
            notify_store,
            render_page=lambda panel_html: render_template("notifications.html", notify_panel_html=panel_html),
            can_edit_fn=_is_admin,
            actor_fn=lambda: _resolve_actor_label(get_db(), *_current_actor()[:2]),
        )
    except Exception:  # noqa: BLE001
        pass

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="启动兰芯联络人 Web 服务")
    parser.add_argument("--host", default=os.getenv("CONTACTS_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CONTACTS_PORT", "9015")))
    parser.add_argument("--db", default=None)
    parser.add_argument("--export", default=None)
    args = parser.parse_args()
    app = create_app(db_file=args.db, export_file=args.export)
    app.run(host=args.host, port=args.port, debug=False, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
