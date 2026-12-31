"""LanClaw 云爪通知中心只读 SQLite 数据源（统计总览与通知日志，收件人仅显示姓名零手机号与内部 ID）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from ..masking import mask_sensitive_text
from ..safe_io import sqlite_ro_uri

BEIJING_TZ = timezone(timedelta(hours=8))
MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000
_FEISHU_ID_RE = re.compile(r"^(?:ou|oc|on)_[A-Za-z0-9_-]+$")
_PHONE_LIKE_RE = re.compile(r"^(?:\+?86)?\d{3}\*+\d{2,4}$|^(?:\+?86)?\d{7,15}$")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _clamp(value: Any, default: int = 50, maximum: int = 200) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    return max(1, min(num, maximum))


def _offset(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(num, MAX_OFFSET))


def _safe_recipient_label(name: str, sub_type: str = "") -> str:
    s = _text(name)
    if not s or _FEISHU_ID_RE.fullmatch(s) or _PHONE_LIKE_RE.fullmatch(re.sub(r"[\s\-()（）]", "", s)):
        return "群组" if sub_type in ("chat_text", "chat_card", "webhook") else "内部成员"
    cleaned = mask_sensitive_text(s)
    if "*" in cleaned and _PHONE_LIKE_RE.fullmatch(re.sub(r"[\s\-()（）]", "", cleaned)):
        return "内部成员"
    return cleaned[:60]


def _connect_ro(db_path: str | Path | None = None) -> tuple[sqlite3.Connection | None, str]:
    raw = _text(db_path) if db_path is not None else (_text(os.getenv("LANXIN_LANCLAW_DB_PATH")) or _text(os.getenv("LANCLAW_DB")))
    if not raw:
        return None, "LANXIN_LANCLAW_DB_PATH 未配置"
    p = Path(raw).expanduser()
    try:
        if p.is_symlink():
            return None, "数据库路径不允许符号链接"
        if not p.is_file():
            return None, "LanClaw 数据库不存在"
        conn = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn, ""
    except (sqlite3.Error, OSError):
        return None, "无法打开 LanClaw 数据库"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def get_overview(db_path: str | Path | None = None, *, days: int = 7) -> dict[str, Any]:
    window = max(1, min(int(days or 7), 90))
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        date_from = (datetime.now(BEIJING_TZ) - timedelta(days=window - 1)).strftime("%Y-%m-%d")
        totals = {
            "notify_sent": 0,
            "notify_people": 0,
            "todo_sent": 0,
            "todo_completed": 0,
            "failed_count": 0,
        }
        by_system: list[dict[str, Any]] = []
        if _table_exists(conn, "notify_logs"):
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_sent,
                    COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
                    COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_sent,
                    COALESCE(SUM(CASE WHEN channel='todo' AND status='completed' THEN 1 ELSE 0 END), 0) AS todo_completed,
                    COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count
                FROM notify_logs
                WHERE log_date >= ? AND status <> 'dry_run'
                """,
                (date_from,),
            ).fetchone()
            if row:
                for k in totals:
                    totals[k] = int(row[k] or 0)
            sys_rows = conn.execute(
                """
                SELECT
                    system_id,
                    system_name,
                    COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_sent,
                    COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_sent,
                    COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count,
                    MAX(created_at) AS last_sent_at
                FROM notify_logs
                WHERE log_date >= ? AND status <> 'dry_run'
                GROUP BY system_id, system_name
                ORDER BY notify_sent DESC, todo_sent DESC
                """,
                (date_from,),
            ).fetchall()
            for sr in sys_rows:
                by_system.append({
                    "system_id": _text(sr["system_id"]),
                    "system_name": _text(sr["system_name"]),
                    "notify_sent": int(sr["notify_sent"] or 0),
                    "todo_sent": int(sr["todo_sent"] or 0),
                    "failed_count": int(sr["failed_count"] or 0),
                    "last_sent_at": _text(sr["last_sent_at"]),
                })

        rules_summary: list[dict[str, Any]] = []
        if _table_exists(conn, "system_rules_registry"):
            for rr in conn.execute("SELECT system_id, system_name, rules_json, updated_at FROM system_rules_registry ORDER BY system_id").fetchall():
                try:
                    parsed = json.loads(str(rr["rules_json"] or "[]"))
                    enabled = sum(1 for x in parsed if isinstance(x, dict) and x.get("enabled", True))
                    total_r = len(parsed) if isinstance(parsed, list) else 0
                except ValueError:
                    enabled, total_r = 0, 0
                rules_summary.append({
                    "system_id": _text(rr["system_id"]),
                    "system_name": _text(rr["system_name"]),
                    "total_rules": total_r,
                    "enabled_rules": enabled,
                    "updated_at": _text(rr["updated_at"]),
                })

        return {
            "ok": True,
            "days": window,
            "date_from": date_from,
            "totals": totals,
            "by_system": by_system,
            "rules_summary": rules_summary,
        }
    except sqlite3.Error:
        return {"ok": False, "error": "查询 LanClaw 统计失败"}
    finally:
        conn.close()


