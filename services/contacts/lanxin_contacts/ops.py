"""核心业务操作（纯函数 + SQLite 事务，供 Web / CLI / 测试共同调用）。

约束：
- 手机号全程完整存储、展示与导出，不做脱敏。
- 华中1区/华中2区等别名统一合并为「华中区」。
- 退网门店默认标记 status='retired' 保留历史与审计，不再出现在默认在网目录中。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import defaultdict
from typing import Any

from . import config, db, feishu, geo

_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
    "华中", "华中区",
})

_SHORT_REGION_MAP = {
    "华北": "华北区",
    "华东": "华东区",
    "华南": "华南区",
    "华中": "华中区",
    "西南": "西南区",
    "西北": "西北区",
}

_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,31}$")

STORE_EXT_FIELDS: tuple[str, ...] = (
    "full_name",
    "legacy_code",
    "legacy_name",
    "store_type",
    "store_func",
    "address",
    "email",
    "joined_at",
    "tech_support",
    "tech_director",
    "tech_region",
)


class ValidationError(ValueError):
    """用户输入校验失败。"""


class NotFoundError(LookupError):
    """目标门店不存在。"""


class ConflictError(ValueError):
    """资源状态或唯一性冲突。"""


def clean_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value)
    text = re.sub(r"[\r\n\t]+", " ", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def normalize_code(value: Any) -> str:
    return re.sub(r"\s+", "", clean_text(value)).upper()


def normalize_region(value: Any) -> str:
    raw = re.sub(r"\s+", "", clean_text(value))
    if not raw:
        return ""
    if raw in _HUAZHONG_ALIASES:
        return "华中区"
    return _SHORT_REGION_MAP.get(raw, raw)


def normalize_phone(value: Any, *, strict: bool = False, label: str = "手机号") -> str:
    raw = clean_text(value)
    if not raw:
        return ""
    if raw.endswith(".0") and raw[:-2].isdigit():
        raw = raw[:-2]
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if strict and not _PHONE_RE.match(digits):
        raise ValidationError(f"{label}格式不正确（需 11 位大陆手机号）：{raw}")
    return digits


def _existing_phone_open_ids(conn: sqlite3.Connection) -> dict[str, str]:
    """从库中已有联系人与督导主表构建 phone -> open_id 映射，避免重复调飞书。"""
    rows = conn.execute(
        "SELECT phone, open_id FROM store_contacts "
        "WHERE phone != '' AND open_id != '' ORDER BY id DESC"
    ).fetchall()
    mapping: dict[str, str] = {}
    for row in rows:
        p = str(row["phone"])
        if p not in mapping:
            mapping[p] = str(row["open_id"])
    sup_rows = conn.execute(
        "SELECT phone, open_id FROM supervisors "
        "WHERE phone != '' AND open_id != '' ORDER BY id DESC"
    ).fetchall()
    for row in sup_rows:
        p = str(row["phone"])
        if p not in mapping:
            mapping[p] = str(row["open_id"])
    return mapping


def _prepare_contacts(
    conn: sqlite3.Connection,
    supervisor: dict[str, Any] | None,
    service_managers: list[dict[str, Any]] | None,
    *,
    strict_phone: bool = True,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
    existing_store_contacts: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[dict[str, str]], list[str]]:
    """规范化督导与 1..4 售后负责人，并按手机号复用或解析飞书 open_id。

    返回 (supervisor_dict, managers_list, warnings)。
    """
    warnings: list[str] = []
    known_oids = _existing_phone_open_ids(conn)
    if existing_store_contacts:
        known_oids.update(existing_store_contacts)

    sup_in = supervisor or {}
    sup_name = clean_text(sup_in.get("name"))
    sup_phone = normalize_phone(sup_in.get("phone"), strict=strict_phone, label="督导手机号")
    sup_oid = clean_text(sup_in.get("open_id"))
    if sup_phone and not sup_oid:
        sup_oid = known_oids.get(sup_phone, "")

    sup = {"name": sup_name, "phone": sup_phone, "open_id": sup_oid}

    mgrs: list[dict[str, str]] = []
    seen_keys: dict[str, dict[str, str]] = {}
    for idx, item in enumerate(service_managers or [], start=1):
        if idx > 4:
            break
        if not isinstance(item, dict):
            continue
        m_name = clean_text(item.get("name"))
        m_phone = normalize_phone(
            item.get("phone"),
            strict=strict_phone,
            label=f"售后业务负责人 {idx} 手机号",
        )
        m_oid = clean_text(item.get("open_id"))
        if not m_name and not m_phone and not m_oid:
            continue
        if m_phone and not m_oid:
            m_oid = known_oids.get(m_phone, "")
        dedupe = m_phone or m_oid or m_name
        if dedupe in seen_keys:
            kept = seen_keys[dedupe]
            kept["name"] = kept["name"] or m_name
            kept["phone"] = kept["phone"] or m_phone
            kept["open_id"] = kept["open_id"] or m_oid
            continue
        person = {"name": m_name, "phone": m_phone, "open_id": m_oid}
        seen_keys[dedupe] = person
        mgrs.append(person)

    # 汇总缺失 open_id 的手机号，调用飞书批量解析
    to_resolve: list[str] = []
    if sup["phone"] and not sup["open_id"]:
        to_resolve.append(sup["phone"])
    for m in mgrs:
        if m["phone"] and not m["open_id"]:
            to_resolve.append(m["phone"])

    if to_resolve and resolve_feishu:
        fn = resolver or (feishu.resolve_phones_batch if feishu.feishu_enabled() else None)
        if fn is not None:
            try:
                resolved = fn(to_resolve) or {}
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"飞书账号解析失败（已保存手机号，稍后可重试）：{exc}")
                resolved = {}
            if sup["phone"] and not sup["open_id"] and resolved.get(sup["phone"]):
                sup["open_id"] = resolved[sup["phone"]]
            for m in mgrs:
                if m["phone"] and not m["open_id"] and resolved.get(m["phone"]):
                    m["open_id"] = resolved[m["phone"]]

    return sup, mgrs, warnings


def _serialize_store(store_row: sqlite3.Row, contact_rows: list[sqlite3.Row]) -> dict[str, Any]:
    sup = {"name": "", "phone": "", "open_id": "", "open_id_resolved_at": ""}
    managers: list[dict[str, Any]] = []
    for c in sorted(contact_rows, key=lambda r: (r["role"], r["slot"])):
        entry = {
            "name": str(c["name"] or ""),
            "phone": str(c["phone"] or ""),
            "open_id": str(c["open_id"] or ""),
            "open_id_resolved_at": str(c["open_id_resolved_at"] or ""),
        }
        if c["role"] == "supervisor":
            sup = entry
        elif c["role"] == "service_manager":
            managers.append({"slot": int(c["slot"]), **entry})
    primary_mgr = (
        {
            "name": managers[0]["name"],
            "phone": managers[0]["phone"],
            "open_id": managers[0]["open_id"],
        }
        if managers
        else {"name": "", "phone": "", "open_id": ""}
    )
    row_keys = set(store_row.keys())

    def _sget(col: str) -> str:
        return str(store_row[col] or "") if col in row_keys else ""

    return {
        "code": str(store_row["code"]),
        "name": str(store_row["name"]),
        "full_name": _sget("full_name"),
        "legacy_code": _sget("legacy_code"),
        "legacy_name": _sget("legacy_name"),
        "store_type": _sget("store_type"),
        "store_func": _sget("store_func"),
        "region": str(store_row["region"]),
        "province": str(store_row["province"] or ""),
        "city": str(store_row["city"] or ""),
        "district": str(store_row["district"] or ""),
        "address": _sget("address"),
        "email": _sget("email"),
        "joined_at": _sget("joined_at"),
        "tech_support": _sget("tech_support"),
        "tech_director": _sget("tech_director"),
        "tech_region": _sget("tech_region"),
        "status": str(store_row["status"]),
        "retired_at": str(store_row["retired_at"] or ""),
        "retired_reason": str(store_row["retired_reason"] or ""),
        "retired_by": str(store_row["retired_by"] or ""),
        "note": str(store_row["note"] or ""),
        "seq": int(store_row["seq"]),
        "created_at": str(store_row["created_at"] or ""),
        "updated_at": str(store_row["updated_at"] or ""),
        "created_by": str(store_row["created_by"] or ""),
        "updated_by": str(store_row["updated_by"] or ""),
        "supervisor": {
            "name": sup["name"],
            "phone": sup["phone"],
            "open_id": sup["open_id"],
        },
        "service_manager": primary_mgr,
        "service_managers": [
            {
                "slot": m["slot"],
                "name": m["name"],
                "phone": m["phone"],
                "open_id": m["open_id"],
            }
            for m in managers
        ],
    }


def _contacts_by_store(conn: sqlite3.Connection, codes: list[str] | None = None) -> dict[str, list[sqlite3.Row]]:
    if codes is not None:
        if not codes:
            return {}
        placeholders = ",".join("?" * len(codes))
        rows = conn.execute(
            f"SELECT * FROM store_contacts WHERE store_code IN ({placeholders}) ORDER BY role, slot",
            tuple(codes),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM store_contacts ORDER BY store_code, role, slot").fetchall()
    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[str(row["store_code"])].append(row)
    return grouped


def get_store(conn: sqlite3.Connection, code: str) -> dict[str, Any] | None:
    norm = normalize_code(code)
    if not norm:
        return None
    row = conn.execute("SELECT * FROM stores WHERE code = ?", (norm,)).fetchone()
    if row is None:
        return None
    contacts = conn.execute(
        "SELECT * FROM store_contacts WHERE store_code = ? ORDER BY role, slot",
        (norm,),
    ).fetchall()
    return _serialize_store(row, contacts)


def list_stores(
    conn: sqlite3.Connection,
    *,
    status: str = "active",
    region: str = "",
    supervisor: str = "",
    q: str = "",
    missing_manager: bool = False,
    missing_open_id: bool = False,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM stores"
    params: list[Any] = []
    clauses: list[str] = []
    st = (status or "active").strip().lower()
    if st in ("active", "retired"):
        clauses.append("status = ?")
        params.append(st)
    reg = normalize_region(region)
    if reg:
        clauses.append("region = ?")
        params.append(reg)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, seq ASC, code ASC"
    store_rows = conn.execute(sql, tuple(params)).fetchall()
    grouped = _contacts_by_store(conn, [str(r["code"]) for r in store_rows])
    items = [_serialize_store(r, grouped.get(str(r["code"]), [])) for r in store_rows]

    sup_q = clean_text(supervisor).casefold()
    kw = clean_text(q).casefold()
    out: list[dict[str, Any]] = []
    for item in items:
        if sup_q and item["supervisor"]["name"].casefold() != sup_q:
            continue
        if missing_manager and item["service_managers"]:
            continue
        if missing_open_id:
            people = [item["supervisor"], *item["service_managers"]]
            has_unresolved = any(p.get("phone") and not p.get("open_id") for p in people)
            if not has_unresolved:
                continue
        if kw:
            haystack_parts = [
                item["code"],
                item["name"],
                item.get("full_name", ""),
                item.get("legacy_code", ""),
                item.get("legacy_name", ""),
                item.get("store_type", ""),
                item.get("store_func", ""),
                item["region"],
                item["province"],
                item["city"],
                item["district"],
                item.get("address", ""),
                item.get("email", ""),
                item.get("tech_support", ""),
                item.get("tech_director", ""),
                item.get("tech_region", ""),
                item["note"],
                item["retired_reason"],
                item["supervisor"]["name"],
                item["supervisor"]["phone"],
            ]
            for m in item["service_managers"]:
                haystack_parts.extend([m["name"], m["phone"]])
            if kw not in " ".join(haystack_parts).casefold():
                continue
        out.append(item)
    return out


def list_regions(conn: sqlite3.Connection, *, include_standard: bool = True) -> list[str]:
    rows = conn.execute("SELECT DISTINCT region FROM stores WHERE region != '' ORDER BY region").fetchall()
    sup_rows = conn.execute(
        "SELECT DISTINCT region FROM supervisor_regions WHERE region != '' ORDER BY region"
    ).fetchall()
    seen: list[str] = []
    if include_standard:
        seen.extend(config.STANDARD_REGIONS)
    extras = sorted(
        {
            *[str(r["region"]) for r in rows if str(r["region"])],
            *[str(r["region"]) for r in sup_rows if str(r["region"])],
        }
    )
    for reg in extras:
        if reg not in seen:
            seen.append(reg)
    return seen


def _normalize_regions_list(regions: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in regions or []:
        reg = normalize_region(raw)
        if reg and reg not in seen:
            seen.add(reg)
            out.append(reg)
    return out


def _store_matches_supervisor(
    store_sup: dict[str, Any],
    *,
    sup_name: str,
    sup_phone: str,
) -> bool:
    c_name = clean_text(store_sup.get("name"))
    c_phone = normalize_phone(store_sup.get("phone"), strict=False)
    if sup_name and c_name and c_name.casefold() == sup_name.casefold():
        return True
    if not c_name and sup_phone and c_phone and c_phone == sup_phone:
        return True
    return False


def _resolve_supervisor_open_id(
    conn: sqlite3.Connection,
    phone: str,
    *,
    existing_open_id: str = "",
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[str, list[str]]:
    if not phone:
        return "", []
    if existing_open_id:
        return existing_open_id, []
    known = _existing_phone_open_ids(conn)
    if known.get(phone):
        return known[phone], []
    if not resolve_feishu:
        return "", []
    fn = resolver or (feishu.resolve_phones_batch if feishu.feishu_enabled() else None)
    if fn is None:
        return "", []
    try:
        resolved = fn([phone]) or {}
    except Exception as exc:  # noqa: BLE001
        return "", [f"飞书账号解析失败（已保存手机号，稍后可重试）：{exc}"]
    return clean_text(resolved.get(phone)), []


def _upsert_store_supervisor_contact(
    conn: sqlite3.Connection,
    store_code: str,
    *,
    name: str,
    phone: str,
    open_id: str,
    now: str,
    actor: str,
) -> bool:
    """更新单家门店的督导联系人，仅在值发生变化或原无督导记录时写库并返回 True。"""
    cur = conn.execute(
        "SELECT name, phone, open_id FROM store_contacts "
        "WHERE store_code = ? AND role = 'supervisor' AND slot = 1",
        (store_code,),
    ).fetchone()
    if cur is not None and (
        str(cur["name"] or "") == name
        and str(cur["phone"] or "") == phone
        and str(cur["open_id"] or "") == open_id
    ):
        return False
    conn.execute(
        "INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at) "
        "VALUES (?, 'supervisor', 1, ?, ?, ?, ?) "
        "ON CONFLICT(store_code, role, slot) DO UPDATE SET "
        "  name = excluded.name, "
        "  phone = excluded.phone, "
        "  open_id = excluded.open_id, "
        "  open_id_resolved_at = excluded.open_id_resolved_at",
        (store_code, name, phone, open_id, now if open_id else ""),
    )
    conn.execute(
        "UPDATE stores SET updated_at = ?, updated_by = ? WHERE code = ?",
        (now, actor, store_code),
    )
    return True


def _clear_store_supervisor_contact(
    conn: sqlite3.Connection,
    store_code: str,
    *,
    now: str,
    actor: str,
) -> bool:
    cur = conn.execute(
        "DELETE FROM store_contacts WHERE store_code = ? AND role = 'supervisor'",
        (store_code,),
    )
    if cur.rowcount > 0:
        conn.execute(
            "UPDATE stores SET updated_at = ?, updated_by = ? WHERE code = ?",
            (now, actor, store_code),
        )
        return True
    return False


def ensure_supervisors_synced_from_stores(conn: sqlite3.Connection) -> bool:
    """幂等初始化督导主表：仅在尚未初始化、主表为空且在网门店存在督导联系人时回填一次。"""
    if db.get_meta(conn, "supervisors_initialized", "") == "1":
        return False
    existing_cnt = int(conn.execute("SELECT COUNT(*) FROM supervisors").fetchone()[0])
    if existing_cnt > 0:
        with conn:
            db.set_meta(conn, "supervisors_initialized", "1")
        return False

    active_stores = list_stores(conn, status="active")
    sup_meta: dict[str, dict[str, Any]] = {}
    region_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for s in active_stores:
        sup = s["supervisor"]
        s_name = clean_text(sup.get("name"))
        if not s_name:
            continue
        s_phone = normalize_phone(sup.get("phone"), strict=False)
        s_oid = clean_text(sup.get("open_id"))
        info = sup_meta.get(s_name)
        if info is None:
            info = {"name": s_name, "phone": s_phone, "open_id": s_oid}
            sup_meta[s_name] = info
        else:
            if not info["phone"] and s_phone:
                info["phone"] = s_phone
            if not info["open_id"] and s_oid and (not info["phone"] or info["phone"] == s_phone):
                info["open_id"] = s_oid
        reg = normalize_region(s.get("region"))
        if reg:
            region_counts[reg][s_name] += 1

    if not sup_meta:
        return False

    now = config.now_beijing()
    with conn:
        name_to_id: dict[str, int] = {}
        for s_name in sorted(sup_meta.keys()):
            info = sup_meta[s_name]
            cur = conn.execute(
                "INSERT INTO supervisors("
                "  name, phone, open_id, open_id_resolved_at, note, "
                "  created_at, updated_at, created_by, updated_by"
                ") VALUES (?, ?, ?, ?, '', ?, ?, 'auto-sync', 'auto-sync')",
                (
                    info["name"],
                    info["phone"],
                    info["open_id"],
                    now if info["open_id"] else "",
                    now,
                    now,
                ),
            )
            assert cur.lastrowid is not None
            name_to_id[s_name] = int(cur.lastrowid)

        for reg, counts in sorted(region_counts.items()):
            # 同区域存在多位督导时，按该区域在网门店数最多优先（同数按姓名字典序确定性决胜）
            winner_name = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            conn.execute(
                "INSERT INTO supervisor_regions(region, supervisor_id) VALUES (?, ?) "
                "ON CONFLICT(region) DO UPDATE SET supervisor_id = excluded.supervisor_id",
                (reg, name_to_id[winner_name]),
            )

        db.set_meta(conn, "supervisors_initialized", "1")
    return True


def _load_supervisor_region_map(conn: sqlite3.Connection) -> dict[int, list[str]]:
    rows = conn.execute(
        "SELECT region, supervisor_id FROM supervisor_regions ORDER BY region ASC"
    ).fetchall()
    out: dict[int, list[str]] = defaultdict(list)
    for r in rows:
        out[int(r["supervisor_id"])].append(str(r["region"]))
    return out


def list_supervisors(conn: sqlite3.Connection, *, status: str = "active") -> list[dict[str, Any]]:
    ensure_supervisors_synced_from_stores(conn)
    sup_rows = conn.execute("SELECT * FROM supervisors ORDER BY id ASC").fetchall()
    reg_map = _load_supervisor_region_map(conn)

    managed_entries: dict[int, dict[str, Any]] = {}
    managed_by_name: dict[str, int] = {}
    managed_by_phone: dict[str, int] = {}
    for r in sup_rows:
        sid = int(r["id"])
        m_regs = sorted(reg_map.get(sid, []))
        entry: dict[str, Any] = {
            "id": sid,
            "managed": True,
            "name": str(r["name"]),
            "phone": str(r["phone"] or ""),
            "open_id": str(r["open_id"] or ""),
            "note": str(r["note"] or ""),
            "managed_regions": m_regs,
            "regions": list(m_regs),
            "stores": [],
            "store_count": 0,
        }
        managed_entries[sid] = entry
        managed_by_name[entry["name"].casefold()] = sid
        if entry["phone"] and entry["phone"] not in managed_by_phone:
            managed_by_phone[entry["phone"]] = sid

    stores = list_stores(conn, status=status)
    unmanaged: dict[str, dict[str, Any]] = {}
    for s in stores:
        sup = s["supervisor"]
        s_name = clean_text(sup.get("name"))
        s_phone = normalize_phone(sup.get("phone"), strict=False)
        s_oid = clean_text(sup.get("open_id"))
        if not s_name and not s_phone:
            continue

        matched_sid: int | None = None
        if s_name and s_name.casefold() in managed_by_name:
            matched_sid = managed_by_name[s_name.casefold()]
        elif not s_name and s_phone and s_phone in managed_by_phone:
            matched_sid = managed_by_phone[s_phone]

        if matched_sid is not None:
            entry = managed_entries[matched_sid]
        else:
            key = s_name or s_phone
            entry = unmanaged.get(key)
            if entry is None:
                entry = {
                    "id": None,
                    "managed": False,
                    "name": s_name,
                    "phone": s_phone,
                    "open_id": s_oid,
                    "note": "",
                    "managed_regions": [],
                    "regions": [],
                    "stores": [],
                    "store_count": 0,
                }
                unmanaged[key] = entry
            if not entry["phone"] and s_phone:
                entry["phone"] = s_phone
            if not entry["open_id"] and s_oid:
                entry["open_id"] = s_oid

        if s["region"] and s["region"] not in entry["regions"]:
            entry["regions"].append(s["region"])
        entry["stores"].append(s)
        entry["store_count"] += 1

    result = [*managed_entries.values(), *unmanaged.values()]
    for entry in result:
        entry["managed_regions"].sort()
        entry["regions"].sort()
    result.sort(key=lambda x: (-x["store_count"], x["name"]))
    return result


def get_supervisor(conn: sqlite3.Connection, supervisor_id: int) -> dict[str, Any] | None:
    ensure_supervisors_synced_from_stores(conn)
    row = conn.execute("SELECT * FROM supervisors WHERE id = ?", (int(supervisor_id),)).fetchone()
    if row is None:
        return None
    sid = int(row["id"])
    managed_regs = [
        str(r["region"])
        for r in conn.execute(
            "SELECT region FROM supervisor_regions WHERE supervisor_id = ? ORDER BY region ASC",
            (sid,),
        ).fetchall()
    ]
    sup_name = str(row["name"])
    sup_phone = str(row["phone"] or "")
    regions = list(managed_regs)
    matched_stores: list[dict[str, Any]] = []
    for s in list_stores(conn, status="active"):
        if _store_matches_supervisor(s["supervisor"], sup_name=sup_name, sup_phone=sup_phone):
            matched_stores.append(s)
            if s["region"] and s["region"] not in regions:
                regions.append(s["region"])
    managed_regs.sort()
    regions.sort()
    return {
        "id": sid,
        "managed": True,
        "name": sup_name,
        "phone": sup_phone,
        "open_id": str(row["open_id"] or ""),
        "note": str(row["note"] or ""),
        "managed_regions": managed_regs,
        "regions": regions,
        "stores": matched_stores,
        "store_count": len(matched_stores),
    }


def create_supervisor(
    conn: sqlite3.Connection,
    *,
    name: str,
    phone: str = "",
    regions: list[str] | None = None,
    note: str = "",
    sync_stores: bool = True,
    actor: str = "system",
    actor_role: str = "",
    strict_phone: bool = True,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    ensure_supervisors_synced_from_stores(conn)
    norm_name = clean_text(name)
    if not norm_name:
        raise ValidationError("督导姓名不能为空")
    if conn.execute("SELECT 1 FROM supervisors WHERE name = ?", (norm_name,)).fetchone():
        raise ConflictError(f"督导「{norm_name}」已存在")

    norm_phone = normalize_phone(phone, strict=strict_phone, label="督导手机号")
    norm_regions = _normalize_regions_list(regions)
    norm_note = clean_text(note)

    sup_oid, warnings = _resolve_supervisor_open_id(
        conn,
        norm_phone,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
    )
    now = config.now_beijing()
    reassigned_regions: dict[str, str] = {}
    updated_stores = 0

    with conn:
        cur = conn.execute(
            "INSERT INTO supervisors("
            "  name, phone, open_id, open_id_resolved_at, note, "
            "  created_at, updated_at, created_by, updated_by"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                norm_name,
                norm_phone,
                sup_oid,
                now if sup_oid else "",
                norm_note,
                now,
                now,
                actor,
                actor,
            ),
        )
        assert cur.lastrowid is not None
        sup_id = int(cur.lastrowid)
        db.set_meta(conn, "supervisors_initialized", "1")

        for reg in norm_regions:
            prev = conn.execute(
                "SELECT s.id, s.name FROM supervisor_regions sr "
                "JOIN supervisors s ON s.id = sr.supervisor_id WHERE sr.region = ?",
                (reg,),
            ).fetchone()
            if prev is not None and int(prev["id"]) != sup_id:
                reassigned_regions[reg] = str(prev["name"])
            conn.execute(
                "INSERT INTO supervisor_regions(region, supervisor_id) VALUES (?, ?) "
                "ON CONFLICT(region) DO UPDATE SET supervisor_id = excluded.supervisor_id",
                (reg, sup_id),
            )

        if sync_stores and norm_regions:
            reg_set = set(norm_regions)
            for s in list_stores(conn, status="active"):
                if s["region"] in reg_set:
                    if _upsert_store_supervisor_contact(
                        conn,
                        s["code"],
                        name=norm_name,
                        phone=norm_phone,
                        open_id=sup_oid,
                        now=now,
                        actor=actor,
                    ):
                        updated_stores += 1

        created = get_supervisor(conn, sup_id)
        assert created is not None
        reg_str = "、".join(norm_regions) if norm_regions else "未分配区域"
        summary = f"新增督导 {norm_name}（区域：{reg_str}，同步在网门店 {updated_stores} 家）"
        if reassigned_regions:
            re_str = "、".join(f"{r}（原：{old}）" for r, old in reassigned_regions.items())
            summary += f"，接管区域：{re_str}"
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="create_supervisor",
            store_code="",
            store_name=norm_name,
            summary=summary,
            diff={
                "after": {
                    "id": sup_id,
                    "name": norm_name,
                    "phone": norm_phone,
                    "managed_regions": sorted(norm_regions),
                    "note": norm_note,
                },
                "updated_stores": updated_stores,
                "reassigned_regions": reassigned_regions,
            },
            ts=now,
        )

    return created, warnings, {
        "updated_stores": updated_stores,
        "reassigned_regions": reassigned_regions,
    }


def update_supervisor(
    conn: sqlite3.Connection,
    supervisor_id: int,
    *,
    name: str,
    phone: str = "",
    regions: list[str] | None = None,
    note: str = "",
    sync_stores: bool = True,
    actor: str = "system",
    actor_role: str = "",
    strict_phone: bool = True,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    ensure_supervisors_synced_from_stores(conn)
    before = get_supervisor(conn, supervisor_id)
    if before is None:
        raise NotFoundError(f"未找到督导：{supervisor_id}")

    norm_name = clean_text(name)
    if not norm_name:
        raise ValidationError("督导姓名不能为空")
    dup = conn.execute(
        "SELECT id FROM supervisors WHERE name = ? AND id != ?",
        (norm_name, int(supervisor_id)),
    ).fetchone()
    if dup is not None:
        raise ConflictError(f"督导「{norm_name}」已存在")

    norm_phone = normalize_phone(phone, strict=strict_phone, label="督导手机号")
    norm_regions = _normalize_regions_list(regions)
    norm_note = clean_text(note)

    same_phone_oid = before["open_id"] if (norm_phone and norm_phone == before["phone"]) else ""
    sup_oid, warnings = _resolve_supervisor_open_id(
        conn,
        norm_phone,
        existing_open_id=same_phone_oid,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
    )
    now = config.now_beijing()
    old_regions_set = set(before["managed_regions"])
    new_regions_set = set(norm_regions)
    removed_regions = old_regions_set - new_regions_set
    reassigned_regions: dict[str, str] = {}
    updated_stores = 0
    cleared_stores = 0

    with conn:
        conn.execute(
            "UPDATE supervisors SET name=?, phone=?, open_id=?, open_id_resolved_at=?, "
            "note=?, updated_at=?, updated_by=? WHERE id=?",
            (
                norm_name,
                norm_phone,
                sup_oid,
                now if sup_oid else "",
                norm_note,
                now,
                actor,
                int(supervisor_id),
            ),
        )
        conn.execute("DELETE FROM supervisor_regions WHERE supervisor_id = ?", (int(supervisor_id),))
        for reg in norm_regions:
            prev = conn.execute(
                "SELECT s.id, s.name FROM supervisor_regions sr "
                "JOIN supervisors s ON s.id = sr.supervisor_id WHERE sr.region = ?",
                (reg,),
            ).fetchone()
            if prev is not None and int(prev["id"]) != int(supervisor_id):
                reassigned_regions[reg] = str(prev["name"])
            conn.execute(
                "INSERT INTO supervisor_regions(region, supervisor_id) VALUES (?, ?) "
                "ON CONFLICT(region) DO UPDATE SET supervisor_id = excluded.supervisor_id",
                (reg, int(supervisor_id)),
            )

        if sync_stores:
            old_name = before["name"]
            old_phone = before["phone"]
            for s in list_stores(conn, status="active"):
                reg = s["region"]
                if reg in new_regions_set:
                    if _upsert_store_supervisor_contact(
                        conn,
                        s["code"],
                        name=norm_name,
                        phone=norm_phone,
                        open_id=sup_oid,
                        now=now,
                        actor=actor,
                    ):
                        updated_stores += 1
                elif reg in removed_regions:
                    if _store_matches_supervisor(s["supervisor"], sup_name=old_name, sup_phone=old_phone):
                        if _clear_store_supervisor_contact(conn, s["code"], now=now, actor=actor):
                            cleared_stores += 1
                else:
                    if _store_matches_supervisor(s["supervisor"], sup_name=old_name, sup_phone=old_phone):
                        if _upsert_store_supervisor_contact(
                            conn,
                            s["code"],
                            name=norm_name,
                            phone=norm_phone,
                            open_id=sup_oid,
                            now=now,
                            actor=actor,
                        ):
                            updated_stores += 1

        after = get_supervisor(conn, int(supervisor_id))
        assert after is not None
        reg_str = "、".join(after["managed_regions"]) if after["managed_regions"] else "未分配区域"
        summary = (
            f"编辑督导 {norm_name}（区域：{reg_str}，更新在网门店 {updated_stores} 家"
            + (f"，移除旧区域门店督导 {cleared_stores} 家" if cleared_stores else "")
            + "）"
        )
        if reassigned_regions:
            re_str = "、".join(f"{r}（原：{old}）" for r, old in reassigned_regions.items())
            summary += f"，接管区域：{re_str}"
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_supervisor",
            store_code="",
            store_name=norm_name,
            summary=summary,
            diff={
                "before": {
                    "name": before["name"],
                    "phone": before["phone"],
                    "managed_regions": before["managed_regions"],
                    "note": before["note"],
                },
                "after": {
                    "name": after["name"],
                    "phone": after["phone"],
                    "managed_regions": after["managed_regions"],
                    "note": after["note"],
                },
                "updated_stores": updated_stores,
                "cleared_stores": cleared_stores,
                "reassigned_regions": reassigned_regions,
            },
            ts=now,
        )

    return after, warnings, {
        "updated_stores": updated_stores,
        "cleared_stores": cleared_stores,
        "reassigned_regions": reassigned_regions,
    }


def delete_supervisor(
    conn: sqlite3.Connection,
    supervisor_id: int,
    *,
    transfer_to_id: int | None = None,
    actor: str = "system",
    actor_role: str = "",
) -> dict[str, Any]:
    ensure_supervisors_synced_from_stores(conn)
    before = get_supervisor(conn, int(supervisor_id))
    if before is None:
        raise NotFoundError(f"未找到督导：{supervisor_id}")

    target: dict[str, Any] | None = None
    if transfer_to_id is not None:
        if int(transfer_to_id) == int(supervisor_id):
            raise ValidationError("移交目标督导不能是本人")
        target = get_supervisor(conn, int(transfer_to_id))
        if target is None:
            raise NotFoundError(f"未找到移交目标督导：{transfer_to_id}")

    now = config.now_beijing()
    old_regions = list(before["managed_regions"])
    old_regions_set = set(old_regions)
    affected_stores = 0
    transferred_regions: list[str] = []

    with conn:
        active_stores = list_stores(conn, status="active")
        if target is not None:
            conn.execute(
                "UPDATE supervisor_regions SET supervisor_id = ? WHERE supervisor_id = ?",
                (int(target["id"]), int(supervisor_id)),
            )
            transferred_regions = sorted(old_regions)
            for s in active_stores:
                if (
                    _store_matches_supervisor(
                        s["supervisor"],
                        sup_name=before["name"],
                        sup_phone=before["phone"],
                    )
                    or s["region"] in old_regions_set
                ):
                    if _upsert_store_supervisor_contact(
                        conn,
                        s["code"],
                        name=target["name"],
                        phone=target["phone"],
                        open_id=target["open_id"],
                        now=now,
                        actor=actor,
                    ):
                        affected_stores += 1
        else:
            for s in active_stores:
                if _store_matches_supervisor(
                    s["supervisor"],
                    sup_name=before["name"],
                    sup_phone=before["phone"],
                ):
                    if _clear_store_supervisor_contact(conn, s["code"], now=now, actor=actor):
                        affected_stores += 1

        conn.execute("DELETE FROM supervisors WHERE id = ?", (int(supervisor_id),))
        db.set_meta(conn, "supervisors_initialized", "1")

        if target is not None:
            summary = (
                f"删除督导 {before['name']}，移交至 {target['name']}"
                f"（移交区域 {len(transferred_regions)} 个，更新在网门店 {affected_stores} 家）"
            )
        else:
            summary = f"删除督导 {before['name']}（已解除 {affected_stores} 家在网门店的督导关联）"

        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="delete_supervisor",
            store_code="",
            store_name=before["name"],
            summary=summary,
            diff={
                "deleted": {
                    "id": before["id"],
                    "name": before["name"],
                    "phone": before["phone"],
                    "managed_regions": before["managed_regions"],
                },
                "transferred_to": target["name"] if target is not None else "",
                "transferred_regions": transferred_regions,
                "affected_stores": affected_stores,
            },
            ts=now,
        )

    return {
        "deleted": before,
        "transferred_to": target["name"] if target is not None else "",
        "affected_stores": affected_stores,
        "transferred_regions": transferred_regions,
    }


def _parse_meta_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    low = str(raw).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


def get_todo_settings(conn: sqlite3.Connection) -> dict[str, bool]:
    """读取飞书待办创建对象配置（默认：给督导创建待办=开启，给门店联络人创建待办=关闭）。"""
    raw_sup = db.get_meta(conn, "todo_for_supervisor", "1")
    raw_store = db.get_meta(conn, "todo_for_store", "0")
    return {
        "todo_for_supervisor": _parse_meta_bool(raw_sup, True),
        "todo_for_store": _parse_meta_bool(raw_store, False),
    }


def update_todo_settings(
    conn: sqlite3.Connection,
    *,
    todo_for_supervisor: bool,
    todo_for_store: bool,
    actor: str = "system",
    actor_role: str = "",
) -> dict[str, bool]:
    """更新飞书待办创建对象配置并写入审计日志。"""
    before = get_todo_settings(conn)
    sup_flag = bool(todo_for_supervisor)
    store_flag = bool(todo_for_store)
    after = {
        "todo_for_supervisor": sup_flag,
        "todo_for_store": store_flag,
    }
    now = config.now_beijing()
    summary = (
        f"更新飞书待办创建配置：督导{'开启' if sup_flag else '关闭'}，"
        f"门店联络人{'开启' if store_flag else '关闭'}"
    )
    with conn:
        db.set_meta(conn, "todo_for_supervisor", "1" if sup_flag else "0")
        db.set_meta(conn, "todo_for_store", "1" if store_flag else "0")
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_todo_settings",
            store_code="",
            store_name="",
            summary=summary,
            diff={"before": before, "after": after},
            ts=now,
        )
    return after


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    active_stores = list_stores(conn, status="active")
    retired_count = conn.execute("SELECT COUNT(*) FROM stores WHERE status = 'retired'").fetchone()[0]
    regions = sorted({s["region"] for s in active_stores if s["region"]})
    supervisors = {s["supervisor"]["name"] for s in active_stores if s["supervisor"]["name"]}
    missing_manager = sum(1 for s in active_stores if not s["service_managers"])
    missing_oid = sum(
        1
        for s in active_stores
        if any(p.get("phone") and not p.get("open_id") for p in [s["supervisor"], *s["service_managers"]])
    )
    return {
        "active_count": len(active_stores),
        "retired_count": int(retired_count),
        "total_count": len(active_stores) + int(retired_count),
        "region_count": len(regions),
        "regions": regions,
        "supervisor_count": len(supervisors),
        "missing_manager_count": missing_manager,
        "missing_open_id_count": missing_oid,
    }


def list_audit_logs(
    conn: sqlite3.Connection,
    *,
    store_code: str = "",
    action: str = "",
    actor: str = "",
    limit: int = 100,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM audit_log"
    clauses: list[str] = []
    params: list[Any] = []
    if store_code:
        clauses.append("store_code = ?")
        params.append(normalize_code(store_code))
    if action:
        clauses.append("action = ?")
        params.append(action.strip())
    if actor:
        clauses.append("actor LIKE ?")
        params.append(f"%{actor.strip()}%")
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(sql, tuple(params)).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            diff = json.loads(row["diff_json"] or "{}")
        except ValueError:
            diff = {}
        out.append({
            "id": int(row["id"]),
            "ts": str(row["ts"]),
            "actor": str(row["actor"]),
            "actor_role": str(row["actor_role"] or ""),
            "action": str(row["action"]),
            "store_code": str(row["store_code"] or ""),
            "store_name": str(row["store_name"] or ""),
            "summary": str(row["summary"] or ""),
            "diff": diff,
        })
    return out


def _write_contacts(
    conn: sqlite3.Connection,
    code: str,
    sup: dict[str, str],
    mgrs: list[dict[str, str]],
    now: str,
) -> None:
    conn.execute("DELETE FROM store_contacts WHERE store_code = ?", (code,))
    if sup["name"] or sup["phone"] or sup["open_id"]:
        conn.execute(
            "INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at) "
            "VALUES (?, 'supervisor', 1, ?, ?, ?, ?)",
            (code, sup["name"], sup["phone"], sup["open_id"], now if sup["open_id"] else ""),
        )
    for slot, m in enumerate(mgrs[:4], start=1):
        conn.execute(
            "INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at) "
            "VALUES (?, 'service_manager', ?, ?, ?, ?, ?)",
            (code, slot, m["name"], m["phone"], m["open_id"], now if m["open_id"] else ""),
        )


def _record_audit(
    conn: sqlite3.Connection,
    *,
    actor: str,
    actor_role: str,
    action: str,
    store_code: str,
    store_name: str,
    summary: str,
    diff: dict[str, Any] | None = None,
    ts: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary, diff_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ts or config.now_beijing(),
            actor or "system",
            actor_role or "",
            action,
            store_code,
            store_name,
            summary,
            json.dumps(diff or {}, ensure_ascii=False),
        ),
    )


def _normalize_store_pcd(
    province: Any,
    city: Any,
    district: Any,
) -> tuple[str, str, str, list[str]]:
    """标准化并校验门店省/市/区；三项全空时允许留空，任一项非空则必须地理匹配一致。"""
    p = clean_text(province)
    c = clean_text(city)
    d = clean_text(district)
    if not p and not c and not d:
        return "", "", "", []
    res = geo.normalize_pcd(p, c, d)
    if not res.matched:
        detail = "；".join(res.warnings) if res.warnings else "省市区归属不一致"
        raise ValidationError(f"省市区地理匹配失败：{detail}")
    return res.province, res.city, res.district, list(res.warnings)


def create_store(
    conn: sqlite3.Connection,
    *,
    code: str,
    name: str,
    region: str,
    province: str = "",
    city: str = "",
    district: str = "",
    note: str = "",
    full_name: str = "",
    legacy_code: str = "",
    legacy_name: str = "",
    store_type: str = "",
    store_func: str = "",
    address: str = "",
    email: str = "",
    joined_at: str = "",
    tech_support: str = "",
    tech_director: str = "",
    tech_region: str = "",
    supervisor: dict[str, Any] | None = None,
    service_managers: list[dict[str, Any]] | None = None,
    actor: str = "system",
    actor_role: str = "",
    strict_phone: bool = True,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[dict[str, Any], list[str]]:
    norm_code = normalize_code(code)
    norm_name = clean_text(name)
    norm_reg = normalize_region(region)
    if not norm_code:
        raise ValidationError("店代码不能为空")
    if not _CODE_RE.match(norm_code):
        raise ValidationError("店代码仅支持 2~32 位大写字母、数字、下划线或短横线")
    if not norm_name:
        raise ValidationError("店名称不能为空")
    if not norm_reg:
        raise ValidationError("区域不能为空")

    norm_prov, norm_city, norm_dist, geo_warnings = _normalize_store_pcd(province, city, district)

    if conn.execute("SELECT 1 FROM stores WHERE code = ?", (norm_code,)).fetchone():
        raise ConflictError(f"店代码 {norm_code} 已存在")

    sup, mgrs, contact_warnings = _prepare_contacts(
        conn,
        supervisor,
        service_managers,
        strict_phone=strict_phone,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
    )
    warnings = [*geo_warnings, *contact_warnings]
    now = config.now_beijing()
    ext_vals = (
        clean_text(full_name),
        normalize_code(legacy_code) if clean_text(legacy_code) else "",
        clean_text(legacy_name),
        clean_text(store_type),
        clean_text(store_func),
        clean_text(address),
        clean_text(email),
        clean_text(joined_at),
        clean_text(tech_support),
        clean_text(tech_director),
        clean_text(tech_region),
    )
    with conn:
        max_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM stores").fetchone()[0]
        conn.execute(
            "INSERT INTO stores("
            "  code, name, region, province, city, district, status, "
            "  retired_at, retired_reason, retired_by, note, seq, "
            "  created_at, updated_at, created_by, updated_by, "
            "  full_name, legacy_code, legacy_name, store_type, store_func, "
            "  address, email, joined_at, tech_support, tech_director, tech_region"
            ") VALUES (?, ?, ?, ?, ?, ?, 'active', '', '', '', ?, ?, ?, ?, ?, ?, "
            "  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                norm_code,
                norm_name,
                norm_reg,
                norm_prov,
                norm_city,
                norm_dist,
                clean_text(note),
                int(max_seq) + 1,
                now,
                now,
                actor,
                actor,
                *ext_vals,
            ),
        )
        _write_contacts(conn, norm_code, sup, mgrs, now)
        store_after = get_store(conn, norm_code)
        assert store_after is not None
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="create_store",
            store_code=norm_code,
            store_name=norm_name,
            summary=f"新增门店 {norm_code} {norm_name}（{norm_reg}，督导：{sup['name'] or '未填'}，售后负责人：{len(mgrs)} 人）",
            diff={"after": _audit_snapshot(store_after)},
            ts=now,
        )
    _notify_store_status_change(store_after, change_action="新增门店", actor=actor, note=clean_text(note))
    return store_after, warnings


def _audit_snapshot(store: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": store["name"],
        "full_name": store.get("full_name", ""),
        "legacy_code": store.get("legacy_code", ""),
        "legacy_name": store.get("legacy_name", ""),
        "store_type": store.get("store_type", ""),
        "store_func": store.get("store_func", ""),
        "region": store["region"],
        "province": store["province"],
        "city": store["city"],
        "district": store["district"],
        "address": store.get("address", ""),
        "email": store.get("email", ""),
        "joined_at": store.get("joined_at", ""),
        "tech_support": store.get("tech_support", ""),
        "tech_director": store.get("tech_director", ""),
        "tech_region": store.get("tech_region", ""),
        "status": store["status"],
        "note": store["note"],
        "supervisor": {
            "name": store["supervisor"]["name"],
            "phone": store["supervisor"]["phone"],
        },
        "service_managers": [
            {"name": m["name"], "phone": m["phone"]}
            for m in store["service_managers"]
        ],
    }


_AUDIT_FIELD_LABEL = {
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


def _diff_snapshots(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    changes: dict[str, dict[str, Any]] = {}
    for key in after:
        if before.get(key) != after.get(key):
            changes[key] = {"before": before.get(key), "after": after.get(key)}
    return changes


def update_store(
    conn: sqlite3.Connection,
    code: str,
    *,
    name: str,
    region: str,
    province: str = "",
    city: str = "",
    district: str = "",
    note: str = "",
    full_name: str | None = None,
    legacy_code: str | None = None,
    legacy_name: str | None = None,
    store_type: str | None = None,
    store_func: str | None = None,
    address: str | None = None,
    email: str | None = None,
    joined_at: str | None = None,
    tech_support: str | None = None,
    tech_director: str | None = None,
    tech_region: str | None = None,
    supervisor: dict[str, Any] | None = None,
    service_managers: list[dict[str, Any]] | None = None,
    actor: str = "system",
    actor_role: str = "",
    strict_phone: bool = True,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[dict[str, Any], list[str]]:
    norm_code = normalize_code(code)
    before = get_store(conn, norm_code)
    if before is None:
        raise NotFoundError(f"未找到门店：{norm_code}")

    norm_name = clean_text(name)
    norm_reg = normalize_region(region)
    if not norm_name:
        raise ValidationError("店名称不能为空")
    if not norm_reg:
        raise ValidationError("区域不能为空")

    norm_prov, norm_city, norm_dist, geo_warnings = _normalize_store_pcd(province, city, district)

    # 仅保留手机号未变的现有 open_id，手机号变了则重新解析
    same_phone_oids: dict[str, str] = {}
    if before["supervisor"].get("phone") and before["supervisor"].get("open_id"):
        same_phone_oids[before["supervisor"]["phone"]] = before["supervisor"]["open_id"]
    for m in before["service_managers"]:
        if m.get("phone") and m.get("open_id"):
            same_phone_oids[m["phone"]] = m["open_id"]

    sup, mgrs, contact_warnings = _prepare_contacts(
        conn,
        supervisor,
        service_managers,
        strict_phone=strict_phone,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
        existing_store_contacts=same_phone_oids,
    )
    warnings = [*geo_warnings, *contact_warnings]
    now = config.now_beijing()
    ext_in = {
        "full_name": full_name,
        "legacy_code": legacy_code,
        "legacy_name": legacy_name,
        "store_type": store_type,
        "store_func": store_func,
        "address": address,
        "email": email,
        "joined_at": joined_at,
        "tech_support": tech_support,
        "tech_director": tech_director,
        "tech_region": tech_region,
    }
    resolved_ext: dict[str, str] = {}
    for k, v in ext_in.items():
        if v is None:
            resolved_ext[k] = str(before.get(k, "") or "")
        elif k == "legacy_code":
            resolved_ext[k] = normalize_code(v) if clean_text(v) else ""
        else:
            resolved_ext[k] = clean_text(v)
    with conn:
        conn.execute(
            "UPDATE stores SET name=?, region=?, province=?, city=?, district=?, note=?, "
            "full_name=?, legacy_code=?, legacy_name=?, store_type=?, store_func=?, "
            "address=?, email=?, joined_at=?, tech_support=?, tech_director=?, tech_region=?, "
            "updated_at=?, updated_by=? WHERE code=?",
            (
                norm_name,
                norm_reg,
                norm_prov,
                norm_city,
                norm_dist,
                clean_text(note),
                resolved_ext["full_name"],
                resolved_ext["legacy_code"],
                resolved_ext["legacy_name"],
                resolved_ext["store_type"],
                resolved_ext["store_func"],
                resolved_ext["address"],
                resolved_ext["email"],
                resolved_ext["joined_at"],
                resolved_ext["tech_support"],
                resolved_ext["tech_director"],
                resolved_ext["tech_region"],
                now,
                actor,
                norm_code,
            ),
        )
        _write_contacts(conn, norm_code, sup, mgrs, now)
        after = get_store(conn, norm_code)
        assert after is not None
        diff = _diff_snapshots(_audit_snapshot(before), _audit_snapshot(after))
        changed_fields = (
            "、".join(_AUDIT_FIELD_LABEL.get(k, k) for k in diff.keys())
            if diff
            else "刷新联系人信息"
        )
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_store",
            store_code=norm_code,
            store_name=norm_name,
            summary=f"编辑门店 {norm_code} {norm_name}：{changed_fields}",
            diff=diff,
            ts=now,
        )
    return after, warnings


def retire_store(
    conn: sqlite3.Connection,
    code: str,
    *,
    reason: str = "",
    actor: str = "system",
    actor_role: str = "",
) -> dict[str, Any]:
    norm_code = normalize_code(code)
    before = get_store(conn, norm_code)
    if before is None:
        raise NotFoundError(f"未找到门店：{norm_code}")
    if before["status"] == "retired":
        raise ConflictError(f"门店 {norm_code} 已处于退网状态")
    reason_clean = clean_text(reason)
    now = config.now_beijing()
    with conn:
        conn.execute(
            "UPDATE stores SET status='retired', retired_at=?, retired_reason=?, retired_by=?, "
            "updated_at=?, updated_by=? WHERE code=?",
            (now, reason_clean, actor, now, actor, norm_code),
        )
        after = get_store(conn, norm_code)
        assert after is not None
        summary = (
            f"门店退网 {norm_code} {after['name']}，原因：{reason_clean}"
            if reason_clean
            else f"门店退网 {norm_code} {after['name']}"
        )
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="retire_store",
            store_code=norm_code,
            store_name=after["name"],
            summary=summary,
            diff={"status": {"before": "active", "after": "retired"}, "retired_reason": reason_clean},
            ts=now,
        )
    _notify_store_status_change(after, change_action="门店退网", actor=actor, note=reason_clean)
    return after


def restore_store(
    conn: sqlite3.Connection,
    code: str,
    *,
    reason: str = "",
    actor: str = "system",
    actor_role: str = "",
) -> dict[str, Any]:
    norm_code = normalize_code(code)
    before = get_store(conn, norm_code)
    if before is None:
        raise NotFoundError(f"未找到门店：{norm_code}")
    if before["status"] == "active":
        raise ConflictError(f"门店 {norm_code} 已处于在网状态")
    reason_clean = clean_text(reason) or "恢复在网"
    now = config.now_beijing()
    with conn:
        conn.execute(
            "UPDATE stores SET status='active', retired_at='', retired_reason='', retired_by='', "
            "updated_at=?, updated_by=? WHERE code=?",
            (now, actor, norm_code),
        )
        after = get_store(conn, norm_code)
        assert after is not None
        _record_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="restore_store",
            store_code=norm_code,
            store_name=after["name"],
            summary=f"门店恢复在网 {norm_code} {after['name']}（{reason_clean}）",
            diff={"status": {"before": "retired", "after": "active"}, "reason": reason_clean},
            ts=now,
        )
    _notify_store_status_change(after, change_action="恢复在网", actor=actor, note=reason_clean)
    return after


def _notify_store_status_change(
    store: dict[str, Any],
    *,
    change_action: str,
    actor: str,
    note: str = "",
) -> None:
    if str(actor or "").strip().lower() in ("seed", "bitable-sync", "bitable-webhook"):
        return
    try:
        from lanxin_auth.lanclaw import (
            NotifyConfigStore,
            dispatch_rule_to_recipients,
            is_lanclaw_enabled,
            public_base_url,
        )

        if not is_lanclaw_enabled():
            return
        rf = config.notify_rules_path()
        hc_store = NotifyConfigStore("contacts", rf)
        rules = hc_store.active_rules_for_trigger("store_status_changed")
        if not rules:
            return
        recips: list[dict[str, str]] = []
        sup = store.get("supervisor") or {}
        if sup.get("open_id") or sup.get("phone"):
            recips.append({
                "name": str(sup.get("name") or "服务督导"),
                "open_id": str(sup.get("open_id") or ""),
                "phone": str(sup.get("phone") or ""),
                "role": "supervisor",
            })
        for mgr in store.get("service_managers") or []:
            if mgr.get("open_id") or mgr.get("phone"):
                recips.append({
                    "name": str(mgr.get("name") or "售后业务负责人"),
                    "open_id": str(mgr.get("open_id") or ""),
                    "phone": str(mgr.get("phone") or ""),
                    "role": "store",
                })
        recips.extend(config.admin_remind_targets())
        ctx = {
            "门店编码": store.get("code") or "",
            "门店名称": store.get("name") or "",
            "区域": store.get("region") or "",
            "服务督导": str(sup.get("name") or "未分配"),
            "变更类型": change_action,
            "操作人": actor or "系统",
            "变更说明": note or "常规调整",
        }
        contacts_base = (
            (os.getenv("CONTACTS_PUBLIC_BASE_URL") or "").strip().rstrip("/")
            or f"{public_base_url()}/contacts"
        )
        store_code = str(store.get("code") or "").strip()
        detail_url = f"{contacts_base}/stores/{store_code}" if store_code else f"{contacts_base}/"
        card_buttons = [
            {"label": "查看门店联络人", "url": detail_url, "type": "primary"},
        ]
        if store_code:
            card_buttons.append({"label": "门店通讯录", "url": f"{contacts_base}/", "type": "default"})
        hc_client = feishu.make_lanclaw_client(default_buttons=card_buttons)
        for rule in rules:
            dispatch_rule_to_recipients(
                hc_store,
                rule,
                context=ctx,
                recipients=recips,
                client=hc_client,
                action_url=detail_url,
                action_label="查看门店联络人",
                event_type="store_status_changed",
                biz_key=f"store-change:{store_code}:{change_action}",
            )
    except Exception:  # noqa: BLE001
        pass


def resolve_missing_open_ids(
    conn: sqlite3.Connection,
    *,
    actor: str = "system",
    actor_role: str = "",
    resolver: feishu.PhoneResolver | None = None,
) -> dict[str, Any]:
    """批量补全在网门店联系人与督导主表缺失的 LanClaw 飞书 open_id。"""
    rows = conn.execute(
        "SELECT sc.id, sc.store_code, sc.phone "
        "FROM store_contacts sc JOIN stores s ON s.code = sc.store_code "
        "WHERE s.status = 'active' AND sc.phone != '' AND sc.open_id = ''"
    ).fetchall()
    sup_rows = conn.execute(
        "SELECT id, name, phone FROM supervisors WHERE phone != '' AND open_id = ''"
    ).fetchall()
    total_checked = len(rows) + len(sup_rows)
    if total_checked == 0:
        return {"checked": 0, "resolved": 0, "remaining": 0, "message": "所有在网联系人均已匹配飞书账号"}

    phones = sorted({*[str(r["phone"]) for r in rows], *[str(r["phone"]) for r in sup_rows]})
    fn = resolver or (feishu.resolve_phones_batch if feishu.feishu_enabled() else None)
    if fn is None:
        raise RuntimeError("飞书同步服务暂未配置，无法在线同步飞书账号")
    resolved_map = fn(phones) or {}
    now = config.now_beijing()
    updated = 0
    with conn:
        for r in rows:
            oid = resolved_map.get(str(r["phone"]), "")
            if oid:
                conn.execute(
                    "UPDATE store_contacts SET open_id = ?, open_id_resolved_at = ? WHERE id = ?",
                    (oid, now, int(r["id"])),
                )
                updated += 1
        for r in sup_rows:
            oid = resolved_map.get(str(r["phone"]), "")
            if oid:
                conn.execute(
                    "UPDATE supervisors SET open_id = ?, open_id_resolved_at = ?, updated_at = ? WHERE id = ?",
                    (oid, now, now, int(r["id"])),
                )
                updated += 1
        if updated:
            _record_audit(
                conn,
                actor=actor,
                actor_role=actor_role,
                action="resolve_open_ids",
                store_code="",
                store_name="",
                summary=f"批量同步飞书账号：检查 {total_checked} 条，成功 {updated} 条",
                diff={"checked": total_checked, "resolved": updated},
                ts=now,
            )
    remaining = total_checked - updated
    return {
        "checked": total_checked,
        "resolved": updated,
        "remaining": remaining,
        "message": f"检查 {total_checked} 条，成功同步 {updated} 条，未匹配 {remaining} 条",
    }


def normalize_existing_stores(
    conn: sqlite3.Connection,
    *,
    actor: str = "system",
    actor_role: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """批量用地理匹配规范化库中既有门店的省/市/区字段。"""
    rows = conn.execute(
        "SELECT code, name, province, city, district FROM stores ORDER BY seq ASC, code ASC"
    ).fetchall()
    updated_items: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    unchanged = 0
    skipped_empty = 0
    now = config.now_beijing()

    for r in rows:
        code = str(r["code"])
        name = str(r["name"])
        raw_p = str(r["province"] or "")
        raw_c = str(r["city"] or "")
        raw_d = str(r["district"] or "")
        if not clean_text(raw_p) and not clean_text(raw_c) and not clean_text(raw_d):
            skipped_empty += 1
            continue
        res = geo.normalize_pcd(raw_p, raw_c, raw_d)
        if not res.matched:
            unmatched.append({
                "code": code,
                "name": name,
                "province": raw_p,
                "city": raw_c,
                "district": raw_d,
                "warnings": list(res.warnings),
            })
            continue
        if (res.province, res.city, res.district) != (raw_p, raw_c, raw_d):
            updated_items.append({
                "code": code,
                "name": name,
                "before": [raw_p, raw_c, raw_d],
                "after": [res.province, res.city, res.district],
                "warnings": list(res.warnings),
            })
        else:
            unchanged += 1

    if updated_items and not dry_run:
        with conn:
            for item in updated_items:
                p, c, d = item["after"]
                conn.execute(
                    "UPDATE stores SET province=?, city=?, district=?, updated_at=?, updated_by=? WHERE code=?",
                    (p, c, d, now, actor, item["code"]),
                )
            _record_audit(
                conn,
                actor=actor,
                actor_role=actor_role,
                action="normalize_geo",
                store_code="",
                store_name="",
                summary=f"批量省市区地理规范化：检查 {len(rows)} 家，更新 {len(updated_items)} 家，未匹配 {len(unmatched)} 家",
                diff={
                    "checked": len(rows),
                    "updated": len(updated_items),
                    "unmatched": len(unmatched),
                },
                ts=now,
            )

    return {
        "checked": len(rows),
        "updated": len(updated_items),
        "unchanged": unchanged,
        "skipped_empty": skipped_empty,
        "unmatched": unmatched,
        "updated_items": updated_items,
        "dry_run": dry_run,
    }
