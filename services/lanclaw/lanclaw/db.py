"""LanClaw 云爪通知中心数据库层（WAL 模式，支持并发读写与去重统计）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notify_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uid TEXT UNIQUE,
    created_at TEXT NOT NULL,
    log_date TEXT NOT NULL,
    system_id TEXT NOT NULL,
    system_name TEXT NOT NULL,
    scene TEXT NOT NULL DEFAULT '',
    rule_id TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL,              -- notify | todo
    sub_type TEXT NOT NULL DEFAULT '',  -- text | interactive | file | chat_text | chat_card | webhook | card_patch | todo_create | todo_update | todo_complete
    recipient_key TEXT NOT NULL DEFAULT '',
    recipient_name TEXT NOT NULL DEFAULT '',
    recipient_role TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    store_code TEXT NOT NULL DEFAULT '',
    store_name TEXT NOT NULL DEFAULT '',
    biz_key TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    content_preview TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,               -- sent | completed | failed | skipped | dry_run
    error_message TEXT NOT NULL DEFAULT '',
    remote_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_notify_logs_date_sys ON notify_logs(log_date, system_id);
CREATE INDEX IF NOT EXISTS idx_notify_logs_sys_ch ON notify_logs(system_id, channel, status);
CREATE INDEX IF NOT EXISTS idx_notify_logs_created ON notify_logs(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_notify_logs_recip ON notify_logs(recipient_key);

CREATE TABLE IF NOT EXISTS phone_cache (
    phone TEXT PRIMARY KEY,
    open_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS system_rules_registry (
    system_id TEXT PRIMARY KEY,
    system_name TEXT NOT NULL,
    manage_path TEXT NOT NULL DEFAULT '/notifications',
    rules_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS rule_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    system_id TEXT NOT NULL,
    system_name TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '管理员',
    action TEXT NOT NULL DEFAULT 'update',
    rule_id TEXT NOT NULL DEFAULT '',
    rule_name TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_rule_audit_created ON rule_audit_logs(created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_rule_audit_sys ON rule_audit_logs(system_id, created_at DESC);

CREATE TABLE IF NOT EXISTS kv_cache (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def get_kv(conn: sqlite3.Connection, key: str) -> str:
    k = str(key or "").strip()
    if not k:
        return ""
    row = conn.execute("SELECT v FROM kv_cache WHERE k = ?", (k,)).fetchone()
    return str(row["v"] or "") if row else ""


def set_kv(conn: sqlite3.Connection, key: str, value: str, *, updated_at: str = "") -> None:
    k = str(key or "").strip()
    if not k:
        return
    ts = str(updated_at or config.beijing_now_str()).strip()
    with conn:
        conn.execute(
            """
            INSERT INTO kv_cache(k, v, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(k) DO UPDATE SET
                v = excluded.v,
                updated_at = excluded.updated_at
            """,
            (k, str(value or ""), ts),
        )


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    target = Path(path) if path is not None else config.db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA_SQL)
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(system_rules_registry)").fetchall()}
    if "updated_by" not in cols:
        conn.execute("ALTER TABLE system_rules_registry ADD COLUMN updated_by TEXT NOT NULL DEFAULT ''")
    pc_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(phone_cache)").fetchall()}
    if "name" not in pc_cols:
        conn.execute("ALTER TABLE phone_cache ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    return conn
