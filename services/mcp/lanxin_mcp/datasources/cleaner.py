"""企业微信管理（cleaner）只读 SQLite 数据源（零 `room_id`/`wr...` 内部标识泄露，支持门店行级隔离）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
from typing import Any

from ..masking import mask_sensitive_text
from ..safe_io import sqlite_ro_uri

BEIJING_TZ = timezone(timedelta(hours=8))
MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000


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


def _connect_ro(db_path: str | Path | None = None) -> tuple[sqlite3.Connection | None, str]:
    raw = _text(db_path) if db_path is not None else _text(os.getenv("LANXIN_CLEANER_DB_PATH"))
    if not raw:
        return None, "LANXIN_CLEANER_DB_PATH 未配置"
    p = Path(raw).expanduser()
    try:
        if p.is_symlink():
            return None, "数据库路径不允许符号链接"
        if not p.is_file():
            return None, "企业微信管理数据库不存在"
        conn = sqlite3.connect(sqlite_ro_uri(p), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn, ""
    except (sqlite3.Error, OSError):
        return None, "无法打开企业微信管理数据库"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _table_cols(conn: sqlite3.Connection, name: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({name})").fetchall()}
    except sqlite3.Error:
        return set()


def _matches_store_name(store_val: str, allowed_codes: set[str], allowed_names: set[str]) -> bool:
    st = _text(store_val)
    if not st:
        return False
    if st.upper() in allowed_codes:
        return True
    st_cf = st.casefold()
    for nm in allowed_names:
        if nm and (st_cf == nm or nm in st_cf or st_cf in nm):
            return True
    return False


def get_summary(
    db_path: str | Path | None = None,
    *,
    days: int = 7,
    allowed_store_codes: set[str] | None = None,
    allowed_store_names: set[str] | None = None,
) -> dict[str, Any]:
    window_days = max(1, min(int(days or 7), 90))
    if allowed_store_codes is not None and not allowed_store_codes:
        return {
            "ok": True,
            "days": window_days,
            "total_groups": 0,
            "robot_groups": 0,
            "timeout_events": 0,
            "by_region": [],
            "by_store": [],
            "notice": "当前门店账号尚未绑定归属门店，暂无可见数据。",
        }
    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        cutoff = (datetime.now(BEIJING_TZ) - timedelta(days=window_days)).strftime("%Y-%m-%d 00:00:00")
        names_cf = {n.casefold() for n in (allowed_store_names or set()) if n}
        total_groups = 0
        robot_groups = 0
        by_store_grp: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "chat_store"):
            rows = conn.execute("SELECT store, theater, in_robot FROM chat_store").fetchall()
            for r in rows:
                st = _text(r["store"])
                if allowed_store_codes is not None and not _matches_store_name(st, allowed_store_codes, names_cf):
                    continue
                total_groups += 1
                in_r = bool(r["in_robot"])
                if in_r:
                    robot_groups += 1
                st_label = mask_sensitive_text(st or "未归属门店")
                rg_label = mask_sensitive_text(_text(r["theater"]) or "未分区")
                ent = by_store_grp.setdefault(st_label, {"store": st_label, "region": rg_label, "groups": 0, "robot_groups": 0, "timeout_events": 0})
                ent["groups"] += 1
                if in_r:
                    ent["robot_groups"] += 1

        timeout_total = 0
        by_region: dict[str, dict[str, Any]] = {}
        if _table_exists(conn, "timeout_event"):
            cols = _table_cols(conn, "timeout_event")
            excl_sql = "AND (exclude_reason IS NULL OR exclude_reason = '')" if "exclude_reason" in cols else ""
            src_sql = "AND (source IS NULL OR source <> 'excel')" if "source" in cols else ""
            rows = conn.execute(
                f"SELECT store, theater FROM timeout_event WHERE created_at >= ? {excl_sql} {src_sql}",
                (cutoff,),
            ).fetchall()
            for r in rows:
                st = _text(r["store"])
                if allowed_store_codes is not None and not _matches_store_name(st, allowed_store_codes, names_cf):
                    continue
                timeout_total += 1
                rg = mask_sensitive_text(_text(r["theater"]) or "未分区")
                st_label = mask_sensitive_text(st or "未归属门店")
                r_ent = by_region.setdefault(rg, {"region": rg, "timeout_events": 0})
                r_ent["timeout_events"] += 1
                s_ent = by_store_grp.setdefault(st_label, {"store": st_label, "region": rg, "groups": 0, "robot_groups": 0, "timeout_events": 0})
                s_ent["timeout_events"] += 1

        return {
            "ok": True,
            "days": window_days,
            "total_groups": total_groups,
            "robot_groups": robot_groups,
            "timeout_events": timeout_total,
            "by_region": sorted(by_region.values(), key=lambda x: (-x["timeout_events"], x["region"])),
            "by_store": sorted(by_store_grp.values(), key=lambda x: (-x["timeout_events"], -x["groups"], x["store"]))[:50],
        }
    except sqlite3.Error:
        return {"ok": False, "error": "查询企业微信管理统计失败"}
    finally:
        conn.close()


def query_groups(
    db_path: str | Path | None = None,
    *,
    store: str = "",
    region: str = "",
    in_robot: bool | None = None,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    allowed_store_codes: set[str] | None = None,
    allowed_store_names: set[str] | None = None,
) -> dict[str, Any]:
    """查询门店客户群清单（严格不返回 `room_id`/`wr...`、`owner_id` 等内部标识）。"""
    lim = _clamp(limit, 50, 200)
    off = _offset(offset)
    store_q = _text(store)[:MAX_QUERY_CHARS]
    reg_q = _text(region)[:MAX_QUERY_CHARS]
    kw = _text(q)[:MAX_QUERY_CHARS].casefold()
    names_cf = {n.casefold() for n in (allowed_store_names or set()) if n}

    if allowed_store_codes is not None and not allowed_store_codes:
        return {
            "ok": True,
            "total": 0,
            "limit": lim,
            "offset": off,
            "items": [],
            "notice": "当前门店账号尚未绑定归属门店，暂无可见数据。",
        }
    if allowed_store_codes is not None and store_q:
        if not _matches_store_name(store_q, allowed_store_codes, names_cf):
            return {"ok": False, "forbidden": True, "error": "当前账号为门店角色，无权查询非本店客户群"}

    conn, err = _connect_ro(db_path)
    if conn is None:
        return {"ok": False, "error": err}
    try:
        if not _table_exists(conn, "chat_store"):
            return {"ok": True, "total": 0, "limit": lim, "offset": off, "items": []}
        cols = _table_cols(conn, "chat_store")
        sel = [
            "room_id",
            "store",
            "theater",
            "group_name" if "group_name" in cols else "'' AS group_name",
            "create_time" if "create_time" in cols else "'' AS create_time",
            "in_robot" if "in_robot" in cols else "0 AS in_robot",
            "owner_name" if "owner_name" in cols else "'' AS owner_name",
            "member_count" if "member_count" in cols else "0 AS member_count",
        ]
        # 按 room_id 统计超时次数，仅用于内部 join，输出层绝不暴露 room_id
        ev_counts: dict[str, int] = {}
        if _table_exists(conn, "timeout_event"):
            ev_cols = _table_cols(conn, "timeout_event")
            excl = "WHERE (exclude_reason IS NULL OR exclude_reason = '')" if "exclude_reason" in ev_cols else ""
            for er in conn.execute(f"SELECT room_id, COUNT(*) AS cnt FROM timeout_event {excl} GROUP BY room_id").fetchall():
                rid = _text(er["room_id"])
                if rid:
                    ev_counts[rid] = int(er["cnt"] or 0)

        rows = conn.execute(f"SELECT {', '.join(sel)} FROM chat_store").fetchall()
        matched: list[dict[str, Any]] = []
        for r in rows:
            st = _text(r["store"])
            rg = _text(r["theater"])
            gname = _text(r["group_name"])
            ir = bool(r["in_robot"])
            if allowed_store_codes is not None and not _matches_store_name(st, allowed_store_codes, names_cf):
                continue
            if store_q and store_q.casefold() not in st.casefold():
                continue
            if reg_q and reg_q.casefold() not in rg.casefold():
                continue
            if in_robot is not None and ir != bool(in_robot):
                continue
            if kw and kw not in f"{gname} {st} {rg} {_text(r['owner_name'])}".casefold():
                continue
            rid_key = _text(r["room_id"])
            # 严禁在对外输出字段中包含 room_id / wr... / owner_id
            matched.append({
                "group_name": mask_sensitive_text(gname or "未命名客户群"),
                "store": mask_sensitive_text(st or "未归属门店"),
                "region": mask_sensitive_text(rg or "未分区"),
                "in_robot": ir,
                "owner_name": mask_sensitive_text(_text(r["owner_name"])),
                "member_count": int(r["member_count"] or 0),
                "create_time": _text(r["create_time"]),
                "timeout_count": ev_counts.get(rid_key, 0),
            })
        matched.sort(key=lambda x: (-x["timeout_count"], x["store"], x["group_name"]))
        return {
            "ok": True,
            "total": len(matched),
            "limit": lim,
            "offset": off,
            "items": matched[off : off + lim],
        }
    except sqlite3.Error:
        return {"ok": False, "error": "查询客户群清单失败"}
    finally:
        conn.close()
