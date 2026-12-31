"""reportdb SQLite 只读数据源（快照、汇总报表、明细、豁免、门店）。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from ..masking import is_id_card_col, mask_account, mask_id_card, mask_person_name, mask_phone, mask_sensitive_text
from ..safe_io import sqlite_ro_uri

REPORT_TABLE_KEYS = ("summary", "region-ranking", "direct-ranking", "direct-stores", "spare-parts")
SUPPORTED_DATASETS = ("first_service", "second_service", "new_policy", "renewal", "task_items", "stock_items")
MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000
MAX_LIMIT = 200

_REPORT_TOP_KEYS = frozenset({"slug", "name", "matrix", "cells", "blocks"})
_BLOCK_KEYS = frozenset({
    "title", "key", "headers", "rows", "total", "fmts", "rank_col", "row", "col",
})
_MATRIX_KEYS = frozenset({
    "headers", "codes", "names", "std", "groups", "counted", "rows", "counted_n",
    "threshold", "list", "title", "key",
})
_MATRIX_ROW_KEYS = frozenset({"seq", "code", "name", "region", "rate", "vals"})
_MATRIX_LIST_KEYS = frozenset({"id", "effective_from", "created_at"})
_FORBIDDEN_PAYLOAD_KEYS = frozenset({"created_by", "updated_by", "note", "source"})

_EXEMPTION_ALLOWED_COLS = (
    "id", "vin", "vin_key", "indicator", "store_code", "store_name", "region",
    "reason_category", "reason", "evidence", "requested_by", "requested_at",
    "request_snapshot", "status", "reviewed_by", "reviewed_at", "review_comment",
    "effective_from", "expires_at", "kind",
)
_EXEMPTION_USER_DROP = frozenset({"reason", "evidence", "review_comment"})


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    table: str
    search_cols: tuple[str, ...]
    mask_vin: tuple[str, ...] = ()
    mask_name: tuple[str, ...] = ()
    mask_phone: tuple[str, ...] = ()
    has_region: bool = True
    region_col: str = "region"
    store_code_col: str = "store_code"
    store_name_col: str = "store_name"
    allowed_cols: tuple[str, ...] = ()


DATASETS: dict[str, DatasetSpec] = {
    "first-service": DatasetSpec(
        "first-service", "first_service", ("store_name", "store_code", "vin"),
        mask_vin=("vin",),
        allowed_cols=(
            "snapshot_date", "row_no", "vin", "src_region", "store_code", "store_name",
            "deliver_date", "due_date", "assess_month", "done", "actual_date",
            "actual_store_code", "actual_store_name", "work_order_no", "region", "in_scope",
        ),
    ),
    "second-service": DatasetSpec(
        "second-service", "second_service", ("store_name", "store_code", "vin"),
        mask_vin=("vin",),
        allowed_cols=(
            "snapshot_date", "row_no", "vin", "src_region", "store_code", "store_name",
            "first_date", "due_date", "assess_month", "done", "actual_date",
            "actual_store_code", "actual_store_name", "work_order_no", "region", "in_scope",
        ),
    ),
    "new-policy": DatasetSpec(
        "new-policy", "new_policy", ("store_name", "store_code", "vin", "insure_store_name"),
        mask_vin=("vin",),
        allowed_cols=(
            "snapshot_date", "row_no", "vin", "src_region", "store_code", "store_name",
            "deliver_date", "assess_month", "done", "remark", "effective_time",
            "insure_region", "insure_store_code", "insure_store_name", "insurance_attr",
            "region", "in_scope",
        ),
    ),
    "renewal": DatasetSpec(
        "renewal", "renewal", ("store_name", "store_code", "vin", "renew_store_name"),
        mask_vin=("vin",),
        allowed_cols=(
            "snapshot_date", "row_no", "vin", "src_region", "store_code", "store_name",
            "insurance_attr", "expire_time", "assess_month", "done", "remark",
            "effective_time", "renew_region", "renew_store_code", "renew_store_name",
            "region", "in_scope", "origin",
        ),
    ),
    "task": DatasetSpec(
        "task", "task_items", ("store_name", "store_code", "vin", "task_code"),
        mask_vin=("vin",), mask_name=("user_name", "owner_name"),
        mask_phone=("user_phone", "owner_phone"),
        allowed_cols=(
            "snapshot_date", "row_no", "seq", "src_region", "store_code", "store_name",
            "task_code", "task_type", "task_status", "series", "vin", "user_name",
            "user_phone", "owner_name", "owner_phone", "next_appt_time", "appt_no",
            "created_at", "due_date", "first_visit_date", "first_visitor", "status",
            "closed_at", "region", "in_scope",
        ),
    ),
    "stock": DatasetSpec(
        "stock", "stock_items", ("store_name", "store_code", "part_no", "part_name"),
        has_region=False,
        allowed_cols=(
            "snapshot_date", "row_no", "seq", "store_name", "store_code", "part_no",
            "part_name", "model", "warehouse", "location", "purchase_price", "cash_cost",
            "rebate_cost", "cost_price", "sale_price", "available_qty", "unit", "book_qty",
            "theory_qty", "defective_qty", "category", "velocity", "stock_amount",
            "is_replacement",
        ),
    ),
}

_ALIASES = {
    "first_service": "first-service",
    "first-service": "first-service",
    "second_service": "second-service",
    "second-service": "second-service",
    "new_policy": "new-policy",
    "new-policy": "new-policy",
    "renewal": "renewal",
    "task_items": "task",
    "task-items": "task",
    "task": "task",
    "stock_items": "stock",
    "stock-items": "stock",
    "stock": "stock",
}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _bounded(value: Any, limit: int = MAX_QUERY_CHARS) -> str:
    return _text(value)[:limit]


def _cfg_path(path: str | Path | None = None) -> str:
    if path is not None:
        return _text(path)
    return _text(os.getenv("LANXIN_REPORTDB_PATH"))


def _connect_ro(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(sqlite_ro_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _clamp(value: Any, default: int, maximum: int = MAX_LIMIT) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    if num < 1:
        num = 1
    return min(num, maximum)


def _non_negative(value: Any, maximum: int = MAX_OFFSET) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    if num < 0:
        return 0
    return min(num, maximum)


def _error(message: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error": message}
    out.update(extra)
    return out


def _open_or_error(path: str | Path | None) -> tuple[sqlite3.Connection | None, str]:
    raw = _cfg_path(path)
    if not raw or not os.path.isfile(raw):
        return None, "reportdb 数据库未配置或不存在"
    try:
        return _connect_ro(raw), ""
    except (sqlite3.Error, OSError, ValueError):
        return None, "reportdb 数据库无法只读打开"


def _like_contains(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _is_phone_col(col: str) -> bool:
    k = str(col).lower()
    return any(token in k for token in ("phone", "mobile", "tel", "手机", "电话"))


def _is_name_col(col: str) -> bool:
    k = str(col).lower()
    if any(token in k for token in ("store", "part", "file", "table", "category")):
        return False
    return k in ("user_name", "owner_name", "customer_name", "person_name", "姓名")


def _is_forbidden_payload_key(key: str) -> bool:
    norm = str(key).strip().lower().replace("-", "_")
    compact = norm.replace("_", "")
    return norm in _FORBIDDEN_PAYLOAD_KEYS or compact in ("createdby", "updatedby")


def _sanitize_payload_generic(value: Any) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, val in value.items():
            if _is_forbidden_payload_key(str(key)):
                continue
            out[key] = _sanitize_payload_generic(val)
        return out
    if isinstance(value, list):
        return [_sanitize_payload_generic(item) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_payload_generic(item) for item in value]
    if isinstance(value, str):
        return mask_sensitive_text(value)
    return value


def _sanitize_matrix(matrix: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in matrix.items():
        if key not in _MATRIX_KEYS:
            continue
        if key == "list":
            if isinstance(val, dict):
                out[key] = {
                    k: _sanitize_payload_generic(v) for k, v in val.items() if k in _MATRIX_LIST_KEYS
                }
            elif isinstance(val, list):
                out[key] = [
                    (
                        {k: _sanitize_payload_generic(v) for k, v in item.items() if k in _MATRIX_LIST_KEYS}
                        if isinstance(item, dict) else _sanitize_payload_generic(item)
                    )
                    for item in val
                ]
            else:
                out[key] = _sanitize_payload_generic(val)
        elif key == "rows" and isinstance(val, list):
            out[key] = [
                (
                    {k: _sanitize_payload_generic(v) for k, v in row.items() if k in _MATRIX_ROW_KEYS}
                    if isinstance(row, dict) else _sanitize_payload_generic(row)
                )
                for row in val
            ]
        else:
            out[key] = _sanitize_payload_generic(val)
    return out


def sanitize_report_payload(table_key: str, payload: Any) -> Any:
    """按报表类型做输出白名单清洗，剔除内部操作者/备注/来源元数据以及自由文本手机号。"""
    if not isinstance(payload, dict):
        return _sanitize_payload_generic(payload)
    out: dict[str, Any] = {}
    for key, val in payload.items():
        if key not in _REPORT_TOP_KEYS:
            continue
        if key == "blocks" and isinstance(val, list):
            blocks: list[Any] = []
            for block in val:
                if not isinstance(block, dict):
                    blocks.append(_sanitize_payload_generic(block))
                    continue
                blocks.append({
                    bk: _sanitize_payload_generic(bv) for bk, bv in block.items() if bk in _BLOCK_KEYS
                })
            out[key] = blocks
        elif key == "matrix" and isinstance(val, dict):
            out[key] = _sanitize_matrix(val)
        else:
            out[key] = _sanitize_payload_generic(val)
    return out


def list_snapshots(limit: int = 30, path: str | Path | None = None) -> list[dict[str, Any]]:
    lim = _clamp(limit, 30, 200)
    conn, err = _open_or_error(path)
    if conn is None:
        return []
    try:
        if not _table_exists(conn, "snapshots"):
            return []
        rows = conn.execute(
            "SELECT * FROM snapshots ORDER BY snapshot_date DESC LIMIT ?", (lim,)
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = {key: r[key] for key in r.keys()}
            for col in ("files", "row_counts"):
                val = item.get(col)
                if isinstance(val, str) and val.strip():
                    try:
                        item[col] = json.loads(val)
                    except (ValueError, TypeError):
                        pass
            out.append(item)
        return out
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def get_report_summary(table_key: str = "summary", date: str | None = None,
                       region_mode: str = "store", path: str | Path | None = None) -> dict[str, Any]:
    key = _bounded(table_key, 60).replace("_", "-") or "summary"
    mode = _bounded(region_mode, 30) or "store"
    date_text = _bounded(date, 40) if date is not None else None
    base = {"table_key": key, "date": date_text, "region_mode": mode}
    if key not in REPORT_TABLE_KEYS:
        return _error("不支持的报表 table_key，可选：" + ", ".join(REPORT_TABLE_KEYS), **base)
    conn, err = _open_or_error(path)
    if conn is None:
        return _error(err, **base)
    try:
        if not _table_exists(conn, "report_results"):
            return _error("report_results 表不存在", **base)
        snap = _text(date_text)
        if not snap:
            snap = ""
            if _table_exists(conn, "snapshots"):
                row = conn.execute("SELECT MAX(snapshot_date) AS d FROM snapshots").fetchone()
                snap = _text(row["d"]) if row and row["d"] else ""
            if not snap:
                row = conn.execute(
                    "SELECT MAX(snapshot_date) AS d FROM report_results WHERE table_key=? AND region_mode=?",
                    (key, mode),
                ).fetchone()
                snap = _text(row["d"]) if row and row["d"] else ""
            if not snap:
                row = conn.execute(
                    "SELECT MAX(snapshot_date) AS d FROM report_results WHERE table_key=?",
                    (key,),
                ).fetchone()
                snap = _text(row["d"]) if row and row["d"] else ""
        if not snap:
            return _error("尚无快照/报表结果", **base)
        row = conn.execute(
            "SELECT payload, computed_at, region_mode FROM report_results "
            "WHERE snapshot_date=? AND table_key=? AND region_mode=?",
            (snap, key, mode),
        ).fetchone()
        if row is None:
            return _error("未找到对应快照/口径的报表结果", **{**base, "date": snap})
        try:
            payload = json.loads(row["payload"])
        except (ValueError, TypeError):
            return _error("报表 payload 不是合法 JSON", **{**base, "date": snap})
        safe_payload = sanitize_report_payload(key, payload)
        return {
            "ok": True,
            "table_key": key,
            "date": snap,
            "region_mode": row["region_mode"] or mode,
            "computed_at": row["computed_at"],
            "payload": safe_payload,
        }
    except sqlite3.Error:
        return _error("读取 report_results 失败", **base)
    finally:
        conn.close()


def _mask_detail_row(spec: DatasetSpec, row: dict[str, Any], full_detail: bool) -> dict[str, Any]:
    del full_detail
    out: dict[str, Any] = {}
    for col, val in row.items():
        if col in spec.mask_phone or _is_phone_col(col):
            out[col] = mask_phone(val)
        elif is_id_card_col(col):
            out[col] = mask_id_card(val)
        elif col in spec.mask_name or _is_name_col(col):
            out[col] = mask_person_name(val, True)
        elif isinstance(val, str):
            out[col] = mask_sensitive_text(val)
        else:
            out[col] = val
    return out


def query_detail(dataset: str, date: str | None = None, region: str = "", store: str = "",
                 q: str = "", limit: int = 50, offset: int = 0, full_detail: bool = False,
                 path: str | Path | None = None) -> dict[str, Any]:
    lim = _clamp(limit, 50, 200)
    off = _non_negative(offset)
    dataset_text = _bounded(dataset, 60)
    alias = _ALIASES.get(dataset_text)
    date_text = _bounded(date, 40) if date is not None else None
    region_text = _bounded(region)
    store_text = _bounded(store)
    q_text = _bounded(q)
    base = {
        "dataset": dataset_text,
        "limit": lim,
        "offset": off,
        "date": date_text,
        "full_detail": bool(full_detail),
    }
    if not alias:
        return _error(
            "不支持的明细数据集，可选：" + ", ".join(SUPPORTED_DATASETS),
            items=[], total=0, **base,
        )
    spec = DATASETS[alias]
    base["dataset"] = spec.table
    conn, err = _open_or_error(path)
    if conn is None:
        return _error(err, items=[], total=0, **base)
    try:
        if not _table_exists(conn, spec.table):
            return _error(f"数据表 {spec.table} 不存在", items=[], total=0, **base)
        cols = _columns(conn, spec.table)
        snap = _text(date_text)
        if not snap:
            try:
                row = conn.execute(f"SELECT MAX(snapshot_date) AS d FROM {spec.table}").fetchone()
                snap = _text(row["d"]) if row and row["d"] else ""
            except sqlite3.Error:
                snap = ""
        base["date"] = snap or None
        where: list[str] = ["snapshot_date = ?"]
        args: list[Any] = [snap] if snap else [""]
        if not snap:
            where = ["1 = 0"]
            args = []

        if region_text and spec.has_region and spec.region_col in cols:
            norm = region_text.replace(" ", "")
            if norm.endswith("区") and len(norm) > 1:
                norm = norm[:-1]
            candidates = list(dict.fromkeys([region_text, norm, norm + "区"]))
            where.append(f"{spec.region_col} IN ({','.join('?' * len(candidates))})")
            args.extend(candidates)
        elif region_text and not spec.has_region:
            # stock_items 无区域列：用门店表把区域映射为门店编码/名称
            if _table_exists(conn, "stores"):
                norm = region_text.replace(" ", "")
                if norm.endswith("区") and len(norm) > 1:
                    norm = norm[:-1]
                cands = list(dict.fromkeys([region_text, norm, norm + "区"]))
                try:
                    placeholders = ",".join("?" * len(cands))
                    store_rows = conn.execute(
                        f"SELECT code, name FROM stores WHERE region IN ({placeholders})", cands
                    ).fetchall()
                except sqlite3.Error:
                    store_rows = []
                if store_rows:
                    codes = [r["code"] for r in store_rows if r["code"]]
                    names = [r["name"] for r in store_rows if r["name"]]
                    parts: list[str] = []
                    if codes and spec.store_code_col in cols:
                        parts.append(f"{spec.store_code_col} IN ({','.join('?' * len(codes))})")
                        args.extend(codes)
                    if names and spec.store_name_col in cols:
                        parts.append(f"{spec.store_name_col} IN ({','.join('?' * len(names))})")
                        args.extend(names)
                    if parts:
                        where.append("(" + " OR ".join(parts) + ")")
                    else:
                        where.append("1 = 0")
                else:
                    where.append("1 = 0")
            else:
                where.append("1 = 0")

        if store_text:
            parts = []
            pattern = _like_contains(store_text)
            if spec.store_name_col in cols:
                parts.append(f"{spec.store_name_col} LIKE ? ESCAPE '\\'")
                args.append(pattern)
            if spec.store_code_col in cols:
                parts.append(f"{spec.store_code_col} LIKE ? ESCAPE '\\'")
                args.append(pattern)
            if parts:
                where.append("(" + " OR ".join(parts) + ")")
            else:
                where.append("1 = 0")

        if q_text:
            search_cols = [c for c in spec.search_cols if c in cols]
            if search_cols:
                pattern = _like_contains(q_text)
                parts = [f"CAST({c} AS TEXT) LIKE ? ESCAPE '\\'" for c in search_cols]
                args.extend([pattern] * len(search_cols))
                where.append("(" + " OR ".join(parts) + ")")
            else:
                where.append("1 = 0")

        where_sql = " AND ".join(where)
        total_row = conn.execute(f"SELECT COUNT(*) AS n FROM {spec.table} WHERE {where_sql}", args).fetchone()
        total = int(total_row["n"]) if total_row else 0
        order_col = "row_no" if "row_no" in cols else ("seq" if "seq" in cols else None)
        order_sql = f" ORDER BY {order_col} ASC" if order_col else ""
        select_cols = [c for c in spec.allowed_cols if c in cols]
        if not select_cols:
            return _error(f"数据表 {spec.table} 缺少可输出列", items=[], total=0, **base)
        select_sql = ", ".join(select_cols)
        rows = conn.execute(
            f"SELECT {select_sql} FROM {spec.table} WHERE {where_sql}{order_sql} LIMIT ? OFFSET ?",
            (*args, lim, off),
        ).fetchall()
        items = [_mask_detail_row(spec, {k: r[k] for k in r.keys()}, bool(full_detail)) for r in rows]
        return {
            "ok": True,
            "dataset": spec.table,
            "key": spec.key,
            "date": snap or None,
            "filters": {
                "region": bool(region_text),
                "store": bool(store_text),
                "q": bool(q_text),
            },
            "limit": lim,
            "offset": off,
            "total": total,
            "full_detail": bool(full_detail),
            "items": items,
        }
    except sqlite3.Error:
        return _error("查询明细失败", items=[], total=0, **base)
    finally:
        conn.close()


def list_exemptions(status: str = "", store: str = "", region: str = "", indicator: str = "",
                    limit: int = 50, offset: int = 0, full_detail: bool = False,
                    path: str | Path | None = None, requested_by: str | None = None,
                    redact_for_user: bool = False) -> dict[str, Any]:
    lim = _clamp(limit, 50, 200)
    off = _non_negative(offset)
    status_text = _bounded(status, 40)
    store_text = _bounded(store)
    region_text = _bounded(region, 60)
    indicator_text = _bounded(indicator, 60)
    requester_filter = _text(requested_by)[:MAX_QUERY_CHARS] if requested_by is not None else None
    base = {"limit": lim, "offset": off, "full_detail": bool(full_detail)}
    conn, err = _open_or_error(path)
    if conn is None:
        return _error(err, items=[], total=0, **base)
    try:
        if not _table_exists(conn, "exemptions"):
            return _error("exemptions 表不存在", items=[], total=0, **base)
        cols = _columns(conn, "exemptions")
        where: list[str] = ["1 = 1"]
        args: list[Any] = []

        if status_text:
            where.append("status = ?")
            args.append(status_text)

        if indicator_text:
            cands = list(dict.fromkeys([indicator_text, indicator_text.replace("-", "_"), indicator_text.replace("_", "-")]))
            where.append(f"indicator IN ({','.join('?' * len(cands))})")
            args.extend(cands)

        if region_text:
            norm = region_text.replace(" ", "")
            if norm.endswith("区") and len(norm) > 1:
                norm = norm[:-1]
            cands = list(dict.fromkeys([region_text, norm, norm + "区"]))
            if "region" in cols:
                where.append(f"region IN ({','.join('?' * len(cands))})")
                args.extend(cands)

        if store_text:
            parts = []
            pattern = _like_contains(store_text)
            if "store_name" in cols:
                parts.append("store_name LIKE ? ESCAPE '\\'")
                args.append(pattern)
            if "store_code" in cols:
                parts.append("store_code LIKE ? ESCAPE '\\'")
                args.append(pattern)
            if parts:
                where.append("(" + " OR ".join(parts) + ")")
            else:
                where.append("1 = 0")

        if requester_filter is not None:
            if requester_filter and "requested_by" in cols:
                where.append("requested_by = ?")
                args.append(requester_filter)
            else:
                where.append("1 = 0")

        where_sql = " AND ".join(where)
        total_row = conn.execute(f"SELECT COUNT(*) AS n FROM exemptions WHERE {where_sql}", args).fetchone()
        total = int(total_row["n"]) if total_row else 0
        status_counts: dict[str, int] = {}
        if redact_for_user:
            try:
                count_rows = conn.execute(
                    f"SELECT status, COUNT(*) AS n FROM exemptions WHERE {where_sql} GROUP BY status",
                    args,
                ).fetchall()
                status_counts = {str(r["status"]): int(r["n"]) for r in count_rows}
            except sqlite3.Error:
                status_counts = {}
        order_sql = " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, id DESC"
        select_cols = [c for c in _EXEMPTION_ALLOWED_COLS if c in cols]
        if not select_cols:
            return _error("exemptions 表缺少可输出列", items=[], total=0, **base)
        rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM exemptions WHERE {where_sql}{order_sql} LIMIT ? OFFSET ?",
            (*args, lim, off),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            row = {k: r[k] for k in r.keys()}
            if redact_for_user:
                for drop in _EXEMPTION_USER_DROP:
                    row.pop(drop, None)
            for col, val in list(row.items()):
                if col in ("requested_by", "reviewed_by"):
                    row[col] = mask_account(val)
                elif is_id_card_col(col):
                    row[col] = mask_id_card(val)
                elif isinstance(val, str):
                    row[col] = mask_sensitive_text(val)
            items.append(row)
        result = {"ok": True, "items": items, "total": total, "limit": lim, "offset": off,
                  "full_detail": bool(full_detail)}
        if redact_for_user:
            result["scope"] = "own"
            result["summary"] = {"total": total, "by_status": status_counts}
        return result
    except sqlite3.Error:
        return _error("查询豁免记录失败", items=[], total=0, **base)
    finally:
        conn.close()


def list_stores(region: str = "", province: str = "", supervisor: str = "", q: str = "",
                active_only: bool = True, path: str | Path | None = None) -> list[dict[str, Any]]:
    raw = _cfg_path(path)
    from . import stores as store_mod
    return store_mod.query_stores(
        region=region, province=province, supervisor=supervisor, q=q, active_only=active_only,
        reportdb_path=raw, stores_db_path="", contacts_export_path="", contacts_db_path="", vip_data_dir="", nss_data_dir="",
    )["items"]


def get_store(code_or_name: str, path: str | Path | None = None) -> dict[str, Any] | None:
    raw = _cfg_path(path)
    from . import stores as store_mod
    return store_mod.get_store(
        code_or_name, reportdb_path=raw, stores_db_path="", contacts_export_path="", contacts_db_path="", vip_data_dir="", nss_data_dir="",
    )


def list_supervisors(path: str | Path | None = None) -> list[dict[str, Any]]:
    raw = _cfg_path(path)
    from . import stores as store_mod
    return store_mod.list_supervisors(
        reportdb_path=raw, stores_db_path="", contacts_export_path="", contacts_db_path="", vip_data_dir="", nss_data_dir="",
    )
