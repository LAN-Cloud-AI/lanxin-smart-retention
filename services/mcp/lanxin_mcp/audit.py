"""异步安全的 JSONL 审计写入（0600、拒绝符号链接、结构化白名单，绝不记录明文凭据）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import re
import stat
import threading
from typing import Any

from .masking import is_id_card_col, mask_account, mask_id_card, mask_phone, mask_sensitive_text

try:
    from zoneinfo import ZoneInfo
    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - 极端环境兜底
    SHANGHAI_TZ = timezone(timedelta(hours=8))

logger = logging.getLogger(__name__)
_write_lock = threading.Lock()

_SENSITIVE_WORDS = (
    "token", "secret", "password", "passwd", "authorization", "cookie",
    "credential", "api_key", "apikey", "private_key", "jwt", "bearer",
    "session", "signature", "refresh", "access_key",
)
_JWT_RE = re.compile(r"^[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}$")
_JWT_FIND_RE = re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
_PHONE_FIND_RE = re.compile(r"(?<![0-9A-Za-z*])\d{7,}(?![0-9A-Za-z*])")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_KV_SECRET_RE = re.compile(
    r"(?i)\b([\w.-]*(?:token|secret|password|passwd|authorization|cookie|credential|"
    r"api[_-]?key|private[_-]?key|jwt|session)[\w.-]*)\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_OPAQUE_TOKEN_RE = re.compile(r"(?i)\b(?:ou_|sk-|ghp_|xox[baprs]-)[A-Za-z0-9_-]{6,}")

_FREE_ARGS = frozenset({"region", "province", "supervisor", "q", "store", "vin", "code_or_name"})
_TEXT_ARGS = frozenset({
    "table_key", "date", "region_mode", "dataset", "status", "indicator", "role",
    "date_from", "date_to", "vip_level", "series", "customer_category",
})
_INT_ARGS = frozenset({"limit", "offset"})
_BOOL_ARGS = frozenset({"active_only"})

TOOL_ARG_SCHEMAS: dict[str, dict[str, str]] = {
    "whoami": {},
    "list_stores": {
        "region": "free", "province": "free", "supervisor": "free", "q": "free",
        "active_only": "bool",
    },
    "get_store": {"code_or_name": "free"},
    "list_supervisors": {},
    "report_snapshots": {"limit": "int"},
    "report_summary": {"table_key": "text", "date": "text", "region_mode": "text"},
    "report_detail": {
        "dataset": "text", "date": "text", "region": "free", "store": "free",
        "q": "free", "limit": "int", "offset": "int",
    },
    "report_exemptions": {
        "status": "text", "store": "free", "region": "free", "indicator": "text",
        "limit": "int", "offset": "int",
    },
    "nss_status": {},
    "nss_sent_log": {
        "store": "free", "vin": "free", "date_from": "text", "date_to": "text",
        "limit": "int", "offset": "int",
    },
    "nss_weekly_reports": {"limit": "int"},
    "vip_status": {},
    "vip_customers": {
        "vip_level": "text", "series": "text", "customer_category": "text",
        "q": "free", "limit": "int", "offset": "int",
    },
    "vip_recipients": {"region": "free", "role": "text"},
    "get_store_profile": {"store_code": "free", "q": "free", "limit": "int", "offset": "int"},
    "get_vehicle_profile": {"vin": "free"},
    "get_owner_profile": {"owner_id": "free", "q": "free", "limit": "int", "offset": "int"},
    "list_user_cohorts": {"entity_type": "text", "cohort_id": "text", "limit": "int", "offset": "int"},
    "list_store_mappings": {"status": "text", "q": "free", "limit": "int", "offset": "int"},
    "accident_summary": {"overdue_days": "int"},
    "accident_orders": {
        "store": "free", "region": "free", "overdue_only": "bool", "overdue_days": "int",
        "q": "free", "limit": "int", "offset": "int",
    },
    "cleaner_summary": {"days": "int"},
    "cleaner_groups": {
        "store": "free", "region": "free", "in_robot": "bool", "q": "free",
        "limit": "int", "offset": "int",
    },
    "lanclaw_overview": {"days": "int"},
    "lanclaw_logs": {
        "system": "text", "channel": "text", "status": "text",
        "date_from": "text", "date_to": "text", "q": "free", "limit": "int", "offset": "int",
    },
    "dms_sync_status": {},
    "hub_list_announcements": {"only_unread": "bool", "status": "text", "limit": "int"},
    "hub_get_announcement": {"announcement_id": "int"},
    "hub_list_access_requests": {"status": "text", "limit": "int"},
    # 超级管理员写工具（内容类字段仅记形状/脱敏，绝不记明文凭据或手机号）
    "admin_publish_announcement": {
        "title": "free", "content_html": "free", "target_type": "text",
        "is_pinned": "bool", "require_popup": "bool", "push_feishu": "bool",
        "status": "text", "announcement_id": "int",
    },
    "admin_recall_announcement": {"announcement_id": "int", "action": "text", "is_pinned": "bool"},
    "admin_review_access_request": {"request_id": "int", "decision": "text", "note": "free"},
    "admin_update_account_permissions": {"username": "free", "level": "text", "use_template_apps": "bool"},
    "admin_review_report_exemption": {"action": "text", "comment": "free", "effective_from": "text", "expires_at": "text"},
    "admin_update_store_contact": {"store_code": "text", "name": "free", "region": "text", "note": "free"},
    "admin_set_store_mapping": {"raw_name": "free", "target_code": "text", "status": "text", "note": "free"},
    "admin_create_cohort": {"name": "free", "description": "free", "color": "text"},
    "admin_assign_wecom_group": {"room_id": "free", "target_code": "text", "status": "text", "note": "free"},
    "admin_send_lanclaw_message": {
        "title": "free", "text": "free", "system_id": "text", "channel": "text",
        "recipient_name": "free", "phone": "free", "open_id": "free", "dry_run": "bool",
    },
}


def now_iso() -> str:
    return datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")


def _truncate(text: str, limit: int = 120) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"...(截断,原长{len(text)})"


def _is_sensitive_key(key: str) -> bool:
    k = str(key).lower()
    return any(word in k for word in _SENSITIVE_WORDS)


def _shape_summary(value: Any) -> dict[str, Any]:
    """只记录未知/复杂值的类型与长度/数量，不记录原文。"""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "bool"}
    if isinstance(value, (int, float)):
        return {"type": "number", "length": len(str(abs(value)))}
    if isinstance(value, str):
        return {"type": "str", "length": len(value)}
    if isinstance(value, dict):
        return {"type": "dict", "count": len(value)}
    if isinstance(value, (list, tuple, set)):
        return {"type": "list", "count": len(value)}
    return {"type": type(value).__name__, "length": len(str(value))}


def _sanitize_text_value(value: str, limit: int = 80) -> str:
    text = value
    if _JWT_RE.match(text.strip()):
        return "[redacted-jwt]"
    text = _JWT_FIND_RE.sub("[redacted-jwt]", text)
    text = _BEARER_RE.sub(r"\1 [redacted]", text)
    text = _KV_SECRET_RE.sub(r"\1=***", text)
    text = _OPAQUE_TOKEN_RE.sub("[redacted]", text)
    text = mask_sensitive_text(text)
    text = _PHONE_FIND_RE.sub(lambda m: str(mask_phone(m.group(0))), text)
    return _truncate(text, limit)


def _sanitize_text(key: str, value: str) -> str:
    k = key.lower()
    if _JWT_RE.match(value.strip()):
        return "[redacted-jwt]"
    if is_id_card_col(key):
        return str(mask_id_card(value))
    if "phone" in k or "手机" in k or "电话" in k:
        return str(mask_phone(value))
    if "name" in k or "姓名" in k:
        return str(mask_phone(value)) if mask_phone(value) != value else _truncate(mask_sensitive_text(value), 40)
    return _sanitize_text_value(value)


def _sanitize_value(key: str, value: Any, depth: int = 0) -> Any:
    if depth > 2:
        return _shape_summary(value)
    if isinstance(value, str):
        return _sanitize_text(key, value)
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return {"type": "number", "length": len(str(abs(value)))}
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= 20:
                out["__truncated__"] = True
                break
            ks = str(k)
            if _is_sensitive_key(ks):
                out[ks] = "***"
            else:
                out[ks] = _sanitize_value(ks, v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(key, item, depth + 1) for item in list(value)[:20]]
    return _shape_summary(value)


def summarize_error(error: Any) -> str:
    """错误摘要：去除疑似 JWT/凭据/手机号/18位身份证号并截断。"""
    if not error:
        return ""
    text = str(error)
    text = _JWT_FIND_RE.sub("[redacted-jwt]", text)
    text = _BEARER_RE.sub(r"\1 [redacted]", text)
    text = _KV_SECRET_RE.sub(r"\1=***", text)
    text = _OPAQUE_TOKEN_RE.sub("[redacted]", text)
    text = mask_sensitive_text(text)
    text = _PHONE_FIND_RE.sub(lambda m: str(mask_phone(m.group(0))), text)
    return _truncate(text, 300)


def _summarize_arg(kind: str | None, value: Any) -> Any:
    if kind == "free":
        if isinstance(value, str):
            return {"present": True, "length": len(value)}
        return _shape_summary(value)
    if kind == "text":
        if isinstance(value, str):
            return _sanitize_text_value(value, limit=80)
        return _shape_summary(value)
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            return _shape_summary(value)
        if -1 <= value <= 100000:
            return value
        return {"type": "number", "length": len(str(abs(value)))}
    if kind == "bool":
        return value if isinstance(value, bool) else _shape_summary(value)
    return _shape_summary(value)


def summarize_args(arguments: Any, tool_name: str | None = None) -> dict[str, Any]:
    """把工具入参转成白名单化、脱敏、限长、限数量的审计摘要。"""
    if not isinstance(arguments, dict):
        return {"value": _shape_summary(arguments)}
    schema = TOOL_ARG_SCHEMAS.get(tool_name) if tool_name in TOOL_ARG_SCHEMAS else None
    out: dict[str, Any] = {}
    for idx, (key, value) in enumerate(arguments.items()):
        if idx >= 20:
            out["__truncated__"] = True
            break
        ks = str(key)
        safe_key = _JWT_FIND_RE.sub("[redacted-jwt]", ks)
        safe_key = mask_account(safe_key)[:64]
        if _is_sensitive_key(ks):
            out[safe_key] = "***"
            continue
        if schema is not None:
            if ks in schema:
                out[safe_key] = _summarize_arg(schema[ks], value)
            else:
                out[safe_key] = _shape_summary(value)
        else:
            if ks in _INT_ARGS:
                out[safe_key] = _summarize_arg("int", value)
            elif ks in _BOOL_ARGS:
                out[safe_key] = _summarize_arg("bool", value)
            elif ks in _TEXT_ARGS:
                out[safe_key] = _summarize_arg("text", value)
            elif ks in _FREE_ARGS:
                out[safe_key] = _summarize_arg("free", value)
            else:
                out[safe_key] = _shape_summary(value)
    return out


def _append_line(path: str, line: str) -> None:
    p = Path(path).expanduser()
    if not p.name:
        raise OSError("invalid audit log path")
    parent = p.parent
    parent.mkdir(parents=True, exist_ok=True)
    flags = (
        os.O_WRONLY | os.O_CREAT | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with _write_lock:
        parent_fd = os.open(
            parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            fd = os.open(p.name, flags, 0o600, dir_fd=parent_fd)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError("audit log is not a regular file")
                if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                    raise OSError("audit log owner mismatch")
                try:
                    os.fchmod(fd, 0o600)
                except OSError as exc:
                    logger.warning("lanxin_mcp audit chmod failed: %s", type(exc).__name__)
                    raise
                data = line.encode("utf-8")
                while data:
                    written = os.write(fd, data)
                    if written <= 0:
                        raise OSError("short audit write")
                    data = data[written:]
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)


async def write_audit(path: str | Path | None, entry: dict[str, Any]) -> bool:
    """追加一行 JSONL。未配置路径跳过并返回 False；任何失败只告警不抛异常。"""
    if not path:
        logger.warning("lanxin_mcp audit log not configured; event skipped")
        return False
    try:
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        await asyncio.to_thread(_append_line, str(path), line)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("lanxin_mcp audit write failed: %s", type(exc).__name__)
        return False


append_audit = write_audit