def query_logs(
    db_path: str | Path | None = None,
    *,
    system: str = "",
    channel: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """查询 LanClaw 通知与待办日志（仅输出收件人姓名，绝不输出手机号或飞书 open_id）。"""
    lim = _clamp(limit, 50, 200)
    off = _offset(offset)
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        if not _table_exists(conn, "notify_logs"):
            return {"ok": True, "total": 0, "limit": lim, "offset": off, "items": []}
        where = ["1=1"]
        params: list[Any] = []
        if _text(system):
            where.append("system_id = ?")
            params.append(_text(system)[:40])
        if _text(channel):
            where.append("channel = ?")
            params.append(_text(channel)[:20])
        if _text(status):
            where.append("status = ?")
            params.append(_text(status)[:20])
        if _text(date_from):
            where.append("log_date >= ?")
            params.append(_text(date_from)[:20])
        if _text(date_to):
            where.append("log_date <= ?")
            params.append(_text(date_to)[:20])
        kw = _text(q)[:MAX_QUERY_CHARS]
        if kw:
            like = f"%{kw}%"
            where.append("(title LIKE ? OR content_preview LIKE ? OR recipient_name LIKE ? OR store_name LIKE ? OR scene LIKE ?)")
            params.extend([like, like, like, like, like])
        where_sql = " AND ".join(where)
        total = int(conn.execute(f"SELECT COUNT(*) FROM notify_logs WHERE {where_sql}", params).fetchone()[0] or 0)
        rows = conn.execute(
            f"""
            SELECT id, created_at, log_date, system_id, system_name, scene, channel, sub_type,
                   recipient_name, recipient_role, region, store_code, store_name,
                   title, content_preview, status, error_message
            FROM notify_logs
            WHERE {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, lim, off],
        ).fetchall()
        items = []
        for r in rows:
            st = _text(r["sub_type"])
            items.append({
                "id": int(r["id"]),
                "created_at": _text(r["created_at"]),
                "system_id": _text(r["system_id"]),
                "system_name": _text(r["system_name"]),
                "scene": mask_sensitive_text(_text(r["scene"])),
                "channel": _text(r["channel"]),
                "sub_type": st,
                "recipient_name": _safe_recipient_label(_text(r["recipient_name"]), st),
                "recipient_role": _text(r["recipient_role"]),
                "region": mask_sensitive_text(_text(r["region"])),
                "store_code": _text(r["store_code"]),
                "store_name": mask_sensitive_text(_text(r["store_name"])),
                "title": mask_sensitive_text(_text(r["title"])),
                "content_preview": mask_sensitive_text(_text(r["content_preview"]))[:200],
                "status": _text(r["status"]),
                "error_message": mask_sensitive_text(_text(r["error_message"]))[:200],
            })
        return {
            "ok": True,
            "total": total,
            "limit": lim,
            "offset": off,
            "items": items,
        }
    except sqlite3.Error:
        return {"ok": False, "error": "查询 LanClaw 日志失败"}
    finally:
        conn.close()
