"""SQLite 存储层（WAL、外键约束、schema_version 管理）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import config

SCHEMA_VERSION = "9"

LEGACY_SEGMENT_DESC_TOKENS = ("同步", "统一引用", "叠加", "联系人", "既属于各自售后大区")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical_stores (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '',
    province TEXT NOT NULL DEFAULT '',
    city TEXT NOT NULL DEFAULT '',
    district TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired')),
    seq INTEGER NOT NULL DEFAULT 0,
    full_name TEXT NOT NULL DEFAULT '',
    legacy_code TEXT NOT NULL DEFAULT '',
    legacy_name TEXT NOT NULL DEFAULT '',
    store_type TEXT NOT NULL DEFAULT '',
    store_func TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '',
    joined_at TEXT NOT NULL DEFAULT '',
    supervisor_name TEXT NOT NULL DEFAULT '',
    service_managers_json TEXT NOT NULL DEFAULT '[]',
    feishu_ready INTEGER NOT NULL DEFAULT 0,
    tech_support TEXT NOT NULL DEFAULT '',
    tech_director TEXT NOT NULL DEFAULT '',
    tech_region TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    retired_at TEXT NOT NULL DEFAULT '',
    retired_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_canonical_stores_status_region
    ON canonical_stores (status, region, seq);

CREATE TABLE IF NOT EXISTS store_mappings (
    raw_name TEXT PRIMARY KEY,
    raw_code TEXT NOT NULL DEFAULT '',
    target_code TEXT REFERENCES canonical_stores(code) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('mapped', 'pending', 'non_store')),
    source TEXT NOT NULL DEFAULT 'auto',
    confidence TEXT NOT NULL DEFAULT 'low' CHECK (confidence IN ('high', 'medium', 'low', 'manual')),
    group_count INTEGER NOT NULL DEFAULT 0,
    robot_group_count INTEGER NOT NULL DEFAULT 0,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_store_mappings_status ON store_mappings (status, target_code);
CREATE INDEX IF NOT EXISTS idx_store_mappings_raw_code ON store_mappings (raw_code);

CREATE TABLE IF NOT EXISTS owner_profiles (
    owner_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    name_masked TEXT NOT NULL DEFAULT '',
    phone_masked TEXT NOT NULL DEFAULT '',
    phone_hash TEXT NOT NULL DEFAULT '',
    csv_ewid TEXT NOT NULL DEFAULT '',
    external_userids_json TEXT NOT NULL DEFAULT '[]',
    ewid_source TEXT NOT NULL DEFAULT 'none',
    in_user_csv INTEGER NOT NULL DEFAULT 0,
    vehicle_count INTEGER NOT NULL DEFAULT 0,
    owner_type TEXT NOT NULL DEFAULT 'personal' CHECK (owner_type IN ('personal', 'multi_car', 'fleet', 'test_drive', 'unlinked')),
    vip_level TEXT NOT NULL DEFAULT '',
    vip_attr TEXT NOT NULL DEFAULT '',
    series_json TEXT NOT NULL DEFAULT '[]',
    channels_json TEXT NOT NULL DEFAULT '[]',
    primary_store_code TEXT REFERENCES canonical_stores(code) ON DELETE SET NULL,
    primary_store_name TEXT NOT NULL DEFAULT '',
    primary_region TEXT NOT NULL DEFAULT '',
    linked_group_count INTEGER NOT NULL DEFAULT 0,
    customer_type TEXT NOT NULL DEFAULT '',
    gender TEXT NOT NULL DEFAULT '',
    customer_attr TEXT NOT NULL DEFAULT '',
    id_type TEXT NOT NULL DEFAULT '',
    city_region TEXT NOT NULL DEFAULT '',
    relation_roles_json TEXT NOT NULL DEFAULT '[]',
    linked_groups_json TEXT NOT NULL DEFAULT '[]',
    first_delivery_date TEXT NOT NULL DEFAULT '',
    latest_delivery_date TEXT NOT NULL DEFAULT '',
    active_vehicle_count INTEGER NOT NULL DEFAULT 0,
    test_drive_vehicle_count INTEGER NOT NULL DEFAULT 0,
    abnormal_tags_json TEXT NOT NULL DEFAULT '[]',
    data_source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_owner_profiles_type ON owner_profiles (owner_type);
CREATE INDEX IF NOT EXISTS idx_owner_profiles_store ON owner_profiles (primary_store_code);
CREATE INDEX IF NOT EXISTS idx_owner_profiles_phone_hash ON owner_profiles (phone_hash);

CREATE TABLE IF NOT EXISTS vehicle_attribution (
    vin TEXT PRIMARY KEY,
    plate TEXT NOT NULL DEFAULT '',
    user_phone_hash TEXT NOT NULL DEFAULT '',
    owner_phone_hash TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL DEFAULT '',
    user_id TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    aftersales_series TEXT NOT NULL DEFAULT '',
    series TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    base_model TEXT NOT NULL DEFAULT '',
    sale_model TEXT NOT NULL DEFAULT '',
    body_color TEXT NOT NULL DEFAULT '',
    production_date TEXT NOT NULL DEFAULT '',
    sales_channel TEXT NOT NULL DEFAULT '',
    own_store_code TEXT NOT NULL DEFAULT '',
    own_store_name TEXT NOT NULL DEFAULT '',
    delivery_store_code TEXT NOT NULL DEFAULT '',
    delivery_store_name TEXT NOT NULL DEFAULT '',
    data_type TEXT NOT NULL DEFAULT '',
    vip_level TEXT NOT NULL DEFAULT '',
    vip_attr TEXT NOT NULL DEFAULT '',
    abnormal_tag TEXT NOT NULL DEFAULT '',
    delivery_date TEXT NOT NULL DEFAULT '',
    relation_created_at TEXT NOT NULL DEFAULT '',
    owner_name TEXT NOT NULL DEFAULT '',
    user_name TEXT NOT NULL DEFAULT '',
    owner_phone TEXT NOT NULL DEFAULT '',
    user_phone TEXT NOT NULL DEFAULT '',
    owner_name_masked TEXT NOT NULL DEFAULT '',
    user_name_masked TEXT NOT NULL DEFAULT '',
    target_code TEXT REFERENCES canonical_stores(code) ON DELETE SET NULL,
    source TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_vehicle_attr_target ON vehicle_attribution (target_code);
CREATE INDEX IF NOT EXISTS idx_vehicle_attr_plate ON vehicle_attribution (plate);
CREATE INDEX IF NOT EXISTS idx_vehicle_attr_owner ON vehicle_attribution (owner_id);
CREATE INDEX IF NOT EXISTS idx_vehicle_attr_phone_hash ON vehicle_attribution (user_phone_hash);

CREATE TABLE IF NOT EXISTS owner_vehicles (
    owner_id TEXT NOT NULL,
    vin TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'owner_user' CHECK (role IN ('owner_user', 'owner', 'user')),
    is_non_customer INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner_id, vin)
);

CREATE INDEX IF NOT EXISTS idx_owner_vehicles_vin ON owner_vehicles (vin);
CREATE INDEX IF NOT EXISTS idx_owner_vehicles_role ON owner_vehicles (role);

CREATE TABLE IF NOT EXISTS group_assignments (
    room_id TEXT PRIMARY KEY,
    group_name TEXT NOT NULL DEFAULT '',
    in_robot INTEGER NOT NULL DEFAULT 0,
    owner_id TEXT NOT NULL DEFAULT '',
    owner_name TEXT NOT NULL DEFAULT '',
    owner_dept TEXT NOT NULL DEFAULT '',
    raw_store TEXT NOT NULL DEFAULT '',
    raw_theater TEXT NOT NULL DEFAULT '',
    create_time TEXT NOT NULL DEFAULT '',
    member_count INTEGER NOT NULL DEFAULT 0,
    linked_vins_json TEXT NOT NULL DEFAULT '[]',
    linked_owners_json TEXT NOT NULL DEFAULT '[]',
    series_json TEXT NOT NULL DEFAULT '[]',
    target_code TEXT REFERENCES canonical_stores(code) ON DELETE SET NULL,
    target_name TEXT NOT NULL DEFAULT '',
    target_region TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('assigned', 'pending', 'non_store')),
    method TEXT NOT NULL DEFAULT 'pending',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_group_assign_status ON group_assignments (status, target_code);
CREATE INDEX IF NOT EXISTS idx_group_assign_raw_store ON group_assignments (raw_store);
CREATE INDEX IF NOT EXISTS idx_group_assign_region ON group_assignments (target_region);

CREATE TABLE IF NOT EXISTS segments (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'custom' CHECK (category IN ('system', 'region', 'custom')),
    description TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT 'blue',
    is_system INTEGER NOT NULL DEFAULT 0,
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS segment_stores (
    segment_slug TEXT NOT NULL REFERENCES segments(slug) ON DELETE CASCADE,
    store_code TEXT NOT NULL REFERENCES canonical_stores(code) ON DELETE CASCADE,
    added_at TEXT NOT NULL DEFAULT '',
    added_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (segment_slug, store_code)
);

CREATE INDEX IF NOT EXISTS idx_segment_stores_store ON segment_stores (store_code);

CREATE TABLE IF NOT EXISTS user_cohorts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('builtin', 'custom')),
    entity_type TEXT NOT NULL DEFAULT 'vehicle' CHECK (entity_type IN ('person', 'vehicle', 'store')),
    cohort_mode TEXT NOT NULL DEFAULT 'upload' CHECK (cohort_mode IN ('base', 'builtin', 'manual', 'filter', 'upload')),
    filter_rules_json TEXT NOT NULL DEFAULT '{}',
    description TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    template_json TEXT NOT NULL DEFAULT '{}',
    source_name TEXT NOT NULL DEFAULT '',
    relation_source TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL DEFAULT '{}',
    record_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    updated_by TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS user_cohort_records (
    cohort_id TEXT NOT NULL REFERENCES user_cohorts(id) ON DELETE CASCADE,
    record_key TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT '',
    customer_name TEXT NOT NULL DEFAULT '',
    vin TEXT NOT NULL DEFAULT '',
    delivery_date TEXT NOT NULL DEFAULT '',
    plate TEXT NOT NULL DEFAULT '',
    series_name TEXT NOT NULL DEFAULT '',
    aftersales_series TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    data_type TEXT NOT NULL DEFAULT '',
    is_test_drive INTEGER NOT NULL DEFAULT 0,
    store_code TEXT NOT NULL DEFAULT '',
    store_name TEXT NOT NULL DEFAULT '',
    store_type TEXT NOT NULL DEFAULT '',
    store_func TEXT NOT NULL DEFAULT '',
    delivery_store_code TEXT NOT NULL DEFAULT '',
    delivery_store TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    custom_fields_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (cohort_id, record_key)
);

CREATE INDEX IF NOT EXISTS idx_ucr_cohort_vin ON user_cohort_records (cohort_id, vin);
CREATE INDEX IF NOT EXISTS idx_ucr_cohort_store ON user_cohort_records (cohort_id, store_code);
CREATE INDEX IF NOT EXISTS idx_ucr_cohort_date ON user_cohort_records (cohort_id, delivery_date);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT '',
    target_key TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    diff_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log (id DESC);

CREATE TABLE IF NOT EXISTS order_group_links (
    order_no TEXT NOT NULL DEFAULT '',
    vin TEXT NOT NULL DEFAULT '',
    owner_id TEXT NOT NULL DEFAULT '',
    room_id TEXT NOT NULL,
    unionid TEXT NOT NULL DEFAULT '',
    group_create_time TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT '',
    imported_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (room_id, vin)
);

CREATE INDEX IF NOT EXISTS idx_ogl_vin ON order_group_links (vin);
CREATE INDEX IF NOT EXISTS idx_ogl_owner ON order_group_links (owner_id);
CREATE INDEX IF NOT EXISTS idx_ogl_unionid ON order_group_links (unionid);

CREATE TABLE IF NOT EXISTS group_member_owner_links (
    room_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT '',
    imported_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (room_id, owner_id)
);

CREATE INDEX IF NOT EXISTS idx_gmol_owner ON group_member_owner_links (owner_id);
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


def connect_ro(path: str | Path) -> sqlite3.Connection:
    from urllib.parse import quote

    uri = "file:" + quote(str(path)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    _ensure_v3_columns(conn)
    _ensure_v5_columns(conn)
    _ensure_v6_columns(conn)
    _ensure_v7_columns(conn)
    _ensure_v8_columns(conn)
    _ensure_v9_tables(conn)
    if clean_legacy_segment_descriptions(conn):
        conn.commit()
    cur = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    if cur is None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
    elif str(cur["value"]) != SCHEMA_VERSION:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (SCHEMA_VERSION,))
        conn.commit()


def clean_legacy_segment_descriptions(conn: sqlite3.Connection) -> int:
    """幂等清理历史 SQLite 中残留的内部规则或同步说明文案。"""
    rows = conn.execute("SELECT slug, description FROM segments WHERE description != ''").fetchall()
    updates: list[tuple[str, str]] = []
    for r in rows:
        desc = str(r["description"] or "")
        if not any(tok in desc for tok in LEGACY_SEGMENT_DESC_TOKENS):
            continue
        slug = str(r["slug"] or "")
        if slug == "direct-stores":
            new_desc = "直营体系在网售后门店"
        elif slug == "all-active":
            new_desc = "当前全部在网考核售后门店"
        else:
            new_desc = ""
        if new_desc != desc:
            updates.append((new_desc, slug))
    if updates:
        conn.executemany("UPDATE segments SET description = ? WHERE slug = ?", updates)
    return len(updates)


def _ensure_v3_columns(conn: sqlite3.Connection) -> None:
    """兼容旧版 v2 SQLite 库：按需补齐 v3 新增字段与索引（owner_profiles 每次同步重建，必要时迁移 CHECK）。"""
    va_cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_attribution)")}
    for col, ddl in (
        ("owner_phone_hash", "TEXT NOT NULL DEFAULT ''"),
        ("user_id", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_store_code", "TEXT NOT NULL DEFAULT ''"),
        ("data_type", "TEXT NOT NULL DEFAULT ''"),
        ("vip_level", "TEXT NOT NULL DEFAULT ''"),
        ("vip_attr", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_date", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in va_cols:
            conn.execute(f"ALTER TABLE vehicle_attribution ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vehicle_attr_user ON vehicle_attribution (user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vehicle_attr_owner_phone_hash ON vehicle_attribution (owner_phone_hash)")

    op_cols = {r[1] for r in conn.execute("PRAGMA table_info(owner_profiles)")}
    if "vip_level" not in op_cols:
        # 旧表含 v2 CHECK 约束（不含 test_drive），owner_profiles 为纯同步快照表，直接无损重建为 v3 结构
        conn.execute("DROP TABLE IF EXISTS owner_profiles")
        conn.executescript(
            """
            CREATE TABLE owner_profiles (
                owner_id TEXT PRIMARY KEY,
                name_masked TEXT NOT NULL DEFAULT '',
                phone_masked TEXT NOT NULL DEFAULT '',
                phone_hash TEXT NOT NULL DEFAULT '',
                csv_ewid TEXT NOT NULL DEFAULT '',
                external_userids_json TEXT NOT NULL DEFAULT '[]',
                ewid_source TEXT NOT NULL DEFAULT 'none',
                in_user_csv INTEGER NOT NULL DEFAULT 0,
                vehicle_count INTEGER NOT NULL DEFAULT 0,
                owner_type TEXT NOT NULL DEFAULT 'personal' CHECK (owner_type IN ('personal', 'multi_car', 'fleet', 'test_drive', 'unlinked')),
                vip_level TEXT NOT NULL DEFAULT '',
                vip_attr TEXT NOT NULL DEFAULT '',
                series_json TEXT NOT NULL DEFAULT '[]',
                channels_json TEXT NOT NULL DEFAULT '[]',
                primary_store_code TEXT REFERENCES canonical_stores(code) ON DELETE SET NULL,
                primary_store_name TEXT NOT NULL DEFAULT '',
                primary_region TEXT NOT NULL DEFAULT '',
                linked_group_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_owner_profiles_type ON owner_profiles (owner_type);
            CREATE INDEX IF NOT EXISTS idx_owner_profiles_store ON owner_profiles (primary_store_code);
            CREATE INDEX IF NOT EXISTS idx_owner_profiles_phone_hash ON owner_profiles (phone_hash);
            """
        )
    conn.commit()


def _ensure_v5_columns(conn: sqlite3.Connection) -> None:
    """兼容旧版 v3/v4 SQLite 库：幂等补齐 DMS 车主档案三表全字段与 owner_vehicles 多对多关系表。"""
    va_cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_attribution)")}
    for col, ddl in (
        ("brand", "TEXT NOT NULL DEFAULT ''"),
        ("aftersales_series", "TEXT NOT NULL DEFAULT ''"),
        ("base_model", "TEXT NOT NULL DEFAULT ''"),
        ("sale_model", "TEXT NOT NULL DEFAULT ''"),
        ("body_color", "TEXT NOT NULL DEFAULT ''"),
        ("production_date", "TEXT NOT NULL DEFAULT ''"),
        ("own_store_name", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_store_name", "TEXT NOT NULL DEFAULT ''"),
        ("abnormal_tag", "TEXT NOT NULL DEFAULT ''"),
        ("relation_created_at", "TEXT NOT NULL DEFAULT ''"),
        ("owner_name_masked", "TEXT NOT NULL DEFAULT ''"),
        ("user_name_masked", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in va_cols:
            conn.execute(f"ALTER TABLE vehicle_attribution ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vehicle_attr_series ON vehicle_attribution (aftersales_series, series)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vehicle_attr_delivery_date ON vehicle_attribution (delivery_date)")

    op_cols = {r[1] for r in conn.execute("PRAGMA table_info(owner_profiles)")}
    for col, ddl in (
        ("customer_type", "TEXT NOT NULL DEFAULT ''"),
        ("gender", "TEXT NOT NULL DEFAULT ''"),
        ("customer_attr", "TEXT NOT NULL DEFAULT ''"),
        ("id_type", "TEXT NOT NULL DEFAULT ''"),
        ("city_region", "TEXT NOT NULL DEFAULT ''"),
        ("relation_roles_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("linked_groups_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("first_delivery_date", "TEXT NOT NULL DEFAULT ''"),
        ("latest_delivery_date", "TEXT NOT NULL DEFAULT ''"),
        ("active_vehicle_count", "INTEGER NOT NULL DEFAULT 0"),
        ("test_drive_vehicle_count", "INTEGER NOT NULL DEFAULT 0"),
        ("abnormal_tags_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("data_source", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in op_cols:
            conn.execute(f"ALTER TABLE owner_profiles ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_profiles_customer_type ON owner_profiles (customer_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_profiles_region ON owner_profiles (primary_region)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_profiles_vip ON owner_profiles (vip_level)")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS owner_vehicles (
            owner_id TEXT NOT NULL,
            vin TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'owner_user' CHECK (role IN ('owner_user', 'owner', 'user')),
            is_non_customer INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (owner_id, vin)
        );
        CREATE INDEX IF NOT EXISTS idx_owner_vehicles_vin ON owner_vehicles (vin);
        CREATE INDEX IF NOT EXISTS idx_owner_vehicles_role ON owner_vehicles (role);
        """
    )
    conn.commit()


