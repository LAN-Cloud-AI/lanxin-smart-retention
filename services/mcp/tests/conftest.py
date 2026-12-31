"""共享测试夹具：RSA 密钥、JWT 构造、合成只读数据集与 Settings。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from jwt.algorithms import RSAAlgorithm
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
import pytest

from lanxin_mcp.auth import CasdoorTokenVerifier
from lanxin_mcp.config import DEFAULT_SCOPES, Settings

RESOURCE_URL = "https://mcp.example.invalid/mcp"
ISSUER = "https://sso.example.invalid"
RESOURCE_METADATA_URL = "https://mcp.example.invalid/.well-known/oauth-protected-resource/mcp"

VIN_A = "LTESTVIN000000001"
VIN_B = "LTESTVIN000000002"
VIN_C = "LTESTVIN000000003"
VIN_D = "LTESTVIN000000004"
VIN_E = "LTESTVIN000000005"
VIN_F = "LTESTVIN000000006"


@pytest.fixture(scope="session")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def rsa_pem(rsa_key) -> bytes:
    return rsa_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


@pytest.fixture(scope="session")
def rsa_key_2():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def public_jwk(rsa_key) -> dict[str, Any]:
    jwk = json.loads(RSAAlgorithm.to_jwk(rsa_key.public_key()))
    jwk.update({"kid": "kid-1", "alg": "RS256", "use": "sig"})
    return jwk


@pytest.fixture
def jwks(public_jwk) -> dict[str, Any]:
    return {"keys": [public_jwk]}


def base_claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": RESOURCE_URL,
        "tokenType": "access-token",
        "owner": "lanxin",
        "sub": "user-sub-1",
        "name": "alice",
        "displayName": "Alice",
        "email": "alice@localhost",
        "roles": ["lanxin-admin"],
        "iat": now,
        "nbf": now - 5,
        "exp": now + 3600,
        "jti": "jti-test-1",
        "azp": "client-1",
        "scope": "openid mcp:read",
    }
    for key, value in overrides.items():
        if value is None:
            claims.pop(key, None)
        else:
            claims[key] = value
    return claims


def sign_token(rsa_pem: bytes, claims: dict[str, Any], *, kid: str | None = "kid-1",
               algorithm: str = "RS256", secret: str | None = None) -> str:
    headers = {"kid": kid} if kid is not None else None
    if algorithm == "HS256":
        return jwt.encode(claims, secret or "synthetic-hmac-secret-for-tests-0123456789", algorithm=algorithm, headers=headers)
    key = secret.encode() if secret else rsa_pem
    return jwt.encode(claims, key, algorithm=algorithm, headers=headers)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture
def sample_data(tmp_path: Path) -> SimpleNamespace:
    root = tmp_path / "sample"
    reportdb_path = root / "reportdb" / "reportdb.sqlite3"
    reportdb_path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(reportdb_path))
    conn.executescript(
        """
        CREATE TABLE stores (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT, province TEXT, city TEXT, district TEXT,
            seq INTEGER NOT NULL, direct_order INTEGER, active INTEGER NOT NULL DEFAULT 1, source TEXT,
            in_bitable INTEGER NOT NULL DEFAULT 0, updated_at TEXT, supervisor TEXT, supervisor_phone TEXT
        );
        CREATE TABLE snapshots (
            snapshot_date TEXT PRIMARY KEY, ingested_at TEXT NOT NULL, source TEXT, files TEXT,
            row_counts TEXT, region_mode TEXT, calc_ms INTEGER
        );
        CREATE TABLE report_results (
            snapshot_date TEXT NOT NULL, table_key TEXT NOT NULL, region_mode TEXT NOT NULL,
            computed_at TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, table_key, region_mode)
        );
        CREATE TABLE first_service (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, vin TEXT, src_region TEXT,
            store_code TEXT, store_name TEXT, deliver_date TEXT, due_date TEXT, assess_month TEXT,
            done TEXT, actual_date TEXT, actual_store_code TEXT, actual_store_name TEXT,
            work_order_no TEXT, region TEXT, in_scope INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE second_service (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, vin TEXT, src_region TEXT,
            store_code TEXT, store_name TEXT, first_date TEXT, due_date TEXT, assess_month TEXT,
            done TEXT, actual_date TEXT, actual_store_code TEXT, actual_store_name TEXT,
            work_order_no TEXT, region TEXT, in_scope INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE new_policy (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, vin TEXT, src_region TEXT,
            store_code TEXT, store_name TEXT, deliver_date TEXT, assess_month TEXT, done TEXT,
            remark TEXT, effective_time TEXT, insure_region TEXT, insure_store_code TEXT,
            insure_store_name TEXT, insurance_attr TEXT, region TEXT, in_scope INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE renewal (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, vin TEXT, src_region TEXT,
            store_code TEXT, store_name TEXT, insurance_attr TEXT, expire_time TEXT, assess_month TEXT,
            done TEXT, remark TEXT, effective_time TEXT, renew_region TEXT, renew_store_code TEXT,
            renew_store_name TEXT, region TEXT, in_scope INTEGER NOT NULL DEFAULT 1, origin TEXT,
            PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE task_items (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, seq TEXT, src_region TEXT,
            store_code TEXT, store_name TEXT, task_code TEXT, task_type TEXT, task_status TEXT,
            series TEXT, vin TEXT, user_name TEXT, user_phone TEXT, owner_name TEXT, owner_phone TEXT,
            next_appt_time TEXT, appt_no TEXT, created_at TEXT, due_date TEXT, first_visit_date TEXT,
            first_visitor TEXT, status TEXT, closed_at TEXT, region TEXT,
            in_scope INTEGER NOT NULL DEFAULT 1, PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE stock_items (
            snapshot_date TEXT NOT NULL, row_no INTEGER NOT NULL, seq TEXT, store_name TEXT,
            store_code TEXT, part_no TEXT, part_name TEXT, model TEXT, available_qty,
            PRIMARY KEY (snapshot_date, row_no)
        );
        CREATE TABLE exemptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, vin TEXT NOT NULL, vin_key TEXT NOT NULL,
            indicator TEXT NOT NULL, store_code TEXT, store_name TEXT, region TEXT,
            reason_category TEXT NOT NULL, reason TEXT NOT NULL, evidence TEXT,
            requested_by TEXT NOT NULL, requested_at TEXT NOT NULL, request_snapshot TEXT,
            status TEXT NOT NULL DEFAULT 'pending', reviewed_by TEXT, reviewed_at TEXT,
            review_comment TEXT, effective_from TEXT, expires_at TEXT,
            kind TEXT NOT NULL DEFAULT 'exempt'
        );
        """
    )

    stores_rows = [
        ("TST0001", "样例甲城服务中心", "华南区", "广东省", "甲城市", "甲区", 1, 1, 1, "seed", 1,
         "2026-01-02 08:00:00", "张督导", "00000000001"),
        ("TST0002", "样例乙城服务中心", "华北区", "北京市", "乙城市", "乙区", 2, 0, 1, "seed", 1,
         "2026-01-02 08:00:00", "李督导", "00000000002"),
        ("TST0003", "已停用服务中心", "华南区", "广东省", "丙城市", "丙区", 3, 0, 0, "seed", 0,
         "2026-01-02 08:00:00", "张督导", "00000000001"),
    ]
    conn.executemany(
        "INSERT INTO stores(code,name,region,province,city,district,seq,direct_order,active,source,"
        "in_bitable,updated_at,supervisor,supervisor_phone) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        stores_rows,
    )
    conn.executemany(
        "INSERT INTO snapshots(snapshot_date,ingested_at,source,files,row_counts,region_mode,calc_ms) "
        "VALUES (?,?,?,?,?,?,?)",
        [
            ("2026-01-02", "2026-01-02 08:30:00", "test",
             json.dumps(["first.xlsx"]), json.dumps({"first_service": 2}), "store", 12),
            ("2026-01-01", "2026-01-01 08:30:00", "test", "[]", "{}", "store", 10),
        ],
    )
    payload_latest = {"blocks": [{"title": "汇总", "rows": [["样例", 1]]}], "meta": {"source": "test"}}
    conn.executemany(
        "INSERT INTO report_results(snapshot_date,table_key,region_mode,computed_at,payload) "
        "VALUES (?,?,?,?,?)",
        [
            ("2026-01-02", "summary", "store", "2026-01-02 08:31:00",
             json.dumps(payload_latest, ensure_ascii=False)),
            ("2026-01-01", "summary", "store", "2026-01-01 08:31:00",
             json.dumps({"blocks": [], "meta": {"source": "old"}}, ensure_ascii=False)),
            ("2026-01-02", "direct-stores", "store", "2026-01-02 08:31:00",
             json.dumps({"blocks": [{"rows": [["样例甲城服务中心", 2, 2, 1.0]]}]}, ensure_ascii=False)),
        ],
    )

    detail_date = "2026-01-02"
    conn.executemany(
        "INSERT INTO first_service(snapshot_date,row_no,vin,src_region,store_code,store_name,deliver_date,"
        "due_date,assess_month,done,region,in_scope) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (detail_date, 1, VIN_A, "华南区", "TST0001", "样例甲城服务中心", "2025-12-01",
             "2026-02-28", "2026-01", "否", "华南区", 1),
            (detail_date, 2, VIN_E, "华北区", "TST0002", "样例乙城服务中心", "2025-12-15",
             "2026-03-15", "2026-01", "是", "华北区", 1),
        ],
    )
    conn.execute(
        "INSERT INTO second_service(snapshot_date,row_no,vin,src_region,store_code,store_name,"
        "due_date,done,region,in_scope) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (detail_date, 1, VIN_B, "华南区", "TST0001", "样例甲城服务中心", "2026-05-01", "否", "华南区", 1),
    )
    conn.execute(
        "INSERT INTO new_policy(snapshot_date,row_no,vin,src_region,store_code,store_name,"
        "insure_store_code,insure_store_name,done,region,in_scope) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (detail_date, 1, VIN_C, "华南区", "TST0001", "样例甲城服务中心",
         "TST0001", "样例甲城服务中心", "否", "华南区", 1),
    )
    conn.execute(
        "INSERT INTO renewal(snapshot_date,row_no,vin,src_region,store_code,store_name,"
        "done,region,in_scope,origin) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (detail_date, 1, VIN_D, "华北区", "TST0002", "样例乙城服务中心", "否", "华北区", 1, "renewal"),
    )
    conn.executemany(
        "INSERT INTO task_items(snapshot_date,row_no,vin,user_name,user_phone,owner_name,owner_phone,"
        "store_code,store_name,task_code,region,in_scope) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (detail_date, 1, VIN_A, "张三", "00000000001", "李四", "00000000002",
             "TST0001", "样例甲城服务中心", "TASK-1", "华南区", 1),
            (detail_date, 2, VIN_E, "王五", "00000000003", "赵六", "00000000004",
             "TST0002", "样例乙城服务中心", "TASK-2", "华北区", 1),
        ],
    )
    conn.executemany(
        "INSERT INTO stock_items(snapshot_date,row_no,store_name,store_code,part_no,part_name,available_qty) "
        "VALUES (?,?,?,?,?,?,?)",
        [
            (detail_date, 1, "样例甲城服务中心", "TST0001", "PART-1", "机油滤芯", 5),
            (detail_date, 2, "样例乙城服务中心", "TST0002", "PART-2", "空气滤芯", 3),
        ],
    )
    conn.executemany(
        "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,"
        "requested_by,requested_at,request_snapshot,status,effective_from,kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (VIN_F, VIN_F, "first_service", "TST0001", "样例甲城服务中心", "华南区", "其他",
             "测试豁免", "张督导", "2026-01-02 10:00:00", "2026-01-02", "pending", None, "exempt"),
            (VIN_B, VIN_B, "renewal", "TST0002", "样例乙城服务中心", "华北区", "出口车挂店",
             "已批准豁免", "李督导", "2026-01-01 10:00:00", "2026-01-01", "approved", "2026-01-01", "exempt"),
        ],
    )
    conn.commit()
    conn.close()

    nss_dir = root / "nss"
    nss_dir.mkdir(parents=True, exist_ok=True)
    _write_json(nss_dir / "stores.json", {
        "synced_at": "2026-01-02 08:00:00",
        "count": 2,
        "stores": [
            {"code": "NSS1", "name": "门店甲", "aliases": ["甲别名"], "region": "华北",
             "supervisors": [{"name": "张督导", "phone": "00000000001"}]},
            {"code": "NSS2", "name": "门店乙", "aliases": [], "region": "华东", "supervisors": []},
        ],
    })
    _write_json(nss_dir / "supervisors.json", {
        "synced_at": "2026-01-02 08:00:00",
        "count": 2,
        "supervisors": [
            {"region": "华北", "people": [{"name": "张督导"}], "stores": ["门店甲"]},
            {"region": "华东", "people": [{"name": "李督导"}], "stores": ["门店乙"]},
        ],
    })
    _write_json(nss_dir / "sent_log.json", {
        "updated_at": "2026-01-02T09:00:00+08:00",
        "items": [
            {"key": f"{VIN_A}:2026-01-02", "vin": VIN_A, "due_date": "2026-01-02",
             "sent_at": "2026-01-02T09:00:00+08:00", "store": "门店甲",
             "recipients": [{"name": "张三", "phone": "00000000001", "open_id": "ou_test_1", "role": "manager"}]},
            {"key": f"{VIN_B}:2025-12-31", "vin": VIN_B, "due_date": "2025-12-31",
             "sent_at": "2025-12-31T09:00:00+08:00", "store": "门店乙",
             "recipients": [{"name": "李四", "phone": "00000000002", "open_id": "ou_test_2", "role": "supervisor"}]},
        ],
    })
    _write_json(nss_dir / "vehicles.json", {
        "imported_at": "2026-01-02 08:00:00",
        "count": 3,
        "vehicles": [
            {"vin": VIN_A, "due_date": "2026-01-02", "store": "门店甲", "store_code": "NSS1"},
            {"vin": VIN_E, "due_date": "2026-01-03", "store": "门店甲", "store_code": "NSS1"},
            {"vin": VIN_F, "due_date": "2026-01-04", "store": "不存在门店", "store_code": "NOPE"},
        ],
    })
    _write_json(nss_dir / "weekly_report_state.json", {
        "2026-01-05": {"status": "sent"},
    })
    reports_dir = nss_dir / "weekly_reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "2026-01-05_weekly.xlsx").write_bytes(b"x" * 1024)
    (reports_dir / "2025-12-29_weekly.xlsx").write_bytes(b"y" * 512)
    outside = root / "outside.xlsx"
    outside.write_bytes(b"z" * 2048)
    try:
        os.symlink(outside, reports_dir / "2026-01-12_weekly.xlsx")
    except OSError:
        pass

    vip_dir = root / "vip"
    vip_dir.mkdir(parents=True, exist_ok=True)
    _write_json(vip_dir / "vip_cache.json", {
        "synced_at": "2026-01-02 08:00:00",
        "count": 2,
        "by_vin": {
            VIN_A: {"vin": VIN_A, "name": "张三", "customer_category": "战略合作伙伴",
                    "vip_level": "S级", "vip_attrs": "某客户", "series": "YC-7",
                    "phone": "00000000001"},
            VIN_D: {"vin": VIN_D, "name": "李四", "customer_category": "普通客户",
                    "vip_level": "A级", "vip_attrs": "", "series": "YC-X5",
                    "phone": "00000000003"},
        },
    })
    _write_json(vip_dir / "sent_tasks.json", {
        "updated_at": "2026-01-02 09:00:00",
        "tasks": {
            "T1": {"vin": VIN_A, "sent_at": "2026-01-02 09:00:00", "name": "张三",
                   "region": "华北", "vip_level": "S级", "recipients": ["张三"]},
        },
    })
    _write_json(vip_dir / "store_directory.json", {
        "synced_at": "2026-01-02 08:00:00",
        "regions": ["华北", "华东"],
        "stores": [
            {"code": "DIR1", "name": "目录门店甲", "region": "华北", "province": "北京市",
             "city": "北京市", "district": "朝阳区",
             "supervisor": {"name": "张督导", "phone": "00000000001", "open_id": "ou_dir_1"}},
            {"code": "DIR2", "name": "目录门店乙", "region": "华东", "province": "上海市",
             "city": "上海市", "district": "浦东新区",
             "supervisor": {"name": "李督导", "phone": "00000000002", "open_id": "ou_dir_2"}},
        ],
    })
    _write_json(vip_dir / "recipients_list.json", {
        "synced_at": "2026-01-02 08:00:00",
        "count": 2,
        "recipients": [
            {"id": "R1", "name": "张三", "open_id": "ou_secret_recipient_1",
             "phone": "00000000001", "token": "synthetic-recipient-token",
             "regions": ["华北"], "levels": ["S级"], "role": "admin", "role_label": "管理员"},
            {"id": "R2", "name": "李四", "open_id": "ou_secret_recipient_2",
             "regions": ["华东"], "levels": ["A级"], "role": "supervisor", "role_label": "督导"},
        ],
    })
    _write_json(vip_dir / "run_manifest.json", {
        "started_at": "2026-01-02 09:00:00",
        "finished_at": "2026-01-02 09:02:00",
        "ok": True,
        "crawl": {"status": "ok", "crawledAt": "2026-01-02 09:00:10",
                  "file": "/secret/path/should-not-leak.xlsx"},
        "notify": {
            "task_count": 10, "vip_cache_count": 2, "recipient_count": 2, "matched": 1,
            "sent": 1, "failed": 0, "dry_run": False,
            "details": [{"name": "张三", "vin": VIN_A}],
        },
    })

    groups_db_path = root / "groups" / "store_groups.sqlite3"
    groups_db_path.parent.mkdir(parents=True, exist_ok=True)
    gconn = sqlite3.connect(str(groups_db_path))
    gconn.executescript(
        """
        CREATE TABLE canonical_stores (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT '',
            full_name TEXT NOT NULL DEFAULT '',
            legacy_code TEXT NOT NULL DEFAULT '',
            legacy_name TEXT NOT NULL DEFAULT '',
            store_type TEXT NOT NULL DEFAULT '',
            store_func TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            province TEXT NOT NULL DEFAULT '',
            city TEXT NOT NULL DEFAULT '',
            district TEXT NOT NULL DEFAULT '',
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
            retired_reason TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE store_mappings (
            raw_name TEXT PRIMARY KEY,
            raw_code TEXT NOT NULL DEFAULT '',
            target_code TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'mapped'
        );
        CREATE TABLE group_attributions (
            room_id TEXT PRIMARY KEY,
            target_code TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE segments (
            slug TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'custom',
            is_system INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 100,
            updated_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE segment_stores (
            segment_slug TEXT NOT NULL,
            store_code TEXT NOT NULL,
            PRIMARY KEY (segment_slug, store_code)
        );
        CREATE TABLE owner_profiles (
            owner_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL DEFAULT '',
            name_masked TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            phone_masked TEXT NOT NULL DEFAULT '',
            owner_type TEXT NOT NULL DEFAULT 'personal',
            customer_type TEXT NOT NULL DEFAULT '个人',
            vip_level TEXT NOT NULL DEFAULT '',
            primary_store_code TEXT DEFAULT '',
            primary_store_name TEXT NOT NULL DEFAULT '',
            primary_region TEXT NOT NULL DEFAULT '',
            vehicle_count INTEGER NOT NULL DEFAULT 0,
            latest_delivery_date TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE vehicle_attribution (
            vin TEXT PRIMARY KEY,
            plate TEXT NOT NULL DEFAULT '',
            brand TEXT NOT NULL DEFAULT '云驰',
            aftersales_series TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            data_type TEXT NOT NULL DEFAULT '已交付',
            vip_level TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '',
            target_code TEXT DEFAULT '',
            own_store_code TEXT NOT NULL DEFAULT '',
            own_store_name TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            owner_name_masked TEXT NOT NULL DEFAULT '',
            owner_phone TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            user_name_masked TEXT NOT NULL DEFAULT '',
            user_phone TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE user_cohorts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'custom',
            entity_type TEXT NOT NULL DEFAULT 'vehicle',
            cohort_mode TEXT NOT NULL DEFAULT 'upload',
            is_default INTEGER NOT NULL DEFAULT 0,
            record_count INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE user_cohort_records (
            cohort_id TEXT NOT NULL,
            record_key TEXT NOT NULL,
            owner_id TEXT NOT NULL DEFAULT '',
            customer_name TEXT NOT NULL DEFAULT '',
            vin TEXT NOT NULL DEFAULT '',
            plate TEXT NOT NULL DEFAULT '',
            series_name TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            delivery_date TEXT NOT NULL DEFAULT '',
            store_code TEXT NOT NULL DEFAULT '',
            store_name TEXT NOT NULL DEFAULT '',
            region TEXT NOT NULL DEFAULT '',
            store_type TEXT NOT NULL DEFAULT '',
            store_func TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (cohort_id, record_key)
        );
        """
    )
    gconn.executemany(
        "INSERT INTO canonical_stores VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "TST0001", "样例甲城服务中心", "华南区",
                "甲城云驰汽车销售服务有限公司", "OLDTST01", "甲城旧中心",
                "直营店", "交付+服务", "active",
                "广东省", "甲城市", "甲区", "甲城大道88号", "tst0001@store.invalid",
                "2024-06-15", "张督导", json.dumps([{"name": "陈经理"}], ensure_ascii=False),
                1, "王技师", "华南技术大区", "粤桂片区", "测试备注", "", "",
            ),
            (
                "TST0002", "样例乙城服务中心", "华北区",
                "乙城云驰汽车销售服务有限公司", "", "",
                "代理店", "服务中心", "active",
                "北京市", "乙城市", "乙区", "乙城大道66号", "tst0002@store.invalid",
                "2024-08-01", "李督导", json.dumps([{"name": "周经理"}], ensure_ascii=False),
                1, "刘技师", "华北技术大区", "京津冀片区", "", "", "",
            ),
        ],
    )
    gconn.execute("INSERT INTO store_mappings VALUES ('甲城老别名店', 'RAWOLD01', 'TST0001', 'mapped')")
    gconn.execute("INSERT INTO group_attributions VALUES ('wr_room_1', 'TST0001')")
    gconn.executemany(
        "INSERT INTO segments VALUES (?,?,?,?,?,?)",
        [
            ("all-active", "全部在网门店", "system", 1, 0, "2026-01-02 08:00:00"),
            ("direct-stores", "直营店", "store_type", 1, 10, "2026-01-02 08:00:00"),
            ("agency-stores", "代理店", "store_type", 1, 20, "2026-01-02 08:00:00"),
            ("region-huannan", "华南区", "region", 1, 30, "2026-01-02 08:00:00"),
            ("func-delivery-service", "交付+服务", "store_func", 1, 40, "2026-01-02 08:00:00"),
        ],
    )
    gconn.executemany(
        "INSERT INTO segment_stores VALUES (?,?)",
        [
            ("all-active", "TST0001"),
            ("all-active", "TST0002"),
            ("direct-stores", "TST0001"),
            ("agency-stores", "TST0002"),
            ("region-huannan", "TST0001"),
            ("func-delivery-service", "TST0001"),
        ],
    )
    gconn.execute(
        "INSERT INTO owner_profiles VALUES ('CUST001', '张三', '张*', '00000000001', '000****0001', 'personal', '个人', 'S级', 'TST0001', '样例甲城服务中心', '华南区', 1, '2025-12-01', '2026-01-02 08:00:00')"
    )
    gconn.execute(
        "INSERT INTO vehicle_attribution VALUES (?, '粤A00001', '云驰', 'YC-7', 'YC-7', 'YC-7 MAX', '已交付', 'S级', '2025-12-01', 'TST0001', 'TST0001', '样例甲城服务中心', 'CUST001', '张三', '张*', '00000000001', 'CUST001', '张三', '张*', '00000000001')",
        (VIN_A,),
    )
    # 故意不把 base-store-directory 写入 user_cohorts，并写入一条过期影子 direct-stores，验证动态合成优先且防影子遮蔽
    gconn.executemany(
        "INSERT INTO user_cohorts VALUES (?,?,?,?,?,?,?,?)",
        [
            ("base-person-owners", "车主档案", "builtin", "person", "base", 0, 1, "2026-01-02 08:00:00"),
            ("default-delivery", "已交付车辆明细（默认）", "builtin", "vehicle", "builtin", 1, 1, "2026-01-02 08:00:00"),
            ("direct-stores", "旧影子直营店", "custom", "store", "manual", 0, 0, "2026-01-01 00:00:00"),
            ("custom-key-stores", "重点关注门店", "custom", "store", "manual", 0, 1, "2026-01-02 08:00:00"),
        ],
    )
    gconn.executemany(
        "INSERT INTO user_cohort_records VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            ("base-person-owners", "CUST001", "CUST001", "张三", VIN_A, "粤A00001", "YC-7", "YC-7 MAX", "2025-12-01", "TST0001", "样例甲城服务中心", "华南区", "", ""),
            ("default-delivery", VIN_A, "CUST001", "张三", VIN_A, "粤A00001", "YC-7", "YC-7 MAX", "2025-12-01", "TST0001", "样例甲城服务中心", "华南区", "", ""),
            ("custom-key-stores", "TST0002", "", "", "", "", "", "", "", "TST0002", "样例乙城服务中心", "华北区", "代理店", "服务中心"),
        ],
    )
    gconn.commit()
    gconn.close()

    return SimpleNamespace(
        root=root,
        reportdb_path=reportdb_path,
        groups_db_path=groups_db_path,
        nss_dir=nss_dir,
        vip_dir=vip_dir,
        reports_dir=reports_dir,
        audit_log=tmp_path / "audit.jsonl",
    )


def make_settings(data: SimpleNamespace, tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "resource_url": RESOURCE_URL,
        "issuer": ISSUER,
        "jwks_url": "http://127.0.0.1:8000/.well-known/jwks",
        "org": "lanxin",
        "role_prefix": "lanxin-",
        "allowed_hosts": ["127.0.0.1:*", "localhost:*", "testserver", "mcp.example.invalid"],
        "revoke_file": "",
        "role_overrides_file": "",
        "auth_lib_path": "",
        "reportdb_path": str(data.reportdb_path),
        "stores_db_path": "",
        "groups_db_path": str(data.groups_db_path),
        "nss_data_dir": str(data.nss_dir),
        "vip_data_dir": str(data.vip_dir),
        "audit_log": str(data.audit_log),
        "jwks_ttl": 3600.0,
        "scopes": list(DEFAULT_SCOPES),
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def settings(sample_data, tmp_path) -> Settings:
    return make_settings(sample_data, tmp_path)


@pytest.fixture
def verifier(settings, jwks) -> CasdoorTokenVerifier:
    return CasdoorTokenVerifier(settings, fetcher=lambda url: jwks)


def make_access_token(settings: Settings, claims: dict[str, Any], *, token: str = "synthetic-access-token") -> AccessToken:
    return AccessToken(
        token=token,
        client_id=str(claims.get("azp") or ""),
        scopes=["mcp:read"],
        resource=settings.resource_url,
        subject=str(claims.get("sub") or claims.get("name") or ""),
        claims={
            "name": claims.get("name") or "",
            "displayName": claims.get("displayName") or claims.get("name") or "",
            "email": claims.get("email") or "",
            "owner": claims.get("owner") or "",
            "roles": claims.get("roles") or [],
            "iat": claims.get("iat"),
            "jti": claims.get("jti"),
        },
    )


@contextmanager
def set_access_token(token: AccessToken | None):
    if token is None:
        yield
        return
    auth_var = auth_context_var.set(AuthenticatedUser(token))
    try:
        yield
    finally:
        auth_context_var.reset(auth_var)


def result_payload(result) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    if isinstance(structured, str):
        return json.loads(structured)
    content = getattr(result, "content", None) or []
    if content:
        return json.loads(content[0].text)
    raise AssertionError("empty tool result")
