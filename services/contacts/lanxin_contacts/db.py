"""SQLite 存储层（WAL、外键约束、schema_version 管理）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

SCHEMA_VERSION = "2"

_V2_STORE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("full_name", "TEXT NOT NULL DEFAULT ''"),
    ("legacy_code", "TEXT NOT NULL DEFAULT ''"),
    ("legacy_name", "TEXT NOT NULL DEFAULT ''"),
    ("store_type", "TEXT NOT NULL DEFAULT ''"),
    ("store_func", "TEXT NOT NULL DEFAULT ''"),
    ("address", "TEXT NOT NULL DEFAULT ''"),
    ("email", "TEXT NOT NULL DEFAULT ''"),
    ("joined_at", "TEXT NOT NULL DEFAULT ''"),
    ("tech_support", "TEXT NOT NULL DEFAULT ''"),
    ("tech_director", "TEXT NOT NULL DEFAULT ''"),
    ("tech_region", "TEXT NOT NULL DEFAULT ''"),
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stores (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    region TEXT NOT NULL,
    province TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    district TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    retired_at TEXT NOT NULL DEFAULT '',
    retired_reason TEXT NOT NULL DEFAULT '',
    retired_by TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_stores_status_seq ON stores (status, seq);
CREATE INDEX IF NOT EXISTS idx_stores_region ON stores (region);

CREATE TABLE IF NOT EXISTS store_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_code TEXT NOT NULL REFERENCES stores(code) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('supervisor', 'service_manager')),
    slot INTEGER NOT NULL CHECK (slot >= 1 AND slot <= 4),
    name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    open_id TEXT NOT NULL DEFAULT '',
    open_id_resolved_at TEXT NOT NULL DEFAULT '',
    UNIQUE (store_code, role, slot)
);

CREATE INDEX IF NOT EXISTS idx_contacts_store ON store_contacts (store_code, role, slot);
CREATE INDEX IF NOT EXISTS idx_contacts_phone ON store_contacts (phone);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    store_code TEXT NOT NULL DEFAULT '',
    store_name TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    diff_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_store ON audit_log (store_code, id DESC);

CREATE TABLE IF NOT EXISTS feishu_todos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_code TEXT NOT NULL,
    recipient_open_id TEXT NOT NULL,
    recipient_role TEXT NOT NULL DEFAULT 'supervisor' CHECK (recipient_role IN ('supervisor', 'store', 'admin')),
    task_guid TEXT NOT NULL,
    task_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'completed')),
    summary TEXT NOT NULL DEFAULT '',
    reopen_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT NOT NULL DEFAULT '',
    UNIQUE (store_code, recipient_open_id, recipient_role)
);

CREATE INDEX IF NOT EXISTS idx_feishu_todos_status ON feishu_todos (status, store_code);

CREATE TABLE IF NOT EXISTS supervisors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    phone TEXT NOT NULL DEFAULT '',
    open_id TEXT NOT NULL DEFAULT '',
    open_id_resolved_at TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS supervisor_regions (
    region TEXT PRIMARY KEY,
    supervisor_id INTEGER NOT NULL REFERENCES supervisors(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_supervisor_regions_sup ON supervisor_regions (supervisor_id);
"""


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    target = config.db_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    init_schema(conn)
    return conn