def _ensure_v6_columns(conn: sqlite3.Connection) -> None:
    """兼容旧版 v5 及以下 SQLite 库：幂等补齐车主档案与车辆档案未脱敏全量字段（customer_name/phone/address 等）。"""
    op_cols = {r[1] for r in conn.execute("PRAGMA table_info(owner_profiles)")}
    for col, ddl in (
        ("customer_name", "TEXT NOT NULL DEFAULT ''"),
        ("phone", "TEXT NOT NULL DEFAULT ''"),
        ("address", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in op_cols:
            conn.execute(f"ALTER TABLE owner_profiles ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_profiles_name ON owner_profiles (customer_name)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_profiles_phone ON owner_profiles (phone)")

    va_cols = {r[1] for r in conn.execute("PRAGMA table_info(vehicle_attribution)")}
    for col, ddl in (
        ("owner_name", "TEXT NOT NULL DEFAULT ''"),
        ("user_name", "TEXT NOT NULL DEFAULT ''"),
        ("owner_phone", "TEXT NOT NULL DEFAULT ''"),
        ("user_phone", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in va_cols:
            conn.execute(f"ALTER TABLE vehicle_attribution ADD COLUMN {col} {ddl}")

    # 幂等兜底：历史库已有记录在尚未触发重刷前不出现空白姓名/地址
    conn.execute("UPDATE owner_profiles SET customer_name = name_masked WHERE customer_name = '' AND name_masked != ''")
    conn.execute("UPDATE vehicle_attribution SET owner_name = owner_name_masked WHERE owner_name = '' AND owner_name_masked != ''")
    conn.execute("UPDATE vehicle_attribution SET user_name = user_name_masked WHERE user_name = '' AND user_name_masked != ''")
    conn.commit()


def _ensure_v7_columns(conn: sqlite3.Connection) -> None:
    """兼容旧版 v6 及以下 SQLite 库：幂等补齐双实体（人/车）用户分群与底表筛选建群字段。"""
    uc_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohorts)")}
    for col, ddl in (
        ("entity_type", "TEXT NOT NULL DEFAULT 'vehicle'"),
        ("cohort_mode", "TEXT NOT NULL DEFAULT 'upload'"),
        ("filter_rules_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if col not in uc_cols:
            conn.execute(f"ALTER TABLE user_cohorts ADD COLUMN {col} {ddl}")
    conn.execute(
        "UPDATE user_cohorts SET entity_type = 'vehicle' WHERE entity_type NOT IN ('person', 'vehicle', 'store')"
    )
    conn.execute(
        "UPDATE user_cohorts SET cohort_mode = 'builtin' WHERE (kind = 'builtin' OR is_default = 1) AND cohort_mode = 'upload'"
    )

    ucr_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohort_records)")}
    for col, ddl in (
        ("owner_id", "TEXT NOT NULL DEFAULT ''"),
        ("customer_name", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in ucr_cols:
            conn.execute(f"ALTER TABLE user_cohort_records ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ucr_cohort_owner ON user_cohort_records (cohort_id, owner_id)")
    conn.commit()


def _ensure_v8_columns(conn: sqlite3.Connection) -> None:
    """兼容旧版 v7 及以下 SQLite 库：幂等补齐门店档案 17 项扩展列、三实体（人/车/门店）与手动勾选分群支持。"""
    cs_cols = {r[1] for r in conn.execute("PRAGMA table_info(canonical_stores)")}
    for col, ddl in (
        ("full_name", "TEXT NOT NULL DEFAULT ''"),
        ("legacy_code", "TEXT NOT NULL DEFAULT ''"),
        ("legacy_name", "TEXT NOT NULL DEFAULT ''"),
        ("store_type", "TEXT NOT NULL DEFAULT ''"),
        ("store_func", "TEXT NOT NULL DEFAULT ''"),
        ("address", "TEXT NOT NULL DEFAULT ''"),
        ("email", "TEXT NOT NULL DEFAULT ''"),
        ("joined_at", "TEXT NOT NULL DEFAULT ''"),
        ("supervisor_name", "TEXT NOT NULL DEFAULT ''"),
        ("service_managers_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("feishu_ready", "INTEGER NOT NULL DEFAULT 0"),
        ("tech_support", "TEXT NOT NULL DEFAULT ''"),
        ("tech_director", "TEXT NOT NULL DEFAULT ''"),
        ("tech_region", "TEXT NOT NULL DEFAULT ''"),
        ("note", "TEXT NOT NULL DEFAULT ''"),
        ("retired_at", "TEXT NOT NULL DEFAULT ''"),
        ("retired_reason", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cs_cols:
            conn.execute(f"ALTER TABLE canonical_stores ADD COLUMN {col} {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_stores_type ON canonical_stores (store_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_stores_func ON canonical_stores (store_func)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_stores_legacy_code ON canonical_stores (legacy_code)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_canonical_stores_supervisor ON canonical_stores (supervisor_name)")

    # 若旧版 user_cohorts 的 CHECK 约束不含 'store' 或 'manual'，在关闭外键级联状态下无损重建表结构
    uc_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'user_cohorts'"
    ).fetchone()
    uc_ddl = str(uc_row["sql"] or "") if uc_row is not None else ""
    if uc_ddl and ("'store'" not in uc_ddl or "'manual'" not in uc_ddl):
        conn.commit()
        fk_prev = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute("DROP TABLE IF EXISTS user_cohorts__v8")
                conn.execute(
                    """
                    CREATE TABLE user_cohorts__v8 (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'custom' CHECK (kind IN ('builtin', 'custom')),
                        entity_type TEXT NOT NULL DEFAULT 'vehicle' CHECK (entity_type IN ('person', 'vehicle', 'store')),
                        cohort_mode TEXT NOT NULL DEFAULT 'upload' CHECK (cohort_mode IN ('base', 'builtin', 'manual', 'filter', 'upload')),
                        filter_rules_json TEXT NOT NULL DEFAULT '{}',
                        description TEXT NOT NULL DEFAULT '',
                        is_default INTEGER NOT NULL DEFAULT 0,
                        template_json TEXT NOT NULL DEFAULT '{}',
                        source_name TEXT NOT NULL DEFAULT '',
                        relation_source TEXT NOT NULL DEFAULT '',
                        stats_json TEXT NOT NULL DEFAULT '{}',
                        record_count INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL DEFAULT '',
                        created_by TEXT NOT NULL DEFAULT '',
                        updated_by TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO user_cohorts__v8(
                        id, name, kind, entity_type, cohort_mode, filter_rules_json,
                        description, is_default, template_json, source_name, relation_source,
                        stats_json, record_count, created_at, updated_at, created_by, updated_by
                    )
                    SELECT
                        id, name, kind, entity_type, cohort_mode, filter_rules_json,
                        description, is_default, template_json, source_name, relation_source,
                        stats_json, record_count, created_at, updated_at, created_by, updated_by
                    FROM user_cohorts
                    """
                )
                conn.execute("DROP TABLE user_cohorts")
                conn.execute("ALTER TABLE user_cohorts__v8 RENAME TO user_cohorts")
        finally:
            conn.execute(f"PRAGMA foreign_keys = {'ON' if fk_prev else 'OFF'}")

    ucr_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_cohort_records)")}
    for col, ddl in (
        ("store_type", "TEXT NOT NULL DEFAULT ''"),
        ("store_func", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in ucr_cols:
            conn.execute(f"ALTER TABLE user_cohort_records ADD COLUMN {col} {ddl}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ucr_cohort_store_type ON user_cohort_records (cohort_id, store_type)"
    )
    conn.commit()


def _ensure_v9_tables(conn: sqlite3.Connection) -> None:
    """兼容旧版 v8 及以下 SQLite 库：幂等补齐订单-车辆-企微客户群关联持久化表。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS order_group_links (
            order_no TEXT NOT NULL DEFAULT '',
            vin TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            room_id TEXT NOT NULL,
            unionid TEXT NOT NULL DEFAULT '',
            group_create_time TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL DEFAULT '',
            imported_at TEXT NOT NULL DEFAULT '',
            imported_by TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (room_id, vin)
        );
        CREATE INDEX IF NOT EXISTS idx_ogl_vin ON order_group_links (vin);
        CREATE INDEX IF NOT EXISTS idx_ogl_owner ON order_group_links (owner_id);
        CREATE INDEX IF NOT EXISTS idx_ogl_unionid ON order_group_links (unionid);
        CREATE TABLE IF NOT EXISTS group_member_owner_links (
            room_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            group_name TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL DEFAULT '',
            imported_at TEXT NOT NULL DEFAULT '',
            imported_by TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (room_id, owner_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gmol_owner ON group_member_owner_links (owner_id);
        """
    )
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def log_audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    actor_role: str = "",
    action: str,
    target_type: str = "",
    target_key: str = "",
    summary: str = "",
    diff: dict | None = None,
    ts: str | None = None,
) -> None:
    import json

    conn.execute(
        "INSERT INTO audit_log(ts, actor, actor_role, action, target_type, target_key, summary, diff_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ts or config.now_beijing(),
            actor or "system",
            actor_role or "",
            action,
            target_type,
            target_key,
            summary,
            json.dumps(diff or {}, ensure_ascii=False),
        ),
    )
