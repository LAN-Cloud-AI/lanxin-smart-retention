"""控制台黄页（hub.sqlite3）只读数据源：系统公告与权限申请记录（严格受众与本人隔离，零手机号泄露）。"""
from __future__ import annotations

from html import unescape
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from ..masking import mask_sensitive_text
from ..safe_io import sqlite_ro_uri

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _clamp(value: Any, default: int = 30, maximum: int = 100) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    return max(1, min(num, maximum))


def _html_to_plain(html: str, max_len: int = 400) -> str:
    plain = unescape(_TAG_RE.sub(" ", str(html or "")))
    plain = _WS_RE.sub(" ", plain).strip()
    plain = mask_sensitive_text(plain)
    return plain[:max_len] + ("…" if len(plain) > max_len else "")


def _connect_ro(db_path: str | Path | None = None) -> tuple[sqlite3.Connection | None, str]:
    raw = _text(db_path) if db_path is not None else _text(os.getenv("LANXIN_HUB_DB"))
    if not raw:
        return None, "LANXIN_HUB_DB 未配置"
    p = Path(raw).expanduser()
    try:
        if p.is_symlink():
            return None, "数据库路径不允许符号链接"
        if not p.is_file():
            return None, "黄页数据库不存在"
        conn = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn, ""
    except (sqlite3.Error, OSError):
        return None, "无法打开黄页数据库"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(str(raw or "[]"))
        return parsed if isinstance(parsed, list) else []
    except ValueError:
        return []


def _is_announcement_visible(row: sqlite3.Row, username: str, role: str, *, is_admin: bool = False) -> bool:
    if is_admin:
        return True
    if _text(row["status"]) != "published":
        return False
    ttype = _text(row["target_type"]) or "all"
    tvals = [str(v).strip() for v in _parse_json_list(row["target_values_json"]) if str(v).strip()]
    if ttype == "all":
        return True
    if ttype == "roles":
        return role in tvals
    if ttype == "users":
        ul = username.strip().lower()
        return bool(ul and any(v.lower() == ul for v in tvals))
    return False


