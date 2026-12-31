"""NSS 问卷提醒只读数据源（JSON 仅只读加载且拒绝符号链接；周报只列目录，不读取内容）。"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import os
from pathlib import Path
import re
from typing import Any

from ..masking import mask_person_name, mask_phone, mask_sensitive_text
from .stores import normalize_directory_region
from ..safe_io import (
    list_regular_files_nofollow,
    open_dir_nofollow,
    open_subdir_nofollow,
    read_json_path,
)

try:
    from zoneinfo import ZoneInfo
    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    SHANGHAI_TZ = timezone(timedelta(hours=8))

MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000
_VIN_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{17}(?![A-Za-z0-9])")
_NSS_LOG_FIELDS = (
    "key", "vin", "due_date", "sent_at", "store", "store_name", "store_code",
    "delivery_store", "dealer", "recipients",
)
_RECIPIENT_PHONE_FIELDS = ("phone", "mobile", "phone_number", "mobile_phone", "tel")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _bounded(value: Any, limit: int = MAX_QUERY_CHARS) -> str:
    return _text(value)[:limit]


def _resolve_dir(data_dir: str | Path | None = None) -> Path | None:
    raw = _text(data_dir) if data_dir is not None else _text(os.getenv("LANXIN_NSS_DATA_DIR"))
    if not raw:
        return None
    return Path(raw).expanduser()


VEHICLES_MAX_BYTES = 128 * 1024 * 1024


def _read_json(path: Path, *, max_bytes: int | None = None) -> tuple[Any, str | None, str | None]:
    """-> (data, missing_or_invalid, error_detail)"""
    if max_bytes is None:
        return read_json_path(path)
    return read_json_path(path, max_bytes=max_bytes)


def _items(data: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(data, dict):
        raw = data.get(key)
    elif isinstance(data, list):
        raw = data
    else:
        raw = []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _clamp_limit(value: Any, default: int = 50, maximum: int = 200) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    if num < 1:
        num = 1
    return min(num, maximum)


def _offset(value: Any, maximum: int = MAX_OFFSET) -> int:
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


def _load_stores(data_dir: Path | None) -> tuple[list[dict[str, Any]], str, list[str], list[str]]:
    if data_dir is None:
        return [], "", ["LANXIN_NSS_DATA_DIR 未配置"], []
    data, missing, err = _read_json(data_dir / "stores.json")
    missing_files = [f"stores.json:{missing}"] if missing == "missing" else []
    errors = [f"stores.json: {err}"] if missing == "invalid" else []
    stores = _items(data, "stores")
    synced = _text(data.get("synced_at")) if isinstance(data, dict) else ""
    return stores, synced, missing_files, errors


def get_status(data_dir: str | Path | None = None) -> dict[str, Any]:
    base = _resolve_dir(data_dir)
    missing_files: list[str] = []
    errors: list[str] = []
    if base is None:
        return {
            "ok": False,
            "error": "LANXIN_NSS_DATA_DIR 未配置",
            "synced_at": "",
            "store_count": 0,
            "stores_count": 0,
            "supervisor_count": 0,
            "supervisors_count": 0,
            "supervisor_region_count": 0,
            "region_count": 0,
            "sent_total": 0,
            "sent_count": 0,
            "last_sent_at": None,
            "latest_sent_at": None,
            "vehicles_count": None,
            "pending_count": None,
            "pending_reminder_count": None,
            "unmatched_count": None,
            "unmatched_store_count": None,
            "weekly_report_state": None,
            "missing_files": [],
            "errors": [],
        }

    stores_data, store_missing, store_err = _read_json(base / "stores.json")
    if store_missing == "missing":
        missing_files.append("stores.json")
    elif store_missing == "invalid":
        errors.append(f"stores.json: {store_err}")
    stores = _items(stores_data, "stores")
    store_synced_at = _text(stores_data.get("synced_at")) if isinstance(stores_data, dict) else ""

    sup_data, sup_missing, sup_err = _read_json(base / "supervisors.json")
    if sup_missing == "missing":
        missing_files.append("supervisors.json")
    elif sup_missing == "invalid":
        errors.append(f"supervisors.json: {sup_err}")
    supervisors = _items(sup_data, "supervisors")
    sup_synced_at = _text(sup_data.get("synced_at")) if isinstance(sup_data, dict) else ""
    sup_regions: set[str] = set()
    for sup in supervisors:
        region = _text(sup.get("region"))
        if region:
            sup_regions.add(normalize_directory_region(region))
        for reg in sup.get("regions") or []:
            if _text(reg):
                sup_regions.add(normalize_directory_region(_text(reg)))

    sent_data, sent_missing, sent_err = _read_json(base / "sent_log.json")
    if sent_missing == "missing":
        missing_files.append("sent_log.json")
    elif sent_missing == "invalid":
        errors.append(f"sent_log.json: {sent_err}")
    sent_items = _items(sent_data, "items")
    sent_total = len(sent_items)
    last_sent_at = max((_text(i.get("sent_at")) for i in sent_items if _text(i.get("sent_at"))), default=None)
    sent_updated_at = _text(sent_data.get("updated_at")) if isinstance(sent_data, dict) else ""

    # 已发送键/VIN，用于待提醒统计
    sent_keys: set[str] = set()
    sent_vins: set[str] = set()
    for item in sent_items:
        key = _text(item.get("key"))
        if key:
            sent_keys.add(key)
            sent_keys.add(key.upper())
        vin = _text(item.get("vin")).upper()
        if vin:
            sent_vins.add(vin)

    vehicles_count: int | None = None
    pending_count: int | None = None
    unmatched_count: int | None = None
    vehicles_data, veh_missing, veh_err = _read_json(base / "vehicles.json", max_bytes=VEHICLES_MAX_BYTES)
    if veh_missing == "invalid":
        errors.append(f"vehicles.json: {veh_err}")
    if veh_missing != "missing":
        vehicles = _items(vehicles_data, "vehicles")
        vehicles_count = len(vehicles)
        store_codes: set[str] = set()
        store_names: set[str] = set()
        for store in stores:
            code = _text(store.get("code")).upper()
            if code:
                store_codes.add(code)
            for alias in [store.get("name"), *(store.get("aliases") or [])]:
                name = _text(alias).casefold()
                if name:
                    store_names.add(name)
        pending = 0
        unmatched = 0
        has_store_directory = bool(store_codes or store_names)
        for vehicle in vehicles:
            vin = _text(vehicle.get("vin")).upper()
            due = _text(vehicle.get("due_date"))
            key_lower = f"{vin}:{due}"
            key_upper = f"{vin.upper()}:{due}".upper()
            if vin and (key_lower in sent_keys or key_upper in sent_keys or vin in sent_vins):
                pass
            else:
                pending += 1
            if has_store_directory:
                code = _text(vehicle.get("store_code")).upper()
                store_name = _text(vehicle.get("store") or vehicle.get("store_name")).casefold()
                matched = (bool(code) and code in store_codes) or (bool(store_name) and store_name in store_names)
                if not matched:
                    unmatched += 1
        pending_count = pending
        unmatched_count = unmatched

    weekly_state_summary: dict[str, Any] | None = None
    state_data, state_missing, state_err = _read_json(base / "weekly_report_state.json")
    if state_missing == "invalid":
        errors.append(f"weekly_report_state.json: {state_err}")
    elif state_missing is None:
        if isinstance(state_data, dict):
            status_counts: dict[str, int] = {}
            for entry in state_data.values():
                status = _text(entry.get("status")) if isinstance(entry, dict) else ""
                if status:
                    status_counts[status] = status_counts.get(status, 0) + 1
            weeks = sorted(str(k) for k in state_data.keys())
            weekly_state_summary = {
                "weeks": len(state_data),
                "latest_week": weeks[-1] if weeks else None,
                "statuses": status_counts,
            }
        else:
            errors.append("weekly_report_state.json: invalid structure")

    synced_at = store_synced_at or sup_synced_at or sent_updated_at
    return {
        "ok": not errors and not missing_files,
        "synced_at": synced_at,
        "store_synced_at": store_synced_at,
        "supervisors_synced_at": sup_synced_at,
        "sent_updated_at": sent_updated_at,
        "store_count": len(stores),
        "stores_count": len(stores),
        "supervisor_count": len(supervisors),
        "supervisors_count": len(supervisors),
        "supervisor_region_count": len(sup_regions),
        "region_count": len(sup_regions),
        "sent_total": sent_total,
        "sent_count": sent_total,
        "last_sent_at": last_sent_at,
        "latest_sent_at": last_sent_at,
        "vehicles_count": vehicles_count,
        "pending_count": pending_count,
        "pending_reminder_count": pending_count,
        "unmatched_count": unmatched_count,
        "unmatched_store_count": unmatched_count,
        "weekly_report_state": weekly_state_summary,
        "missing_files": sorted(missing_files),
        "errors": errors,
    }


def _mask_recipients(recipients: Any, full_detail: bool = False) -> list[Any]:
    """按白名单重建收件人列表：去掉 open_id/未知字段，真实姓名原样保留，手机号与 18 位身份证号一律脱敏。"""
    del full_detail
    if not isinstance(recipients, list):
        return []
    out: list[Any] = []
    for rec in recipients:
        if isinstance(rec, dict):
            item: dict[str, Any] = {}
            if "name" in rec:
                raw_name = rec.get("name")
                if isinstance(raw_name, (dict, list)):
                    item["name"] = "***"
                elif raw_name not in (None, ""):
                    item["name"] = mask_person_name(_text(raw_name), True)
            for pk in _RECIPIENT_PHONE_FIELDS:
                if pk in rec and rec.get(pk) not in (None, ""):
                    val = rec.get(pk)
                    item[pk] = mask_phone(val if isinstance(val, (str, int, float)) else str(val))
            if "role" in rec and rec.get("role") not in (None, ""):
                role = rec.get("role")
                item["role"] = _text(role)[:40] if isinstance(role, (str, int, float)) else ""
            out.append(item)
        elif isinstance(rec, str):
            text = rec.strip()
            if not text:
                continue
            if mask_phone(text) != text:
                out.append(mask_phone(text))
            else:
                out.append(mask_person_name(text, True)[:100])
        elif isinstance(rec, bool) or rec is None:
            continue
        elif isinstance(rec, (int, float)):
            text = str(rec)
            out.append(mask_phone(text) if mask_phone(text) != text else text[:100])
    return out


def _mask_composite_key(key: Any, original_vin: str, full_detail: bool) -> Any:
    del original_vin, full_detail
    if not isinstance(key, str):
        return ""
    return mask_sensitive_text(key)


def _sanitize_log_item(raw: dict[str, Any], full_detail: bool) -> dict[str, Any]:
    original_vin = _text(raw.get("vin"))
    item: dict[str, Any] = {}
    if "key" in raw and raw.get("key") not in (None, ""):
        item["key"] = _mask_composite_key(raw.get("key"), original_vin, full_detail)
    if "vin" in raw:
        item["vin"] = mask_sensitive_text(_text(raw.get("vin")))
    for field in _NSS_LOG_FIELDS:
        if field in ("key", "vin", "recipients"):
            continue
        if field in raw and raw.get(field) not in (None, ""):
            val = raw.get(field)
            if isinstance(val, str):
                item[field] = mask_sensitive_text(val)[:200]
            elif isinstance(val, (int, float, bool)):
                item[field] = val
    if "recipients" in raw:
        item["recipients"] = _mask_recipients(raw.get("recipients"), full_detail)
    return item


def query_sent_log(store: str = "", vin: str = "", date_from: str = "", date_to: str = "",
                   limit: int = 50, offset: int = 0, full_detail: bool = False,
                   data_dir: str | Path | None = None,
                   groups_db_path: str | Path | None = None,
                   segments_base: str = "") -> dict[str, Any]:
    lim = _clamp_limit(limit, 50, 200)
    off = _offset(offset)
    base = {"limit": lim, "offset": off, "full_detail": bool(full_detail)}
    directory = _resolve_dir(data_dir)
    if directory is None:
        return _error("LANXIN_NSS_DATA_DIR 未配置", items=[], total=0, **base)
    data, missing, err = _read_json(directory / "sent_log.json")
    if missing == "missing":
        return _error("sent_log.json 不存在", items=[], total=0, **base)
    if missing == "invalid":
        return _error("sent_log.json 无法解析", items=[], total=0, **base)
    items_all = _items(data, "items")

    store_text = _bounded(store)
    vin_query = _bounded(vin)
    date_from_text = _bounded(date_from, 40)
    date_to_text = _bounded(date_to, 40)

    vehicle_stores: dict[str, str] = {}
    if store_text:
        veh_data, veh_missing, _ = _read_json(directory / "vehicles.json", max_bytes=VEHICLES_MAX_BYTES)
        if veh_missing is None:
            for veh in _items(veh_data, "vehicles"):
                vin_key = _text(veh.get("vin")).upper()
                if vin_key:
                    vehicle_stores[vin_key] = _text(veh.get("store") or veh.get("store_name"))

    store_cf = store_text.casefold()
    vin_q = vin_query.upper()
    filtered: list[dict[str, Any]] = []
    for raw in items_all:
        item = dict(raw)
        raw_vin = _text(item.get("vin"))
        if vin_q:
            if vin_q not in raw_vin.upper():
                continue
        sent_date = _text(item.get("sent_at"))[:10]
        if date_from_text and sent_date < date_from_text:
            continue
        if date_to_text and sent_date > date_to_text:
            continue
        if store_cf:
            item_store = _text(
                item.get("store") or item.get("store_name") or item.get("store_code")
                or item.get("delivery_store") or item.get("dealer")
            )
            if not item_store:
                item_store = vehicle_stores.get(raw_vin.upper(), "")
            if store_cf not in item_store.casefold():
                continue
        filtered.append(item)

    filtered.sort(key=lambda x: _text(x.get("sent_at")), reverse=True)
    total = len(filtered)
    page = filtered[off:off + lim]
    seg_base = _text(segments_base).rstrip("/")
    from urllib.parse import quote
    from . import groups as groups_ds

    owner_map = (
        groups_ds.lookup_owner_ids_by_vins(
            [_text(raw.get("vin")).upper() for raw in page if _text(raw.get("vin"))],
            groups_db_path=groups_db_path,
        )
        if seg_base
        else {}
    )
    out = []
    for raw in page:
        sanitized = _sanitize_log_item(raw, bool(full_detail))
        raw_vin = _text(raw.get("vin")).upper()
        oid = owner_map.get(raw_vin, "")
        sanitized["entity_type"] = "vehicle"
        sanitized["owner_url"] = f"{seg_base}/owners/{quote(oid, safe='')}" if (seg_base and oid) else ""
        sanitized["vehicle_url"] = f"{seg_base}/vehicles/{quote(raw_vin, safe='')}" if (seg_base and raw_vin) else ""
        out.append(sanitized)
    return {"ok": True, "items": out, "total": total, "limit": lim, "offset": off,
            "full_detail": bool(full_detail),
            "updated_at": _text(data.get("updated_at"))[:60] if isinstance(data, dict) else ""}


def list_weekly_reports(limit: int = 30, data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    lim = _clamp_limit(limit, 30, 200)
    directory = _resolve_dir(data_dir)
    if directory is None:
        return []
    try:
        base_fd = open_dir_nofollow(directory)
    except OSError:
        return []
    try:
        reports_fd = open_subdir_nofollow(base_fd, "weekly_reports")
    finally:
        os.close(base_fd)
    if reports_fd is None:
        return []
    try:
        files = list_regular_files_nofollow(reports_fd, suffix="_weekly.xlsx")
    finally:
        os.close(reports_fd)
    files.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for name, st in files:
        week_start = name[:10]
        mtime = datetime.fromtimestamp(st.st_mtime, SHANGHAI_TZ).isoformat(timespec="seconds")
        out.append({
            "name": name,
            "filename": name,
            "week_start": week_start,
            "size_kb": round(st.st_size / 1024, 1),
            "mtime": mtime,
            "mtime_ts": round(st.st_mtime, 3),
        })
        if len(out) >= lim:
            break
    return out
