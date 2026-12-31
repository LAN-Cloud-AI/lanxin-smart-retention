"""门店与用户分群（门店档案 / 车主档案 / 车辆档案 / 用户分群）只读 SQLite 数据源。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote

from ..masking import mask_person_name, mask_phone, mask_sensitive_text
from ..safe_io import read_json_path, sqlite_ro_uri

DEFAULT_GROUPS_DB_PATH = "/var/lib/lanxin-retention/data/store-groups/store_groups.sqlite3"
MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000

_STORE_SYSTEM_PATHS: tuple[tuple[str, str], ...] = (
    ("groups", "/segments/stores/{code}"),
    ("contacts", "/contacts/stores/{code}"),
    ("cleaner", "/timeout/stores/{code}"),
    ("report", "/report/stores/{code}"),
    ("nss", "/nss/stores/{code}"),
    ("accident", "/accident/stores/{code}"),
    ("vip", "/vip/stores/{code}"),
)


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _bounded(value: Any, limit: int = MAX_QUERY_CHARS) -> str:
    return _text(value)[:limit]


def _clamp_limit(value: Any, default: int = 50, maximum: int = 200) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    return max(1, min(num, maximum))


def _clamp_offset(value: Any, maximum: int = MAX_OFFSET) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(num, maximum))


def _resolve_db_path(groups_db_path: str | Path | None = None) -> Path | None:
    if groups_db_path is not None:
        raw = _text(groups_db_path)
        if not raw:
            return None
        return Path(raw).expanduser()
    env_raw = _text(os.getenv("LANXIN_GROUPS_DB_PATH"))
    if env_raw:
        return Path(env_raw).expanduser()
    default_p = Path(DEFAULT_GROUPS_DB_PATH)
    return default_p if default_p.is_file() else None


def _connect_ro(groups_db_path: str | Path | None = None) -> tuple[sqlite3.Connection | None, str]:
    path = _resolve_db_path(groups_db_path)
    if path is None:
        return None, "LANXIN_GROUPS_DB_PATH 未配置"
    try:
        if path.is_symlink():
            return None, "数据库路径不允许符号链接"
        if not path.is_file():
            return None, "store_groups.sqlite3 不存在"
        conn = sqlite3.connect(sqlite_ro_uri(path), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        return conn, ""
    except (sqlite3.Error, OSError):
        return None, "store_groups.sqlite3 无法打开"


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _owner_url(segments_base: str, owner_id: str) -> str:
    base = _text(segments_base).rstrip("/")
    oid = _text(owner_id)
    if not base or not oid:
        return ""
    return f"{base}/owners/{quote(oid, safe='')}"


def _vehicle_url(segments_base: str, vin: str) -> str:
    base = _text(segments_base).rstrip("/")
    vu = _text(vin).upper()
    if not base or not vu:
        return ""
    return f"{base}/vehicles/{quote(vu, safe='')}"


def _public_origin_from_segments_base(segments_base: str) -> str:
    base = _text(segments_base).rstrip("/")
    if not base:
        return ""
    if base.endswith("/segments"):
        return base[: -len("/segments")].rstrip("/")
    return base


def _store_url(segments_base: str, store_code: str) -> str:
    base = _text(segments_base).rstrip("/")
    sc = _text(store_code).upper()
    if not base or not sc:
        return ""
    return f"{base}/stores/{quote(sc, safe='')}"


def _store_urls(segments_base: str, store_code: str) -> dict[str, str]:
    sc = _text(store_code).upper()
    origin = _public_origin_from_segments_base(segments_base)
    if not origin or not sc:
        return {}
    quoted = quote(sc, safe="")
    return {
        sys_id: f"{origin}{tpl.format(code=quoted)}"
        for sys_id, tpl in _STORE_SYSTEM_PATHS
    }


def _cohort_url(segments_base: str, entity_type: str, cohort_id: str) -> str:
    base = _text(segments_base).rstrip("/")
    cid = _text(cohort_id)
    if not base or not cid:
        return ""
    et = entity_type if entity_type in ("person", "vehicle", "store") else "vehicle"
    return f"{base}/cohorts?entity_type={et}&cohort_id={quote(cid, safe='')}"


def _infer_entity_type(raw_entity: Any, cohort_id: str) -> str:
    et = _text(raw_entity).lower()
    if et in ("person", "vehicle", "store"):
        return et
    cid = _text(cohort_id).lower()
    if cid.startswith(("base-person", "builtin-person")):
        return "person"
    if cid.startswith(("base-store", "builtin-store", "store-")):
        return "store"
    return "vehicle"


def lookup_owner_ids_by_vins(
    vins: list[str],
    *,
    groups_db_path: str | Path | None = None,
) -> dict[str, str]:
    """按 VIN 批量只读反查主要关联人 ID（优先 owner_id，次选 user_id）。"""
    clean = sorted({_text(v).upper() for v in vins if _text(v)})
    if not clean:
        return {}
    conn, _ = _connect_ro(groups_db_path)
    if conn is None:
        return {}
    out: dict[str, str] = {}
    try:
        va_cols = _table_columns(conn, "vehicle_attribution")
        if "vin" not in va_cols:
            return {}
        oid_sel = "owner_id" if "owner_id" in va_cols else "'' AS owner_id"
        uid_sel = "user_id" if "user_id" in va_cols else "'' AS user_id"
        for i in range(0, len(clean), 400):
            chunk = clean[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT vin, {oid_sel}, {uid_sel} FROM vehicle_attribution WHERE vin IN ({ph})",
                chunk,
            ).fetchall()
            for r in rows:
                vu = _text(r["vin"]).upper()
                pid = _text(r["owner_id"]) or _text(r["user_id"])
                if vu and pid:
                    out[vu] = pid
    except sqlite3.Error:
        return out
    finally:
        conn.close()
    return out


def get_vehicle_profile(
    vin: str,
    *,
    full_detail: bool = False,
    groups_db_path: str | Path | None = None,
    segments_base: str = "",
) -> dict[str, Any]:
    """按 VIN 只读查询车辆档案详情、关联车主/用车人及所属用户分群。"""
    vin_u = _bounded(vin, 40).upper()
    if not vin_u:
        return {
            "ok": False,
            "found": False,
            "entity_type": "vehicle",
            "error": "请提供有效的车架号 (vin)",
            "owner_url": "",
            "vehicle_url": "",
            "vehicle": None,
        }
    conn, err = _connect_ro(groups_db_path)
    if conn is None:
        return {
            "ok": False,
            "found": False,
            "entity_type": "vehicle",
            "error": err,
            "owner_url": "",
            "vehicle_url": "",
            "vehicle": None,
        }

    try:
        va_cols = _table_columns(conn, "vehicle_attribution")
        op_cols = _table_columns(conn, "owner_profiles")
        cs_cols = _table_columns(conn, "canonical_stores")
        if "vin" not in va_cols:
            return {
                "ok": False,
                "found": False,
                "entity_type": "vehicle",
                "error": "vehicle_attribution 表不存在",
                "owner_url": "",
                "vehicle_url": "",
                "vehicle": None,
            }

        def _sel(col: str) -> str:
            return f"va.{col}" if col in va_cols else f"'' AS {col}"

        has_cs = bool("code" in cs_cols and "name" in cs_cols and "target_code" in va_cols)
        cs_join = "LEFT JOIN canonical_stores cs ON cs.code = va.target_code" if has_cs else ""
        cs_name = "COALESCE(cs.name, '') AS cs_name" if has_cs else "'' AS cs_name"
        cs_region = (
            "COALESCE(cs.region, '') AS cs_region"
            if (has_cs and "region" in cs_cols)
            else "'' AS cs_region"
        )
        row = conn.execute(
            f"SELECT {_sel('vin')}, {_sel('plate')}, {_sel('brand')}, {_sel('aftersales_series')}, "
            f"{_sel('series')}, {_sel('model')}, {_sel('data_type')}, {_sel('vip_level')}, "
            f"{_sel('delivery_date')}, {_sel('target_code')}, {_sel('own_store_code')}, "
            f"{_sel('own_store_name')}, {_sel('owner_id')}, {_sel('owner_name')}, "
            f"{_sel('owner_name_masked')}, {_sel('owner_phone')}, {_sel('user_id')}, "
            f"{_sel('user_name')}, {_sel('user_name_masked')}, {_sel('user_phone')}, "
            f"{cs_name}, {cs_region} "
            f"FROM vehicle_attribution va {cs_join} WHERE va.vin = ? LIMIT 1",
            (vin_u,),
        ).fetchone()

        v_url = _vehicle_url(segments_base, vin_u)
        if row is None:
            return {
                "ok": True,
                "found": False,
                "entity_type": "vehicle",
                "vin": vin_u,
                "owner_url": "",
                "vehicle_url": v_url,
                "vehicle": {
                    "entity_type": "vehicle",
                    "vin": vin_u,
                    "owner_url": "",
                    "vehicle_url": v_url,
                    "cohorts": [],
                },
            }

        oid = _text(row["owner_id"])
        uid = _text(row["user_id"])
        raw_oname = _text(row["owner_name"]) or _text(row["owner_name_masked"])
        raw_uname = _text(row["user_name"]) or _text(row["user_name_masked"])
        raw_ophone = _text(row["owner_phone"])
        raw_uphone = _text(row["user_phone"])

        if op_cols and "owner_id" in op_cols and (oid or uid):
            q_ids = [x for x in (oid, uid) if x]
            ph = ",".join("?" for _ in q_ids)
            cn_sel = "customer_name" if "customer_name" in op_cols else "'' AS customer_name"
            nm_sel = "name_masked" if "name_masked" in op_cols else "'' AS name_masked"
            ph_sel = "phone" if "phone" in op_cols else "'' AS phone"
            p_rows = conn.execute(
                f"SELECT owner_id, {cn_sel}, {nm_sel}, {ph_sel} FROM owner_profiles WHERE owner_id IN ({ph})",
                q_ids,
            ).fetchall()
            pmap = {str(r["owner_id"]): r for r in p_rows}
            if oid in pmap:
                if not raw_oname:
                    raw_oname = _text(pmap[oid]["customer_name"]) or _text(pmap[oid]["name_masked"])
                if not raw_ophone:
                    raw_ophone = _text(pmap[oid]["phone"])
            if uid in pmap:
                if not raw_uname:
                    raw_uname = _text(pmap[uid]["customer_name"]) or _text(pmap[uid]["name_masked"])
                if not raw_uphone:
                    raw_uphone = _text(pmap[uid]["phone"])

        primary_pid = oid or uid
        primary_raw_name = (raw_oname or raw_uname) if oid else (raw_uname or raw_oname)
        o_url = _owner_url(segments_base, primary_pid) if primary_pid else ""

        cohorts: list[dict[str, Any]] = []
        uc_cols = _table_columns(conn, "user_cohorts")
        ucr_cols = _table_columns(conn, "user_cohort_records")
        if uc_cols and ucr_cols and "vin" in ucr_cols:
            et_sel = "uc.entity_type" if "entity_type" in uc_cols else "'' AS entity_type"
            c_rows = conn.execute(
                f"SELECT DISTINCT uc.id, uc.name, {et_sel} "
                "FROM user_cohort_records r JOIN user_cohorts uc ON uc.id = r.cohort_id "
                "WHERE r.vin = ? LIMIT 50",
                (vin_u,),
            ).fetchall()
            for cr in c_rows:
                cid = _text(cr["id"])
                et = _infer_entity_type(cr["entity_type"], cid)
                cohorts.append({
                    "id": cid,
                    "name": mask_sensitive_text(_text(cr["name"])),
                    "entity_type": et,
                    "cohort_url": _cohort_url(segments_base, et, cid),
                })

        store_code_val = _text(row["target_code"]) or _text(row["own_store_code"])
        veh_obj = {
            "entity_type": "vehicle",
            "vin": vin_u,
            "plate": _text(row["plate"]),
            "brand": _text(row["brand"]),
            "series": _text(row["aftersales_series"]) or _text(row["series"]),
            "model": _text(row["model"]),
            "data_type": _text(row["data_type"]),
            "vip_level": _text(row["vip_level"]),
            "delivery_date": _text(row["delivery_date"]),
            "store_code": store_code_val,
            "store_name": _text(row["cs_name"]) or _text(row["own_store_name"]),
            "store_url": _store_url(segments_base, store_code_val) if store_code_val else "",
            "region": _text(row["cs_region"]),
            "owner_id": oid,
            "owner_name": mask_person_name(raw_oname, True) if raw_oname else "",
            "owner_phone": mask_phone(raw_ophone) if raw_ophone else "",
            "user_id": uid,
            "user_name": mask_person_name(raw_uname, True) if raw_uname else "",
            "user_phone": mask_phone(raw_uphone) if raw_uphone else "",
            "primary_person_id": primary_pid,
            "primary_person_name": mask_person_name(primary_raw_name, True) if primary_raw_name else "",
            "owner_url": o_url,
            "vehicle_url": v_url,
            "cohorts": cohorts,
        }
        return {
            "ok": True,
            "found": True,
            "entity_type": "vehicle",
            "vin": vin_u,
            "owner_url": o_url,
            "vehicle_url": v_url,
            "vehicle": veh_obj,
        }
    except sqlite3.Error:
        return {
            "ok": False,
            "found": False,
            "entity_type": "vehicle",
            "error": "查询车辆档案失败",
            "owner_url": "",
            "vehicle_url": "",
            "vehicle": None,
        }
    finally:
        conn.close()


def get_owner_profile(
    owner_id: str = "",
    q: str = "",
    limit: int = 20,
    offset: int = 0,
    *,
    full_detail: bool = False,
    groups_db_path: str | Path | None = None,
    segments_base: str = "",
) -> dict[str, Any]:
    """按 owner_id 查询单个车主档案（含关联车辆），或按关键字分页检索车主档案列表。"""
    oid_q = _bounded(owner_id, 80)
    kw = _bounded(q)
    lim = _clamp_limit(limit, 20, 100)
    off = _clamp_offset(offset)

    conn, err = _connect_ro(groups_db_path)
    if conn is None:
        return {
            "ok": False,
            "entity_type": "person",
            "error": err,
            "owner_url": "",
            "vehicle_url": "",
            "items": [],
            "total": 0,
        }

    try:
        op_cols = _table_columns(conn, "owner_profiles")
        if "owner_id" not in op_cols:
            return {
                "ok": False,
                "entity_type": "person",
                "error": "owner_profiles 表不存在",
                "owner_url": "",
                "vehicle_url": "",
                "items": [],
                "total": 0,
            }

        def _op(col: str) -> str:
            return col if col in op_cols else f"'' AS {col}"

        def _project_owner(row: sqlite3.Row) -> dict[str, Any]:
            oid = _text(row["owner_id"])
            raw_name = _text(row["customer_name"]) or _text(row["name_masked"])
            raw_phone = _text(row["phone"]) or _text(row["phone_masked"])
            o_url = _owner_url(segments_base, oid)
            sc = _text(row["primary_store_code"])
            return {
                "entity_type": "person",
                "owner_id": oid,
                "customer_name": mask_person_name(raw_name, True) if raw_name else "",
                "phone": mask_phone(raw_phone) if raw_phone else "",
                "owner_type": _text(row["owner_type"]),
                "customer_type": _text(row["customer_type"]),
                "vip_level": _text(row["vip_level"]),
                "store_code": sc,
                "store_name": _text(row["primary_store_name"]),
                "store_url": _store_url(segments_base, sc) if sc else "",
                "region": _text(row["primary_region"]),
                "vehicle_count": int(row["vehicle_count"] or 0),
                "latest_delivery_date": _text(row["latest_delivery_date"]),
                "owner_url": o_url,
                "vehicle_url": "",
            }

        base_select = (
            f"SELECT {_op('owner_id')}, {_op('customer_name')}, {_op('name_masked')}, "
            f"{_op('phone')}, {_op('phone_masked')}, {_op('owner_type')}, {_op('customer_type')}, "
            f"{_op('vip_level')}, {_op('primary_store_code')}, {_op('primary_store_name')}, "
            f"{_op('primary_region')}, {_op('vehicle_count')}, {_op('latest_delivery_date')} "
            "FROM owner_profiles"
        )

        if oid_q:
            row = conn.execute(f"{base_select} WHERE owner_id = ? LIMIT 1", (oid_q,)).fetchone()
            if row is None:
                return {
                    "ok": True,
                    "found": False,
                    "entity_type": "person",
                    "owner_id": oid_q,
                    "owner_url": _owner_url(segments_base, oid_q),
                    "vehicle_url": "",
                    "owner": None,
                }
            owner_obj = _project_owner(row)
            vehicles: list[dict[str, Any]] = []
            va_cols = _table_columns(conn, "vehicle_attribution")
            if "vin" in va_cols and ("owner_id" in va_cols or "user_id" in va_cols):
                v_rows = conn.execute(
                    "SELECT vin, plate, aftersales_series, series, model, delivery_date, target_code, own_store_name "
                    "FROM vehicle_attribution WHERE owner_id = ? OR user_id = ? ORDER BY delivery_date DESC, vin ASC LIMIT 50",
                    (oid_q, oid_q),
                ).fetchall()
                for vr in v_rows:
                    vu = _text(vr["vin"]).upper()
                    v_url = _vehicle_url(segments_base, vu)
                    vehicles.append({
                        "entity_type": "vehicle",
                        "vin": vu,
                        "plate": _text(vr["plate"]),
                        "series": _text(vr["aftersales_series"]) or _text(vr["series"]),
                        "model": _text(vr["model"]),
                        "delivery_date": _text(vr["delivery_date"]),
                        "store_code": _text(vr["target_code"]),
                        "store_name": _text(vr["own_store_name"]),
                        "owner_url": owner_obj["owner_url"],
                        "vehicle_url": v_url,
                    })
            first_v_url = vehicles[0]["vehicle_url"] if vehicles else ""
            owner_obj["vehicle_url"] = first_v_url
            owner_obj["vehicles"] = vehicles
            return {
                "ok": True,
                "found": True,
                "entity_type": "person",
                "owner_id": owner_obj["owner_id"],
                "owner_url": owner_obj["owner_url"],
                "vehicle_url": first_v_url,
                "owner": owner_obj,
            }

        rows = conn.execute(f"{base_select} ORDER BY updated_at DESC, owner_id ASC LIMIT 5000").fetchall()
        kw_cf = kw.casefold()
        matched: list[dict[str, Any]] = []
        for r in rows:
            item = _project_owner(r)
            if kw_cf:
                # 只匹配当前角色可见的字段，防止普通用户通过原始姓名或客户编号进行搜索 oracle
                hay = " ".join(
                    _text(item.get(k))
                    for k in ("owner_id", "customer_name", "store_name", "region", "vip_level", "owner_type")
                ).casefold()
                if kw_cf not in hay:
                    continue
            matched.append(item)
        total = len(matched)
        page = matched[off : off + lim]
        return {
            "ok": True,
            "entity_type": "person",
            "items": page,
            "total": total,
            "limit": lim,
            "offset": off,
            "full_detail": bool(full_detail),
        }
    except sqlite3.Error:
        return {
            "ok": False,
            "entity_type": "person",
            "error": "查询车主档案失败",
            "owner_url": "",
            "vehicle_url": "",
            "items": [],
            "total": 0,
        }
    finally:
        conn.close()


def _synthesize_store_cohorts(
    conn: sqlite3.Connection,
    *,
    segments_base: str = "",
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, str]]]]:
    """合成动态/系统门店分群（base-store-directory 与 segments(is_system=1)），对齐 lanxin-groups v8。"""
    cs_cols = _table_columns(conn, "canonical_stores")
    if "code" not in cs_cols:
        return [], {}

    def _cs(col: str, default: str = "''") -> str:
        return col if col in cs_cols else f"{default} AS {col}"

    status_clause = "WHERE COALESCE(status, 'active') != 'retired'" if "status" in cs_cols else ""
    cs_rows = conn.execute(
        f"SELECT code, {_cs('name')}, {_cs('region')}, {_cs('store_type')}, "
        f"{_cs('store_func')}, {_cs('updated_at')} "
        f"FROM canonical_stores {status_clause} ORDER BY code ASC"
    ).fetchall()

    active_stores: list[dict[str, str]] = []
    active_by_code: dict[str, dict[str, str]] = {}
    latest_updated = ""
    for cr in cs_rows:
        sc = _text(cr["code"]).upper()
        if not sc:
            continue
        upd = _text(cr["updated_at"])
        if upd > latest_updated:
            latest_updated = upd
        rec = {
            "store_code": sc,
            "store_name": mask_sensitive_text(_text(cr["name"])),
            "region": _text(cr["region"]),
            "store_type": _text(cr["store_type"]),
            "store_func": _text(cr["store_func"]),
        }
        active_stores.append(rec)
        active_by_code[sc] = rec

    if not active_stores:
        return [], {}

    seg_clean = _text(segments_base).rstrip("/")
    store_list_url = f"{seg_clean}/stores" if seg_clean else ""
    cohorts: list[dict[str, Any]] = []
    records_by_id: dict[str, list[dict[str, str]]] = {}

    cohorts.append({
        "id": "base-store-directory",
        "name": "门店档案",
        "entity_type": "store",
        "entity_label": "店",
        "cohort_mode": "base",
        "is_default": False,
        "record_count": len(active_stores),
        "updated_at": latest_updated,
        "cohort_url": _cohort_url(segments_base, "store", "base-store-directory"),
        "owner_url": "",
        "vehicle_url": "",
        "store_url": store_list_url,
    })
    records_by_id["base-store-directory"] = active_stores

    seg_cols = _table_columns(conn, "segments")
    ss_cols = _table_columns(conn, "segment_stores")
    if (
        {"slug", "name", "is_system"} <= seg_cols
        and "store_code" in ss_cols
        and ("segment_slug" in ss_cols or ("segment_id" in ss_cols and "id" in seg_cols))
    ):
        upd_sel = "updated_at" if "updated_at" in seg_cols else "'' AS updated_at"
        order_by = "ORDER BY sort_order, name" if "sort_order" in seg_cols else "ORDER BY name"
        id_sel = "id" if "id" in seg_cols else "'' AS id"
        seg_rows = conn.execute(
            f"SELECT {id_sel}, slug, name, {upd_sel} "
            f"FROM segments WHERE is_system = 1 AND slug != 'all-active' {order_by}"
        ).fetchall()

        seg_store_codes: dict[str, set[str]] = {}
        if "segment_slug" in ss_cols:
            for sr in conn.execute("SELECT segment_slug, UPPER(store_code) AS sc FROM segment_stores").fetchall():
                slug_k = _text(sr["segment_slug"])
                sc_k = _text(sr["sc"]).upper()
                if slug_k and sc_k:
                    seg_store_codes.setdefault(slug_k, set()).add(sc_k)
        else:
            for sr in conn.execute(
                "SELECT s.slug AS segment_slug, UPPER(ss.store_code) AS sc "
                "FROM segment_stores ss JOIN segments s ON s.id = ss.segment_id"
            ).fetchall():
                slug_k = _text(sr["segment_slug"])
                sc_k = _text(sr["sc"]).upper()
                if slug_k and sc_k:
                    seg_store_codes.setdefault(slug_k, set()).add(sc_k)

        for srow in seg_rows:
            slug = _text(srow["slug"])
            if not slug or slug in records_by_id:
                continue
            allow = seg_store_codes.get(slug, set())
            matched_recs = [active_by_code[sc] for sc in sorted(allow) if sc in active_by_code]
            cohorts.append({
                "id": slug,
                "name": mask_sensitive_text(_text(srow["name"])),
                "entity_type": "store",
                "entity_label": "店",
                "cohort_mode": "builtin",
                "is_default": False,
                "record_count": len(matched_recs),
                "updated_at": _text(srow["updated_at"]) or latest_updated,
                "cohort_url": _cohort_url(segments_base, "store", slug),
                "owner_url": "",
                "vehicle_url": "",
                "store_url": store_list_url,
            })
            records_by_id[slug] = matched_recs

    return cohorts, records_by_id


def list_user_cohorts(
    entity_type: str = "",
    cohort_id: str = "",
    limit: int = 50,
    offset: int = 0,
    *,
    full_detail: bool = False,
    groups_db_path: str | Path | None = None,
    segments_base: str = "",
) -> dict[str, Any]:
    """列出用户分群（区分 person / vehicle / store 实体），可选附带指定分群明细及人/车/店直达链接。"""
    et_filter = _bounded(entity_type, 20).lower()
    if et_filter and et_filter not in ("person", "vehicle", "store"):
        return {
            "ok": False,
            "error": "entity_type 仅支持 person、vehicle 或 store",
            "items": [],
            "total": 0,
        }
    cid_filter = _bounded(cohort_id, 80)
    lim = _clamp_limit(limit, 50, 200)
    off = _clamp_offset(offset)

    conn, err = _connect_ro(groups_db_path)
    if conn is None:
        return {"ok": False, "error": err, "items": [], "total": 0}

    try:
        uc_cols = _table_columns(conn, "user_cohorts")
        cs_cols = _table_columns(conn, "canonical_stores")
        if "id" not in uc_cols and "code" not in cs_cols:
            return {"ok": False, "error": "user_cohorts 表不存在", "items": [], "total": 0}

        seg_clean = _text(segments_base).rstrip("/")
        entity_labels = {"person": "人", "vehicle": "车", "store": "店"}
        cohorts: list[dict[str, Any]] = []
        selected: dict[str, Any] | None = None

        dyn_store_cohorts: list[dict[str, Any]] = []
        dyn_store_records: dict[str, list[dict[str, str]]] = {}
        if not et_filter or et_filter == "store":
            dyn_store_cohorts, dyn_store_records = _synthesize_store_cohorts(
                conn, segments_base=segments_base
            )
        dyn_store_ids = {c["id"] for c in dyn_store_cohorts}

        if "id" in uc_cols:
            def _uc(col: str, default: str = "''") -> str:
                return col if col in uc_cols else f"{default} AS {col}"

            rows = conn.execute(
                f"SELECT id, name, {_uc('kind')}, {_uc('entity_type')}, {_uc('cohort_mode')}, "
                f"{_uc('is_default', '0')}, {_uc('record_count', '0')}, {_uc('updated_at')} "
                "FROM user_cohorts ORDER BY is_default DESC, updated_at DESC, id ASC"
            ).fetchall()

            for r in rows:
                cid = _text(r["id"])
                if cid in dyn_store_ids:
                    continue
                et = _infer_entity_type(r["entity_type"], cid)
                if et_filter and et != et_filter:
                    continue
                mode = _text(r["cohort_mode"]) or ("builtin" if _text(r["kind"]) == "builtin" else "upload")
                entry = {
                    "id": cid,
                    "name": mask_sensitive_text(_text(r["name"])),
                    "entity_type": et,
                    "entity_label": entity_labels.get(et, "车"),
                    "cohort_mode": mode,
                    "is_default": bool(r["is_default"]),
                    "record_count": int(r["record_count"] or 0),
                    "updated_at": _text(r["updated_at"]),
                    "cohort_url": _cohort_url(segments_base, et, cid),
                    "owner_url": f"{seg_clean}/owners" if (seg_clean and et == "person") else "",
                    "vehicle_url": f"{seg_clean}/vehicles" if (seg_clean and et == "vehicle") else "",
                    "store_url": f"{seg_clean}/stores" if (seg_clean and et == "store") else "",
                }
                cohorts.append(entry)
                if cid_filter and cid == cid_filter:
                    selected = entry

        if dyn_store_cohorts:
            if et_filter == "store":
                cohorts = [*dyn_store_cohorts, *cohorts]
            else:
                cohorts.extend(dyn_store_cohorts)
            if cid_filter and selected is None:
                for dc in dyn_store_cohorts:
                    if dc["id"] == cid_filter:
                        selected = dc
                        break

        result: dict[str, Any] = {
            "ok": True,
            "entity_type": et_filter or "all",
            "items": cohorts,
            "cohorts": cohorts,
            "total": len(cohorts),
        }

        if cid_filter:
            records: list[dict[str, Any]] = []
            rec_total = 0
            if selected is not None and cid_filter in dyn_store_records:
                all_store_recs = dyn_store_records[cid_filter]
                rec_total = len(all_store_recs)
                for sr in all_store_recs[off : off + lim]:
                    sc = sr["store_code"]
                    records.append({
                        "entity_type": "store",
                        "record_key": sc,
                        "owner_id": "",
                        "customer_name": "",
                        "vin": "",
                        "plate": "",
                        "series_name": "",
                        "model": "",
                        "delivery_date": "",
                        "store_code": sc,
                        "store_name": sr["store_name"],
                        "store_type": sr["store_type"],
                        "store_func": sr["store_func"],
                        "region": sr["region"],
                        "owner_url": "",
                        "vehicle_url": "",
                        "store_url": _store_url(segments_base, sc) if sc else "",
                        "store_urls": _store_urls(segments_base, sc) if sc else {},
                    })
            else:
                ucr_cols = _table_columns(conn, "user_cohort_records")
                if selected is not None and ucr_cols and "cohort_id" in ucr_cols:
                    def _ucr(col: str) -> str:
                        return col if col in ucr_cols else f"'' AS {col}"

                    rec_total = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id = ?",
                            (cid_filter,),
                        ).fetchone()[0]
                    )
                    r_rows = conn.execute(
                        f"SELECT {_ucr('record_key')}, {_ucr('owner_id')}, {_ucr('customer_name')}, "
                        f"{_ucr('vin')}, {_ucr('plate')}, {_ucr('series_name')}, {_ucr('model')}, "
                        f"{_ucr('delivery_date')}, {_ucr('store_code')}, {_ucr('store_name')}, "
                        f"{_ucr('region')}, {_ucr('store_type')}, {_ucr('store_func')} "
                        "FROM user_cohort_records WHERE cohort_id = ? ORDER BY record_key ASC LIMIT ? OFFSET ?",
                        (cid_filter, lim, off),
                    ).fetchall()
                    et_sel = selected["entity_type"]

                    cs_meta: dict[str, dict[str, str]] = {}
                    if et_sel == "store" and "code" in cs_cols:
                        def _cs_m(col: str) -> str:
                            return col if col in cs_cols else f"'' AS {col}"

                        for cr in conn.execute(
                            f"SELECT code, {_cs_m('name')}, {_cs_m('region')}, "
                            f"{_cs_m('store_type')}, {_cs_m('store_func')} FROM canonical_stores"
                        ).fetchall():
                            sc_u = _text(cr["code"]).upper()
                            if sc_u:
                                cs_meta[sc_u] = {
                                    "name": mask_sensitive_text(_text(cr["name"])),
                                    "region": _text(cr["region"]),
                                    "store_type": _text(cr["store_type"]),
                                    "store_func": _text(cr["store_func"]),
                                }

                    vins_need_owner = [
                        _text(rr["vin"]).upper()
                        for rr in r_rows
                        if _text(rr["vin"]) and not _text(rr["owner_id"])
                    ]
                    vin_to_owner = lookup_owner_ids_by_vins(vins_need_owner, groups_db_path=groups_db_path) if vins_need_owner else {}
                    for rr in r_rows:
                        raw_vin = _text(rr["vin"]).upper()
                        raw_oid = _text(rr["owner_id"]) or vin_to_owner.get(raw_vin, "")
                        raw_cname = _text(rr["customer_name"])
                        raw_sc = _text(rr["store_code"]).upper()
                        if et_sel == "store" and not raw_sc:
                            raw_sc = _text(rr["record_key"]).upper()
                        meta = cs_meta.get(raw_sc, {})
                        rec_store_name = mask_sensitive_text(_text(rr["store_name"])) or meta.get("name", "")
                        rec_region = _text(rr["region"]) or meta.get("region", "")
                        rec_store_type = _text(rr["store_type"]) or meta.get("store_type", "")
                        rec_store_func = _text(rr["store_func"]) or meta.get("store_func", "")
                        rec_obj: dict[str, Any] = {
                            "entity_type": et_sel,
                            "record_key": mask_sensitive_text(_text(rr["record_key"])),
                            "owner_id": raw_oid,
                            "customer_name": mask_person_name(raw_cname, True) if raw_cname else "",
                            "vin": raw_vin,
                            "plate": _text(rr["plate"]),
                            "series_name": _text(rr["series_name"]),
                            "model": _text(rr["model"]),
                            "delivery_date": _text(rr["delivery_date"]),
                            "store_code": raw_sc,
                            "store_name": rec_store_name,
                            "store_type": rec_store_type,
                            "store_func": rec_store_func,
                            "region": rec_region,
                            "owner_url": _owner_url(segments_base, raw_oid) if raw_oid else "",
                            "vehicle_url": _vehicle_url(segments_base, raw_vin) if raw_vin else "",
                            "store_url": _store_url(segments_base, raw_sc) if raw_sc else "",
                        }
                        if et_sel == "store":
                            rec_obj["store_urls"] = _store_urls(segments_base, raw_sc) if raw_sc else {}
                        records.append(rec_obj)
            result["selected_cohort"] = selected
            result["records"] = records
            result["records_total"] = rec_total
            result["limit"] = lim
            result["offset"] = off
        return result
    except sqlite3.Error:
        return {"ok": False, "error": "查询用户分群失败", "items": [], "total": 0}
    finally:
        conn.close()


def _parse_manager_names(raw: Any) -> list[str]:
    names: list[str] = []
    items: Any = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            items = json.loads(s)
        except ValueError:
            return [mask_sensitive_text(s)]
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, dict):
                nm = mask_sensitive_text(_text(entry.get("name")))
                if nm and nm not in names:
                    names.append(nm)
            elif isinstance(entry, str) and entry.strip():
                nm = mask_sensitive_text(entry.strip())
                if nm and nm not in names:
                    names.append(nm)
    return names


def _load_contacts_directory_map(contacts_export_path: str | Path | None) -> dict[str, dict[str, Any]]:
    raw_path = _text(contacts_export_path)
    if not raw_path:
        return {}
    data, status, _detail = read_json_path(raw_path)
    if status is not None or not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in data.get("stores") or []:
        if not isinstance(item, dict):
            continue
        code = _text(item.get("code")).upper()
        if not code:
            continue
        sup = item.get("supervisor") if isinstance(item.get("supervisor"), dict) else {}
        mgrs = item.get("service_managers") if isinstance(item.get("service_managers"), list) else []
        feishu_ready = bool(
            _text(sup.get("open_id"))
            or any(isinstance(m, dict) and _text(m.get("open_id")) for m in mgrs)
        )
        out[code] = {
            "code": code,
            "name": mask_sensitive_text(_text(item.get("name"))),
            "full_name": mask_sensitive_text(_text(item.get("full_name"))),
            "legacy_code": _text(item.get("legacy_code")).upper(),
            "legacy_name": mask_sensitive_text(_text(item.get("legacy_name"))),
            "store_type": _text(item.get("store_type")),
            "store_func": _text(item.get("store_func")),
            "status": _text(item.get("status")) or "active",
            "region": _text(item.get("region")),
            "province": _text(item.get("province")),
            "city": _text(item.get("city")),
            "district": _text(item.get("district")),
            "address": mask_sensitive_text(_text(item.get("address"))),
            "email": mask_sensitive_text(_text(item.get("email"))),
            "joined_at": _text(item.get("joined_at")),
            "supervisor_name": mask_sensitive_text(_text(sup.get("name"))),
            "service_manager_names": _parse_manager_names(mgrs),
            "feishu_ready": feishu_ready,
            "tech_support": mask_sensitive_text(_text(item.get("tech_support"))),
            "tech_director": mask_sensitive_text(_text(item.get("tech_director"))),
            "tech_region": mask_sensitive_text(_text(item.get("tech_region"))),
            "note": mask_sensitive_text(_text(item.get("note"))),
            "retired_at": _text(item.get("retired_at")),
            "retired_reason": mask_sensitive_text(_text(item.get("retired_reason"))),
        }
    return out


def get_store_profile(
    store_code: str = "",
    q: str = "",
    limit: int = 20,
    offset: int = 0,
    *,
    full_detail: bool = False,
    groups_db_path: str | Path | None = None,
    contacts_export_path: str | Path | None = None,
    segments_base: str = "",
) -> dict[str, Any]:
    """按店代码查询单家门店 31 字段总档案与 7 系统直达链接，或按关键字分页搜索门店档案（只读）。"""
    code_q = _bounded(store_code, 64).upper()
    kw = _bounded(q)
    lim = _clamp_limit(limit, 20, 100)
    off = _clamp_offset(offset)

    contacts_map = _load_contacts_directory_map(contacts_export_path)
    conn, err = _connect_ro(groups_db_path)

    if conn is None and not contacts_map:
        return {
            "ok": False,
            "entity_type": "store",
            "error": err,
            "store_url": _store_url(segments_base, code_q) if code_q else "",
            "store_urls": _store_urls(segments_base, code_q) if code_q else {},
            "items": [],
            "total": 0,
        }

    stores_by_code: dict[str, dict[str, Any]] = {}
    legacy_to_code: dict[str, str] = {}
    aliases_map: dict[str, list[str]] = {}
    segments_map: dict[str, list[str]] = {}
    veh_counts: dict[str, int] = {}
    owner_counts: dict[str, int] = {}
    vip_counts: dict[str, int] = {}
    group_counts: dict[str, int] = {}

    try:
        if conn is not None:
            cs_cols = _table_columns(conn, "canonical_stores")
            if "code" in cs_cols:
                def _cs(col: str, default: str = "''") -> str:
                    return col if col in cs_cols else f"{default} AS {col}"

                cs_rows = conn.execute(
                    f"SELECT code, {_cs('name')}, {_cs('full_name')}, {_cs('legacy_code')}, "
                    f"{_cs('legacy_name')}, {_cs('store_type')}, {_cs('store_func')}, "
                    f"{_cs('status', '''active''')}, {_cs('region')}, {_cs('province')}, "
                    f"{_cs('city')}, {_cs('district')}, {_cs('address')}, {_cs('email')}, "
                    f"{_cs('joined_at')}, {_cs('supervisor_name')}, {_cs('service_managers_json')}, "
                    f"{_cs('feishu_ready', '0')}, {_cs('tech_support')}, {_cs('tech_director')}, "
                    f"{_cs('tech_region')}, {_cs('note')}, {_cs('retired_at')}, {_cs('retired_reason')} "
                    "FROM canonical_stores ORDER BY code ASC"
                ).fetchall()

                for r in cs_rows:
                    sc = _text(r["code"]).upper()
                    if not sc:
                        continue
                    c_ext = contacts_map.get(sc, {})
                    mgr_names = _parse_manager_names(r["service_managers_json"]) or list(
                        c_ext.get("service_manager_names") or []
                    )
                    rec: dict[str, Any] = {
                        "code": sc,
                        "name": mask_sensitive_text(_text(r["name"])) or c_ext.get("name", ""),
                        "full_name": mask_sensitive_text(_text(r["full_name"])) or c_ext.get("full_name", ""),
                        "legacy_code": _text(r["legacy_code"]).upper() or c_ext.get("legacy_code", ""),
                        "legacy_name": mask_sensitive_text(_text(r["legacy_name"])) or c_ext.get("legacy_name", ""),
                        "store_type": _text(r["store_type"]) or c_ext.get("store_type", ""),
                        "store_func": _text(r["store_func"]) or c_ext.get("store_func", ""),
                        "status": _text(r["status"]) or c_ext.get("status", "active") or "active",
                        "region": _text(r["region"]) or c_ext.get("region", ""),
                        "province": _text(r["province"]) or c_ext.get("province", ""),
                        "city": _text(r["city"]) or c_ext.get("city", ""),
                        "district": _text(r["district"]) or c_ext.get("district", ""),
                        "address": mask_sensitive_text(_text(r["address"])) or c_ext.get("address", ""),
                        "email": mask_sensitive_text(_text(r["email"])) or c_ext.get("email", ""),
                        "joined_at": _text(r["joined_at"]) or c_ext.get("joined_at", ""),
                        "supervisor_name": mask_sensitive_text(_text(r["supervisor_name"])) or c_ext.get("supervisor_name", ""),
                        "service_manager_names": mgr_names,
                        "feishu_ready": bool(r["feishu_ready"]) or bool(c_ext.get("feishu_ready")),
                        "tech_support": mask_sensitive_text(_text(r["tech_support"])) or c_ext.get("tech_support", ""),
                        "tech_director": mask_sensitive_text(_text(r["tech_director"])) or c_ext.get("tech_director", ""),
                        "tech_region": mask_sensitive_text(_text(r["tech_region"])) or c_ext.get("tech_region", ""),
                        "note": mask_sensitive_text(_text(r["note"])) or c_ext.get("note", ""),
                        "retired_at": _text(r["retired_at"]) or c_ext.get("retired_at", ""),
                        "retired_reason": mask_sensitive_text(_text(r["retired_reason"])) or c_ext.get("retired_reason", ""),
                    }
                    stores_by_code[sc] = rec

            # 统计各门店车辆数
            va_cols = _table_columns(conn, "vehicle_attribution")
            if "target_code" in va_cols:
                for vr in conn.execute(
                    "SELECT UPPER(target_code) AS sc, COUNT(*) AS cnt "
                    "FROM vehicle_attribution WHERE target_code IS NOT NULL AND target_code != '' "
                    "GROUP BY UPPER(target_code)"
                ).fetchall():
                    sc = _text(vr["sc"]).upper()
                    if sc:
                        veh_counts[sc] = int(vr["cnt"] or 0)

            # 统计各门店车主数与 VIP 车主数
            op_cols = _table_columns(conn, "owner_profiles")
            if "primary_store_code" in op_cols:
                vip_expr = (
                    "SUM(CASE WHEN vip_level IS NOT NULL AND TRIM(vip_level) != '' THEN 1 ELSE 0 END)"
                    if "vip_level" in op_cols
                    else "0"
                )
                for orow in conn.execute(
                    f"SELECT UPPER(primary_store_code) AS sc, COUNT(*) AS cnt, {vip_expr} AS vip_cnt "
                    "FROM owner_profiles WHERE primary_store_code IS NOT NULL AND primary_store_code != '' "
                    "GROUP BY UPPER(primary_store_code)"
                ).fetchall():
                    sc = _text(orow["sc"]).upper()
                    if sc:
                        owner_counts[sc] = int(orow["cnt"] or 0)
                        vip_counts[sc] = int(orow["vip_cnt"] or 0)

            # 统计各门店归属客户群数（兼容 target_code / store_code 字段名）
            ga_cols = _table_columns(conn, "group_attributions")
            ga_code_col = "target_code" if "target_code" in ga_cols else ("store_code" if "store_code" in ga_cols else "")
            if ga_code_col:
                for gr in conn.execute(
                    f"SELECT UPPER({ga_code_col}) AS sc, COUNT(*) AS cnt "
                    f"FROM group_attributions WHERE {ga_code_col} IS NOT NULL AND {ga_code_col} != '' "
                    f"GROUP BY UPPER({ga_code_col})"
                ).fetchall():
                    sc = _text(gr["sc"]).upper()
                    if sc:
                        group_counts[sc] = int(gr["cnt"] or 0)

            # 读取历史别名与旧码映射
            sm_cols = _table_columns(conn, "store_mappings")
            if "target_code" in sm_cols and "raw_name" in sm_cols:
                rc_sel = "raw_code" if "raw_code" in sm_cols else "'' AS raw_code"
                st_where = "WHERE status = 'mapped'" if "status" in sm_cols else ""
                for mr in conn.execute(
                    f"SELECT UPPER(target_code) AS tc, raw_name, {rc_sel} FROM store_mappings {st_where}"
                ).fetchall():
                    tc = _text(mr["tc"]).upper()
                    rn = mask_sensitive_text(_text(mr["raw_name"]))
                    rc = _text(mr["raw_code"]).upper()
                    if tc and rn:
                        aliases_map.setdefault(tc, [])
                        if rn not in aliases_map[tc]:
                            aliases_map[tc].append(rn)
                    if tc and rc and rc not in legacy_to_code:
                        legacy_to_code[rc] = tc

            # 读取门店所属分群（segment_stores + store 类型 user_cohorts）
            ss_cols = _table_columns(conn, "segment_stores")
            seg_cols = _table_columns(conn, "segments")
            if "store_code" in ss_cols and "segment_slug" in ss_cols:
                for sr in conn.execute(
                    "SELECT UPPER(store_code) AS sc, segment_slug FROM segment_stores"
                ).fetchall():
                    sc = _text(sr["sc"]).upper()
                    slug = _text(sr["segment_slug"])
                    if sc and slug:
                        segments_map.setdefault(sc, [])
                        if slug not in segments_map[sc]:
                            segments_map[sc].append(slug)
            elif "store_code" in ss_cols and "segment_id" in ss_cols and "id" in seg_cols and "slug" in seg_cols:
                for sr in conn.execute(
                    "SELECT UPPER(ss.store_code) AS sc, s.slug FROM segment_stores ss "
                    "JOIN segments s ON s.id = ss.segment_id"
                ).fetchall():
                    sc = _text(sr["sc"]).upper()
                    slug = _text(sr["slug"])
                    if sc and slug:
                        segments_map.setdefault(sc, [])
                        if slug not in segments_map[sc]:
                            segments_map[sc].append(slug)

            uc_cols = _table_columns(conn, "user_cohorts")
            ucr_cols = _table_columns(conn, "user_cohort_records")
            if "id" in uc_cols and "cohort_id" in ucr_cols:
                et_sel = "uc.entity_type" if "entity_type" in uc_cols else "'' AS entity_type"
                sc_sel = "r.store_code" if "store_code" in ucr_cols else "'' AS store_code"
                rk_sel = "r.record_key" if "record_key" in ucr_cols else "'' AS record_key"
                for ur in conn.execute(
                    f"SELECT uc.id, {et_sel}, {sc_sel}, {rk_sel} "
                    "FROM user_cohort_records r JOIN user_cohorts uc ON uc.id = r.cohort_id"
                ).fetchall():
                    cid = _text(ur["id"])
                    if _infer_entity_type(ur["entity_type"], cid) != "store":
                        continue
                    sc = _text(ur["store_code"]).upper() or _text(ur["record_key"]).upper()
                    if sc and cid:
                        segments_map.setdefault(sc, [])
                        if cid not in segments_map[sc]:
                            segments_map[sc].append(cid)

        # 若 canonical_stores 为空（或无库）则回退/补齐自 store_directory.json
        if not stores_by_code and contacts_map:
            for sc, c_rec in contacts_map.items():
                stores_by_code[sc] = dict(c_rec)

        def _project_store(rec: dict[str, Any]) -> dict[str, Any]:
            sc = rec["code"]
            s_url = _store_url(segments_base, sc)
            s_urls = _store_urls(segments_base, sc)
            return {
                "entity_type": "store",
                "code": sc,
                "name": rec.get("name", ""),
                "full_name": rec.get("full_name", ""),
                "legacy_code": rec.get("legacy_code", ""),
                "legacy_name": rec.get("legacy_name", ""),
                "store_type": rec.get("store_type", ""),
                "store_func": rec.get("store_func", ""),
                "status": rec.get("status", "active"),
                "region": rec.get("region", ""),
                "province": rec.get("province", ""),
                "city": rec.get("city", ""),
                "district": rec.get("district", ""),
                "address": rec.get("address", ""),
                "email": rec.get("email", ""),
                "joined_at": rec.get("joined_at", ""),
                "supervisor_name": rec.get("supervisor_name", ""),
                "service_manager_names": list(rec.get("service_manager_names") or []),
                "feishu_ready": bool(rec.get("feishu_ready")),
                "tech_support": rec.get("tech_support", ""),
                "tech_director": rec.get("tech_director", ""),
                "tech_region": rec.get("tech_region", ""),
                "note": rec.get("note", ""),
                "retired_at": rec.get("retired_at", ""),
                "retired_reason": rec.get("retired_reason", ""),
                "aliases": list(aliases_map.get(sc, [])),
                "segments": list(segments_map.get(sc, [])),
                "vehicle_count": int(veh_counts.get(sc, 0)),
                "owner_count": int(owner_counts.get(sc, 0)),
                "vip_owner_count": int(vip_counts.get(sc, 0)),
                "group_count": int(group_counts.get(sc, 0)),
                "store_url": s_url,
                "store_urls": s_urls,
            }

        for sc, rec in stores_by_code.items():
            lc = _text(rec.get("legacy_code")).upper()
            if lc and lc not in legacy_to_code:
                legacy_to_code[lc] = sc

        if code_q:
            target_code = code_q if code_q in stores_by_code else legacy_to_code.get(code_q, "")
            if not target_code or target_code not in stores_by_code:
                return {
                    "ok": True,
                    "found": False,
                    "entity_type": "store",
                    "store_code": code_q,
                    "store_url": _store_url(segments_base, code_q),
                    "store_urls": _store_urls(segments_base, code_q),
                    "store": None,
                }
            proj = _project_store(stores_by_code[target_code])
            return {
                "ok": True,
                "found": True,
                "entity_type": "store",
                "store_code": proj["code"],
                "store_url": proj["store_url"],
                "store_urls": proj["store_urls"],
                "store": proj,
            }

        kw_cf = kw.casefold()
        matched: list[dict[str, Any]] = []
        for sc in sorted(stores_by_code.keys()):
            item = _project_store(stores_by_code[sc])
            if kw_cf:
                hay_parts = [
                    item["code"],
                    item["name"],
                    item["full_name"],
                    item["legacy_code"],
                    item["legacy_name"],
                    item["store_type"],
                    item["store_func"],
                    item["region"],
                    item["province"],
                    item["city"],
                    item["district"],
                    item["address"],
                    item["supervisor_name"],
                    item["tech_support"],
                    item["tech_region"],
                    *item["aliases"],
                    *item["segments"],
                ]
                if kw_cf not in " ".join(hay_parts).casefold():
                    continue
            matched.append(item)

        total = len(matched)
        page = matched[off : off + lim]
        return {
            "ok": True,
            "entity_type": "store",
            "items": page,
            "stores": page,
            "total": total,
            "limit": lim,
            "offset": off,
            "full_detail": bool(full_detail),
        }
    except sqlite3.Error:
        return {
            "ok": False,
            "entity_type": "store",
            "error": "查询门店档案失败",
            "store_url": "",
            "store_urls": {},
            "items": [],
            "total": 0,
        }
    finally:
        if conn is not None:
            conn.close()


def list_store_mappings(
    *,
    status: str = "",
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    groups_db_path: str | Path | None = None,
    groups_export_path: str | Path | None = None,
) -> dict[str, Any]:
    """只读查询「门店关联」映射记录（优先读 store_groups.sqlite3，其次回退 store_groups.json）。"""
    lim = _clamp_limit(limit, 50, 200)
    off = _clamp_offset(offset)
    st_filter = _text(status).lower()
    kw = _bounded(q).casefold()

    rows_list: list[dict[str, Any]] = []
    conn, _err = _connect_ro(groups_db_path)
    if conn is not None:
        try:
            cols = _table_columns(conn, "store_mappings")
            if cols:
                sel_cols = [
                    "raw_name" if "raw_name" in cols else "'' AS raw_name",
                    "raw_code" if "raw_code" in cols else "'' AS raw_code",
                    "target_code" if "target_code" in cols else "'' AS target_code",
                    "target_name" if "target_name" in cols else "'' AS target_name",
                    "region" if "region" in cols else "'' AS region",
                    "status" if "status" in cols else "'pending' AS status",
                    "note" if "note" in cols else "'' AS note",
                    "updated_at" if "updated_at" in cols else "'' AS updated_at",
                ]
                for r in conn.execute(f"SELECT {', '.join(sel_cols)} FROM store_mappings ORDER BY raw_name").fetchall():
                    rows_list.append({
                        "raw_name": mask_sensitive_text(_text(r["raw_name"])),
                        "raw_code": _text(r["raw_code"]),
                        "target_code": _text(r["target_code"]).upper(),
                        "target_name": mask_sensitive_text(_text(r["target_name"])),
                        "region": mask_sensitive_text(_text(r["region"])),
                        "status": _text(r["status"]) or "pending",
                        "note": mask_sensitive_text(_text(r["note"])),
                        "updated_at": _text(r["updated_at"]),
                    })
        except sqlite3.Error:
            rows_list = []
        finally:
            conn.close()

    if not rows_list:
        exp_raw = _text(groups_export_path) if groups_export_path is not None else _text(os.getenv("LANXIN_GROUPS_EXPORT_PATH"))
        if exp_raw:
            data, st, _ = read_json_path(Path(exp_raw).expanduser())
            if st is None and isinstance(data, dict) and isinstance(data.get("store_mappings"), dict):
                for rn, rec in sorted(data["store_mappings"].items()):
                    if not isinstance(rec, dict):
                        continue
                    rows_list.append({
                        "raw_name": mask_sensitive_text(_text(rn)),
                        "raw_code": _text(rec.get("raw_code")),
                        "target_code": _text(rec.get("target_code")).upper(),
                        "target_name": mask_sensitive_text(_text(rec.get("target_name"))),
                        "region": mask_sensitive_text(_text(rec.get("region"))),
                        "status": _text(rec.get("status")) or "pending",
                        "note": mask_sensitive_text(_text(rec.get("note"))),
                        "updated_at": _text(rec.get("updated_at")),
                    })

    filtered: list[dict[str, Any]] = []
    for item in rows_list:
        if st_filter and item["status"].lower() != st_filter:
            continue
        if kw:
            hay = f"{item['raw_name']} {item['raw_code']} {item['target_code']} {item['target_name']} {item['region']}".casefold()
            if kw not in hay:
                continue
        filtered.append(item)

    return {
        "ok": True,
        "total": len(filtered),
        "limit": lim,
        "offset": off,
        "items": filtered[off : off + lim],
    }
