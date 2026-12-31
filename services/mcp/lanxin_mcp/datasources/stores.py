"""统一门店/督导只读查询。

优先级：兰芯联络人（LANXIN_CONTACTS_EXPORT_PATH / LANXIN_CONTACTS_DB_PATH）
→ reportdb.sqlite3 的 stores 表 → stores.sqlite3 → store_directory.json。
SQLite 一律 `mode=ro` URI 只读打开。
"""
from __future__ import annotations

from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from ..masking import mask_person_name, mask_phone, mask_sensitive_text
from ..safe_io import read_json_path, sqlite_ro_uri

_NORM_SPACE_RE = re.compile(r"\s+")
_TAIL_T_RE = re.compile(r"[（(]\s*[Tt]\s*[）)]$")
_TAIL_APPT_RE = re.compile(r"[（(][^）)]*预约[^）)]*[）)]$")


def _norm_store_name(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    text = _TAIL_T_RE.sub("", text).strip()
    text = _TAIL_APPT_RE.sub("", text).strip()
    return _NORM_SPACE_RE.sub("", text).casefold()
_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def norm_region(value: Any) -> str:
    """区域筛选归一：去空白、结尾一个「区」；华中旧别名统一归为「华中」。"""
    text = _NORM_SPACE_RE.sub("", str(value or ""))
    if text in _HUAZHONG_ALIASES:
        return "华中"
    if text.endswith("区") and len(text) > 1:
        text = text[:-1]
    if text in _HUAZHONG_ALIASES:
        return "华中"
    return text


def normalize_directory_region(value: Any) -> str:
    """目录 region 字段输出：旧华中别名写成「华中区」，其它值原样保留。"""
    text = _text(value)
    if _NORM_SPACE_RE.sub("", text) in _HUAZHONG_ALIASES:
        return "华中区"
    return text


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _open_ro(path: str | Path) -> sqlite3.Connection:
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


def _normalize_store(raw: dict[str, Any], *, source: str) -> dict[str, Any]:
    code = _text(raw.get("code"))
    name = _text(raw.get("name"))

    def pick(*keys: str) -> str:
        for key in keys:
            if key in raw and raw.get(key) not in (None, ""):
                return _text(raw.get(key))
        return ""

    supervisor_raw = raw.get("supervisor")
    supervisor = ""
    supervisor_phone = ""
    if isinstance(supervisor_raw, dict):
        supervisor = _text(supervisor_raw.get("name"))
        supervisor_phone = _text(supervisor_raw.get("phone"))
    elif supervisor_raw:
        supervisor = _text(supervisor_raw)
    supervisor_phone = _text(raw.get("supervisor_phone")) or supervisor_phone

    active_value = raw.get("active")
    if active_value is None:
        status = _text(raw.get("status"))
        active = status.lower() in ("", "active", "enabled", "1", "true") if status else True
    else:
        try:
            active = bool(int(active_value))
        except (TypeError, ValueError):
            active = bool(active_value)

    region = pick("region", "as_region", "bitable_region") or _text(raw.get("as_region_suggest"))
    if source == "store_directory":
        region = normalize_directory_region(region)
    return {
        "code": code,
        "name": name,
        "region": region,
        "province": pick("province"),
        "city": pick("city"),
        "district": pick("district"),
        "supervisor": mask_person_name(supervisor, True) if supervisor else "",
        "supervisor_phone": mask_phone(supervisor_phone) if supervisor_phone else "",
        "active": active,
        "source": _text(raw.get("source")) or source,
    }


def _load_groups_index(groups_export_path: str | None = None) -> dict[str, Any]:
    """可选只读加载「门店与用户分群（lanxin-groups）」导出快照，提供门店分群、别名与门店关联实时映射。"""
    raw_path = _text(groups_export_path) if groups_export_path is not None else _text(os.getenv("LANXIN_GROUPS_EXPORT_PATH"))
    if not raw_path:
        return {"by_code": {}, "segments": [], "alias_to_code": {}, "norm_alias_to_code": {}}
    data, status, _detail = read_json_path(Path(raw_path))
    if status is not None or not isinstance(data, dict):
        return {"by_code": {}, "segments": [], "alias_to_code": {}, "norm_alias_to_code": {}}
    by_code: dict[str, dict[str, Any]] = {}
    alias_to_code: dict[str, str] = {}
    norm_alias_to_code: dict[str, str] = {}
    for item in data.get("stores") or []:
        if not isinstance(item, dict):
            continue
        code = _text(item.get("code"))
        if not code:
            continue
        name = _text(item.get("name"))
        aliases = [a.strip() for a in (item.get("aliases") or []) if isinstance(a, str) and a.strip()]
        segments = [s.strip() for s in (item.get("segments") or []) if isinstance(s, str) and s.strip()]
        by_code[code.casefold()] = {"aliases": list(aliases), "segments": segments}
        if name:
            n_name = _norm_store_name(name)
            if n_name:
                norm_alias_to_code.setdefault(n_name, code)
        for alias in aliases:
            alias_to_code.setdefault(alias.casefold(), code)
            n_al = _norm_store_name(alias)
            if n_al:
                norm_alias_to_code.setdefault(n_al, code)
    mappings = data.get("store_mappings")
    if isinstance(mappings, dict):
        for raw_name, rec in mappings.items():
            if not isinstance(rec, dict) or rec.get("status") != "mapped":
                continue
            tc = _text(rec.get("target_code"))
            if not tc:
                continue
            rn = _text(raw_name)
            if rn:
                alias_to_code.setdefault(rn.casefold(), tc)
                n_rn = _norm_store_name(rn)
                if n_rn:
                    norm_alias_to_code.setdefault(n_rn, tc)
                meta = by_code.setdefault(tc.casefold(), {"aliases": [], "segments": []})
                if rn not in meta["aliases"]:
                    meta["aliases"].append(rn)
            rc = _text(rec.get("raw_code"))
            if rc:
                alias_to_code.setdefault(rc.casefold(), tc)
                meta = by_code.setdefault(tc.casefold(), {"aliases": [], "segments": []})
                if rc not in meta["aliases"]:
                    meta["aliases"].append(rc)
    segments_meta = [
        {
            "slug": _text(seg.get("slug")),
            "name": _text(seg.get("name")),
            "category": _text(seg.get("category")),
            "store_count": int(seg.get("store_count") or 0),
        }
        for seg in (data.get("segments") or [])
        if isinstance(seg, dict) and _text(seg.get("slug"))
    ]
    return {
        "by_code": by_code,
        "segments": segments_meta,
        "alias_to_code": alias_to_code,
        "norm_alias_to_code": norm_alias_to_code,
    }


def _filter_stores(rows: list[dict[str, Any]], *, region: str = "", province: str = "",
                   supervisor: str = "", segment: str = "", q: str = "", active_only: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    region_norm = norm_region(_text(region)[:100])
    province_cf = _text(province)[:100].casefold()
    supervisor_cf = _text(supervisor)[:100].casefold()
    segment_cf = _text(segment)[:100].casefold()
    q_cf = _text(q)[:100].casefold()
    for row in rows:
        if active_only and not row.get("active", True):
            continue
        if region_norm and norm_region(row.get("region")) != region_norm:
            continue
        if province_cf and _text(row.get("province")).casefold() != province_cf:
            continue
        if supervisor_cf and _text(row.get("supervisor")).casefold() != supervisor_cf:
            continue
        if segment_cf:
            segs = [str(s).casefold() for s in (row.get("segments") or [])]
            if segment_cf not in segs:
                continue
        if q_cf:
            haystack = " ".join(
                [_text(row.get(k)) for k in ("code", "name", "region", "province", "city", "district", "supervisor")]
                + [str(a) for a in (row.get("aliases") or [])]
            ).casefold()
            if q_cf not in haystack:
                continue
        out.append(row)
    out.sort(key=lambda r: (r.get("region") or "", r.get("code") or "", r.get("name") or ""))
    return out


def _query_reportdb_rows(path: str | Path) -> list[dict[str, Any]] | None:
    """返回 reportdb.sqlite3 的规范化门店行；文件/表不存在或读取失败返回 None。"""
    raw_path = _text(path)
    if not raw_path or not os.path.isfile(raw_path):
        return None
    try:
        conn = _open_ro(raw_path)
    except (sqlite3.Error, OSError):
        return None
    try:
        if not _table_exists(conn, "stores"):
            return None
        cols = _columns(conn, "stores")
        try:
            rows = conn.execute("SELECT * FROM stores").fetchall()
        except sqlite3.Error:
            return None
        out = []
        for r in rows:
            raw = {key: r[key] for key in r.keys()}
            row = _normalize_store(raw, source="reportdb")
            # reportdb 门店表若缺少 supervisor 列，填默认空
            if "supervisor" not in cols:
                row["supervisor"] = ""
            out.append(row)
        return out
    finally:
        conn.close()


def _query_sqlite_store_rows(path: str | Path) -> list[dict[str, Any]] | None:
    raw_path = _text(path)
    if not raw_path or not os.path.isfile(raw_path):
        return None
    try:
        conn = _open_ro(raw_path)
    except (sqlite3.Error, OSError):
        return None
    try:
        table = "stores" if _table_exists(conn, "stores") else ("store" if _table_exists(conn, "store") else "")
        if not table:
            return None
        try:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        except sqlite3.Error:
            return None
        contact_names: dict[str, dict[str, str]] = {}
        contact_table = "store_contacts" if _table_exists(conn, "store_contacts") else ("store_contact" if _table_exists(conn, "store_contact") else "")
        if contact_table:
            try:
                contacts = conn.execute(
                    f"SELECT store_code, role, name, phone FROM {contact_table} ORDER BY id"
                ).fetchall()
                for c in contacts:
                    role = _text(c["role"]).lower()
                    if role not in ("supervisor", "督导", "manager", "service_manager"):
                        continue
                    code = _text(c["store_code"]).casefold()
                    if code and code not in contact_names and _text(c["name"]):
                        contact_names[code] = {
                            "name": _text(c["name"]),
                            "phone": _text(c["phone"]) if "phone" in c.keys() else "",
                        }
            except sqlite3.Error:
                pass
        out = []
        for r in rows:
            raw = {key: r[key] for key in r.keys()}
            row = _normalize_store(raw, source="stores_sqlite")
            if not row.get("supervisor"):
                contact = contact_names.get(row["code"].casefold())
                if contact:
                    row["supervisor"] = contact.get("name", "")
                    if contact.get("phone"):
                        row["supervisor_phone"] = mask_phone(contact["phone"])
            out.append(row)
        return out
    finally:
        conn.close()


def _directory_candidates(vip_data_dir: str = "", nss_data_dir: str = "", reportdb_path: str = "") -> list[Path]:
    candidates: list[Path] = []
    vip_raw = _text(vip_data_dir) or _text(os.getenv("LANXIN_VIP_DATA_DIR"))
    nss_raw = _text(nss_data_dir) or _text(os.getenv("LANXIN_NSS_DATA_DIR"))
    # 只允许显式配置的数据目录；不再隐式读取 reportdb 上级目录。
    if vip_raw:
        candidates.append(Path(vip_raw) / "store_directory.json")
    if nss_raw:
        candidates.append(Path(nss_raw) / "store_directory.json")
    # 去重保序
    seen: set[str] = set()
    out: list[Path] = []
    for c in candidates:
        key = str(c)
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def _query_directory_rows(path: Path) -> list[dict[str, Any]] | None:
    data, status, _detail = read_json_path(path)
    if status is not None:
        return None
    items = data.get("stores") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return None
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row = _normalize_store(item, source="store_directory")
        row["region"] = normalize_directory_region(row.get("region"))
        out.append(row)
    return out


def query_stores(*, region: str = "", province: str = "", supervisor: str = "", segment: str = "", q: str = "",
                 active_only: bool = True, reportdb_path: str | None = None,
                 stores_db_path: str | None = None, vip_data_dir: str | None = None,
                 nss_data_dir: str | None = None, contacts_export_path: str | None = None,
                 contacts_db_path: str | None = None, groups_export_path: str | None = None) -> dict[str, Any]:
    """统一门店查询，返回 {ok, items, source, total, available_segments}（缺失数据源返回空列表而非异常）。"""
    cexp = _text(contacts_export_path) if contacts_export_path is not None else _text(os.getenv("LANXIN_CONTACTS_EXPORT_PATH"))
    cdb = _text(contacts_db_path) if contacts_db_path is not None else _text(os.getenv("LANXIN_CONTACTS_DB_PATH"))
    rdb = _text(reportdb_path) if reportdb_path is not None else _text(os.getenv("LANXIN_REPORTDB_PATH"))
    sdb = _text(stores_db_path) if stores_db_path is not None else _text(os.getenv("LANXIN_STORES_DB_PATH"))
    vip = _text(vip_data_dir) if vip_data_dir is not None else _text(os.getenv("LANXIN_VIP_DATA_DIR"))
    nss = _text(nss_data_dir) if nss_data_dir is not None else _text(os.getenv("LANXIN_NSS_DATA_DIR"))

    rows: list[dict[str, Any]] | None = None
    source = "none"
    if cexp:
        rows = _query_directory_rows(Path(cexp))
        if rows is not None:
            source = "contacts"
    if rows is None and cdb:
        rows = _query_sqlite_store_rows(cdb)
        if rows is not None:
            source = "contacts_sqlite"
    if rows is None and rdb:
        rows = _query_reportdb_rows(rdb)
        if rows is not None:
            source = "reportdb"
    if rows is None and sdb:
        rows = _query_sqlite_store_rows(sdb)
        if rows is not None:
            source = "stores_sqlite"
    if rows is None:
        for candidate in _directory_candidates(vip, nss, rdb):
            rows = _query_directory_rows(candidate)
            if rows is not None:
                source = "store_directory"
                break
    if rows is None:
        rows = []

    groups_idx = _load_groups_index(groups_export_path)
    if groups_idx["by_code"]:
        enriched: list[dict[str, Any]] = []
        for r in rows:
            g_meta = groups_idx["by_code"].get(_text(r.get("code")).casefold())
            if g_meta:
                enriched.append({**r, "segments": g_meta["segments"], "aliases": g_meta["aliases"]})
            else:
                enriched.append(r)
        rows = enriched

    filtered = _filter_stores(rows, region=region, province=province, supervisor=supervisor,
                              segment=segment, q=q, active_only=active_only)
    result: dict[str, Any] = {"ok": True, "items": filtered, "stores": filtered, "total": len(filtered), "source": source}
    if groups_idx["segments"]:
        result["available_segments"] = groups_idx["segments"]
    return result


def list_stores(region: str = "", province: str = "", supervisor: str = "", segment: str = "", q: str = "",
                active_only: bool = True, **kwargs: Any) -> list[dict[str, Any]]:
    return query_stores(region=region, province=province, supervisor=supervisor, segment=segment, q=q,
                        active_only=active_only, **kwargs)["items"]


def get_store(code_or_name: str, **kwargs: Any) -> dict[str, Any] | None:
    target = _text(code_or_name)
    if not target:
        return None
    rows = query_stores(active_only=False, **kwargs)["items"]
    target_cf = target.casefold()
    target_norm = _norm_store_name(target)
    for row in rows:
        if (
            _text(row.get("code")).casefold() == target_cf
            or _text(row.get("name")).casefold() == target_cf
            or (target_norm and _norm_store_name(row.get("name")) == target_norm)
        ):
            return row
    # 兼容通过门店关联快照（store_groups.json）的原始门店名 / 规范化别名 / 旧店编码实时映射到标准门店
    groups_idx = _load_groups_index(kwargs.get("groups_export_path"))
    mapped_code = groups_idx["alias_to_code"].get(target_cf) or (
        groups_idx["norm_alias_to_code"].get(target_norm) if target_norm else None
    )
    if mapped_code:
        mc_cf = mapped_code.casefold()
        for row in rows:
            if _text(row.get("code")).casefold() == mc_cf:
                return row
    # 兼容按名称/编码片段查找：仅唯一命中时返回，避免歧义
    partial = [r for r in rows if target_cf in _text(r.get("code")).casefold() or target_cf in _text(r.get("name")).casefold()]
    if len(partial) == 1:
        return partial[0]
    return None


def list_supervisors(**kwargs: Any) -> list[dict[str, Any]]:
    rows = query_stores(active_only=True, **kwargs)["items"]
    grouped: dict[str, dict[str, Any]] = defaultdict(lambda: {"name": "", "store_count": 0, "regions": set(), "stores": [], "phone": ""})
    for row in rows:
        name = _text(row.get("supervisor"))
        if not name:
            continue
        key = name.casefold()
        entry = grouped[key]
        entry["name"] = name
        entry["store_count"] += 1
        if row.get("region"):
            entry["regions"].add(row["region"])
        entry["stores"].append({"code": row.get("code", ""), "name": row.get("name", ""), "region": row.get("region", "")})
        if not entry["phone"] and row.get("supervisor_phone"):
            entry["phone"] = row["supervisor_phone"]
    out = []
    for item in grouped.values():
        out.append({
            "name": item["name"],
            "store_count": item["store_count"],
            "regions": sorted(item["regions"]),
            "stores": item["stores"],
            "phone": item["phone"],
        })
    out.sort(key=lambda x: x["name"])
    return out