def _migrate_feishu_todos_role_check(conn: sqlite3.Connection) -> None:
    """兼容旧库：若既有 feishu_todos 表的 CHECK 约束不含 'store'，事务内无损重建并保留全部行与索引。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'feishu_todos'"
    ).fetchone()
    if row is None:
        return
    ddl = str(row["sql"] or "")
    if "'store'" in ddl:
        return
    with conn:
        conn.execute("DROP TABLE IF EXISTS feishu_todos__migrating")
        conn.execute(
            """
            CREATE TABLE feishu_todos__migrating (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                store_code TEXT NOT NULL,
                recipient_open_id TEXT NOT NULL,
                recipient_role TEXT NOT NULL DEFAULT 'supervisor' CHECK (recipient_role IN ('supervisor', 'store', 'admin')),
                task_guid TEXT NOT NULL,
                task_url TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'completed')),
                summary TEXT NOT NULL DEFAULT '',
                reopen_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT '',
                UNIQUE (store_code, recipient_open_id, recipient_role)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO feishu_todos__migrating(
                id, store_code, recipient_open_id, recipient_role, task_guid, task_url,
                status, summary, reopen_count, created_at, updated_at, completed_at
            )
            SELECT
                id, store_code, recipient_open_id, recipient_role, task_guid, task_url,
                status, summary, reopen_count, created_at, updated_at, completed_at
            FROM feishu_todos
            """
        )
        conn.execute("DROP TABLE feishu_todos")
        conn.execute("ALTER TABLE feishu_todos__migrating RENAME TO feishu_todos")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_feishu_todos_status ON feishu_todos (status, store_code)"
        )


def _ensure_v2_columns(conn: sqlite3.Connection) -> None:
    """幂等补齐 Schema v2 新增的 11 个门店扩展列，随后再建新列索引（兼容旧 v1 库无缝升级）。"""
    existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(stores)").fetchall()}
    missing = [(col, ddl) for col, ddl in _V2_STORE_COLUMNS if col not in existing]
    if missing:
        with conn:
            for col, ddl in missing:
                conn.execute(f"ALTER TABLE stores ADD COLUMN {col} {ddl}")
    with conn:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_stores_store_type ON stores (store_type)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_stores_legacy_code ON stores (legacy_code)")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    _migrate_feishu_todos_role_check(conn)
    _ensure_v2_columns(conn)
    cur = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if cur is None or str(cur["value"]) != SCHEMA_VERSION:
        with conn:
            set_meta(conn, "schema_version", SCHEMA_VERSION)


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def all_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM meta").fetchall()
    }


def list_feishu_todos(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
) -> list[dict[str, str | int]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM feishu_todos WHERE status = ? ORDER BY store_code, recipient_role, recipient_open_id",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM feishu_todos ORDER BY store_code, recipient_role, recipient_open_id"
        ).fetchall()
    return [dict(r) for r in rows]


def upsert_feishu_todo_row(
    conn: sqlite3.Connection,
    *,
    store_code: str,
    recipient_open_id: str,
    recipient_role: str,
    task_guid: str,
    task_url: str = "",
    summary: str = "",
    reopen_count: int = 0,
    now: str | None = None,
) -> None:
    ts = now or config.now_beijing()
    conn.execute(
        "INSERT INTO feishu_todos("
        "  store_code, recipient_open_id, recipient_role, task_guid, task_url, "
        "  status, summary, reopen_count, created_at, updated_at, completed_at"
        ") VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, '') "
        "ON CONFLICT(store_code, recipient_open_id, recipient_role) DO UPDATE SET "
        "  task_guid = excluded.task_guid, "
        "  task_url = CASE WHEN excluded.task_url != '' THEN excluded.task_url ELSE feishu_todos.task_url END, "
        "  status = 'open', "
        "  summary = excluded.summary, "
        "  reopen_count = excluded.reopen_count, "
        "  updated_at = excluded.updated_at, "
        "  completed_at = ''",
        (
            store_code,
            recipient_open_id,
            recipient_role,
            task_guid,
            task_url,
            summary,
            int(reopen_count),
            ts,
            ts,
        ),
    )


def mark_feishu_todo_completed(
    conn: sqlite3.Connection,
    *,
    store_code: str,
    recipient_open_id: str,
    recipient_role: str,
    now: str | None = None,
) -> None:
    ts = now or config.now_beijing()
    conn.execute(
        "UPDATE feishu_todos SET status = 'completed', completed_at = ?, updated_at = ? "
        "WHERE store_code = ? AND recipient_open_id = ? AND recipient_role = ?",
        (ts, ts, store_code, recipient_open_id, recipient_role),
    )