def list_announcements(
    db_path: str | Path | None = None,
    *,
    username: str,
    role: str,
    is_admin: bool = False,
    only_unread: bool = False,
    status: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    lim = _clamp(limit, 30, 100)
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        if not _table_exists(conn, "announcements"):
            return {"ok": True, "total": 0, "items": []}
        read_ids: set[int] = set()
        if _table_exists(conn, "announcement_reads") and username:
            for r in conn.execute(
                "SELECT announcement_id FROM announcement_reads WHERE lower(username) = lower(?)",
                (username.strip(),),
            ).fetchall():
                read_ids.add(int(r["announcement_id"]))

        rows = conn.execute(
            """
            SELECT id, title, content_html, target_type, target_values_json,
                   is_pinned, require_popup, author_name, status, created_at, updated_at
            FROM announcements
            ORDER BY is_pinned DESC, id DESC
            """
        ).fetchall()
        st_filter = _text(status).lower() if is_admin else ""
        items: list[dict[str, Any]] = []
        for r in rows:
            if not _is_announcement_visible(r, username, role, is_admin=is_admin):
                continue
            if st_filter and _text(r["status"]).lower() != st_filter:
                continue
            aid = int(r["id"])
            is_read = aid in read_ids
            if only_unread and is_read:
                continue
            items.append({
                "id": aid,
                "title": mask_sensitive_text(_text(r["title"])),
                "excerpt": _html_to_plain(_text(r["content_html"]), 200),
                "target_type": _text(r["target_type"]) or "all",
                "is_pinned": bool(r["is_pinned"]),
                "require_popup": bool(r["require_popup"]),
                "author_name": mask_sensitive_text(_text(r["author_name"]) or "系统管理员"),
                "status": _text(r["status"]),
                "is_read": is_read,
                "created_at": _text(r["created_at"]),
                "updated_at": _text(r["updated_at"]),
            })
            if len(items) >= lim:
                break
        return {"ok": True, "total": len(items), "items": items}
    except sqlite3.Error:
        return {"ok": False, "error": "查询系统公告失败"}
    finally:
        conn.close()


def get_announcement(
    db_path: str | Path | None = None,
    ann_id: int = 0,
    *,
    username: str,
    role: str,
    is_admin: bool = False,
) -> dict[str, Any]:
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        if not _table_exists(conn, "announcements"):
            return {"ok": False, "error": "公告不存在"}
        row = conn.execute(
            """
            SELECT id, title, content_html, target_type, target_values_json,
                   is_pinned, require_popup, attachments_json, author_name, status, created_at, updated_at
            FROM announcements
            WHERE id = ?
            LIMIT 1
            """,
            (int(ann_id),),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "公告不存在"}
        if not _is_announcement_visible(row, username, role, is_admin=is_admin):
            return {"ok": False, "forbidden": True, "error": "无权查看该公告"}
        atts = [
            {"name": mask_sensitive_text(_text(a.get("name"))), "size": int(a.get("size") or 0)}
            for a in _parse_json_list(row["attachments_json"])
            if isinstance(a, dict)
        ]
        return {
            "ok": True,
            "announcement": {
                "id": int(row["id"]),
                "title": mask_sensitive_text(_text(row["title"])),
                "content_text": _html_to_plain(_text(row["content_html"]), 4000),
                "target_type": _text(row["target_type"]) or "all",
                "is_pinned": bool(row["is_pinned"]),
                "author_name": mask_sensitive_text(_text(row["author_name"]) or "系统管理员"),
                "status": _text(row["status"]),
                "attachments": atts,
                "created_at": _text(row["created_at"]),
                "updated_at": _text(row["updated_at"]),
            },
        }
    except sqlite3.Error:
        return {"ok": False, "error": "查询公告详情失败"}
    finally:
        conn.close()


def list_access_requests(
    db_path: str | Path | None = None,
    *,
    username: str,
    is_admin: bool = False,
    status: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """查询权限申请记录：非超管仅返回本人提交记录，超管可查全部；绝不暴露明文手机号账号名。"""
    lim = _clamp(limit, 50, 100)
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        if not _table_exists(conn, "access_requests"):
            return {"ok": True, "total": 0, "items": []}
        where = ["1=1"]
        params: list[Any] = []
        if not is_admin:
            where.append("lower(applicant_username) = lower(?)")
            params.append(username.strip())
        st = _text(status).lower()
        if st in ("pending", "approved", "rejected"):
            where.append("status = ?")
            params.append(st)
        rows = conn.execute(
            f"""
            SELECT id, applicant_name, applicant_role, requested_apps_json, reason,
                   status, reviewer_name, review_note, created_at, reviewed_at
            FROM access_requests
            WHERE {' AND '.join(where)}
            ORDER BY id DESC
            LIMIT ?
            """,
            [*params, lim],
        ).fetchall()
        items = []
        for r in rows:
            items.append({
                "id": int(r["id"]),
                "applicant_name": mask_sensitive_text(_text(r["applicant_name"]) or "内部成员"),
                "applicant_role": _text(r["applicant_role"]),
                "requested_apps": [str(a) for a in _parse_json_list(r["requested_apps_json"]) if str(a).strip()],
                "reason": mask_sensitive_text(_text(r["reason"])),
                "status": _text(r["status"]),
                "reviewer_name": mask_sensitive_text(_text(r["reviewer_name"])),
                "review_note": mask_sensitive_text(_text(r["review_note"])),
                "created_at": _text(r["created_at"]),
                "reviewed_at": _text(r["reviewed_at"]),
            })
        return {"ok": True, "total": len(items), "items": items}
    except sqlite3.Error:
        return {"ok": False, "error": "查询权限申请记录失败"}
    finally:
        conn.close()
