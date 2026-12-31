"""VIP 保养提醒只读数据源（JSON 仅只读加载且拒绝符号链接；字段白名单输出）。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..masking import mask_person_name, mask_phone, mask_sensitive_text
from ..safe_io import read_json_path
from . import groups as groups_ds
from .stores import normalize_directory_region

MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000
_VIP_CUSTOMER_FIELDS = (
    "vin", "name", "customer_category", "vip_level", "vip_attrs", "series",
    "phone", "mobile", "mobile_phone", "contact_phone",
)
_VIP_PHONE_FIELDS = frozenset({"phone", "mobile", "mobile_phone", "contact_phone"})


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _bounded(value: Any, limit: int = MAX_QUERY_CHARS) -> str:
    return _text(value)[:limit]


def _resolve_dir(data_dir: str | Path | None = None) -> Path | None:
    raw = _text(data_dir) if data_dir is not None else _text(os.getenv("LANXIN_VIP_DATA_DIR"))
    if not raw:
        return None
    return Path(raw).expanduser()


def _read_json(path: Path) -> tuple[Any, str | None, str | None]:
    return read_json_path(path)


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


def _manifest_summary(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    crawl = data.get("crawl") if isinstance(data.get("crawl"), dict) else {}
    notify = data.get("notify") if isinstance(data.get("notify"), dict) else {}
    safe_keys = ("task_count", "vip_cache_count", "recipient_count", "matched",
                 "skipped_sent", "skipped_no_recipient", "to_send", "sent", "failed", "dry_run")
    out: dict[str, Any] = {
        "started_at": mask_sensitive_text(_text(data.get("started_at")))[:60],
        "finished_at": mask_sensitive_text(_text(data.get("finished_at")))[:60],
        "ok": bool(data.get("ok")),
        "crawl_status": mask_sensitive_text(_text(crawl.get("status")))[:60],
        "crawled_at": mask_sensitive_text(_text(crawl.get("crawledAt")))[:60],
    }
    for key in safe_keys:
        if key in notify:
            val = notify.get(key)
            if isinstance(val, (bool, int, float)) or val is None:
                out[key] = val
            else:
                out[key] = mask_sensitive_text(_text(val))[:60]
    return out


def get_status(data_dir: str | Path | None = None) -> dict[str, Any]:
    base = _resolve_dir(data_dir)
    if base is None:
        return {
            "ok": False,
            "error": "LANXIN_VIP_DATA_DIR 未配置",
            "synced_at": "",
            "vip_count": 0,
            "vip_cache_count": 0,
            "sent_task_count": 0,
            "sent_count": 0,
            "sent_tasks_count": 0,
            "last_sent_at": None,
            "store_count": 0,
            "stores_count": 0,
            "store_region_count": 0,
            "recipient_count": 0,
            "recipients_count": 0,
            "run_manifest": None,
            "missing_files": [],
            "errors": [],
        }
    missing_files: list[str] = []
    errors: list[str] = []

    vip_data, vip_missing, vip_err = _read_json(base / "vip_cache.json")
    if vip_missing == "missing":
        missing_files.append("vip_cache.json")
    elif vip_missing == "invalid":
        errors.append(f"vip_cache.json: {vip_err}")
    by_vin = vip_data.get("by_vin") if isinstance(vip_data, dict) and isinstance(vip_data.get("by_vin"), dict) else {}
    vip_synced_at = _text(vip_data.get("synced_at")) if isinstance(vip_data, dict) else ""

    tasks_data, tasks_missing, tasks_err = _read_json(base / "sent_tasks.json")
    if tasks_missing == "missing":
        missing_files.append("sent_tasks.json")
    elif tasks_missing == "invalid":
        errors.append(f"sent_tasks.json: {tasks_err}")
    tasks = tasks_data.get("tasks") if isinstance(tasks_data, dict) and isinstance(tasks_data.get("tasks"), dict) else {}
    sent_updated_at = _text(tasks_data.get("updated_at")) if isinstance(tasks_data, dict) else ""
    sent_times = [
        _text(task.get("sent_at")) for task in tasks.values()
        if isinstance(task, dict) and _text(task.get("sent_at"))
    ]
    last_sent_at = max(sent_times, default=None)

    dir_data, dir_missing, dir_err = _read_json(base / "store_directory.json")
    if dir_missing == "missing":
        missing_files.append("store_directory.json")
    elif dir_missing == "invalid":
        errors.append(f"store_directory.json: {dir_err}")
    stores = dir_data.get("stores") if isinstance(dir_data, dict) else (dir_data if isinstance(dir_data, list) else [])
    if not isinstance(stores, list):
        stores = []
    regions: set[str] = set()
    for store in stores:
        if isinstance(store, dict) and _text(store.get("region")):
            regions.add(normalize_directory_region(_text(store.get("region"))))
    if isinstance(dir_data, dict) and isinstance(dir_data.get("regions"), list):
        for region in dir_data.get("regions") or []:
            if _text(region):
                regions.add(normalize_directory_region(_text(region)))
    store_synced_at = _text(dir_data.get("synced_at")) if isinstance(dir_data, dict) else ""

    recipients_data, rec_missing, rec_err = _read_json(base / "recipients_list.json")
    if rec_missing == "missing":
        missing_files.append("recipients_list.json")
    elif rec_missing == "invalid":
        errors.append(f"recipients_list.json: {rec_err}")
    recipients = recipients_data.get("recipients") if isinstance(recipients_data, dict) else None
    if not isinstance(recipients, list):
        recipients = []
    recipients_synced_at = _text(recipients_data.get("synced_at")) if isinstance(recipients_data, dict) else ""

    manifest_data, manifest_missing, manifest_err = _read_json(base / "run_manifest.json")
    manifest_summary = None
    if manifest_missing == "invalid":
        errors.append(f"run_manifest.json: {manifest_err}")
    elif manifest_missing is None:
        manifest_summary = _manifest_summary(manifest_data)
        if manifest_summary is None:
            errors.append("run_manifest.json: invalid structure")

    return {
        "ok": not errors and not missing_files,
        "synced_at": vip_synced_at or store_synced_at or sent_updated_at,
        "vip_cache_synced_at": vip_synced_at,
        "vip_count": len(by_vin),
        "vip_cache_count": len(by_vin),
        "sent_task_count": len(tasks),
        "sent_count": len(tasks),
        "sent_tasks_count": len(tasks),
        "sent_updated_at": sent_updated_at,
        "last_sent_at": last_sent_at,
        "store_count": len(stores),
        "stores_count": len(stores),
        "store_region_count": len(regions),
        "store_directory_synced_at": store_synced_at,
        "recipient_count": len(recipients),
        "recipients_count": len(recipients),
        "recipients_synced_at": recipients_synced_at,
        "run_manifest": manifest_summary,
        "missing_files": sorted(missing_files),
        "errors": errors,
    }


def _project_customer(raw: dict[str, Any], vin_key: Any, full_detail: bool) -> dict[str, Any]:
    del full_detail
    item: dict[str, Any] = {}
    for field in _VIP_CUSTOMER_FIELDS:
        if field not in raw:
            continue
        val = raw.get(field)
        if field == "vin":
            if val not in (None, ""):
                item["vin"] = mask_sensitive_text(_text(val))
        elif field == "name":
            if val not in (None, ""):
                item["name"] = mask_person_name(_text(val), True)
        elif field in _VIP_PHONE_FIELDS:
            if val not in (None, ""):
                item[field] = mask_phone(val if isinstance(val, (str, int, float)) else str(val))
        elif isinstance(val, str):
            item[field] = mask_sensitive_text(val)[:200]
        elif isinstance(val, (int, float, bool)):
            item[field] = val
        elif val is None:
            item[field] = None
    if "vin" not in item:
        item["vin"] = mask_sensitive_text(_text(vin_key))
    return item


def query_customers(vip_level: str = "", series: str = "", customer_category: str = "",
                    q: str = "", limit: int = 50, offset: int = 0, full_detail: bool = False,
                    data_dir: str | Path | None = None,
                    groups_db_path: str | Path | None = None,
                    segments_base: str = "") -> dict[str, Any]:
    lim = _clamp_limit(limit, 50, 200)
    off = _offset(offset)
    base = {"limit": lim, "offset": off, "full_detail": bool(full_detail)}
    directory = _resolve_dir(data_dir)
    if directory is None:
        return _error("LANXIN_VIP_DATA_DIR 未配置", items=[], total=0, **base)
    data, missing, err = _read_json(directory / "vip_cache.json")
    if missing == "missing":
        return _error("vip_cache.json 不存在", items=[], total=0, **base)
    if missing == "invalid":
        return _error("vip_cache.json 无法解析", items=[], total=0, **base)
    by_vin = data.get("by_vin") if isinstance(data, dict) else None
    if not isinstance(by_vin, dict):
        return _error("vip_cache.json 缺少 by_vin", items=[], total=0, **base)

    level_cf = _bounded(vip_level, 60).casefold()
    series_cf = _bounded(series, 60).casefold()
    category_cf = _bounded(customer_category, 60).casefold()
    q_cf = _bounded(q).casefold()

    filtered: list[tuple[str, dict[str, Any]]] = []
    for vin_key, raw in by_vin.items():
        if not isinstance(raw, dict):
            continue
        item = _project_customer(raw, vin_key, bool(full_detail))
        if level_cf and _text(item.get("vip_level")).casefold() != level_cf:
            continue
        if series_cf and _text(item.get("series")).casefold() != series_cf:
            continue
        if category_cf and _text(item.get("customer_category")).casefold() != category_cf:
            continue
        if q_cf:
            # 只基于当前角色可见（已脱敏/投影）的字段匹配，避免原始 VIN/姓名搜索 oracle。
            haystack = " ".join(_text(item.get(k)) for k in (
                "vin", "name", "customer_category", "vip_level", "vip_attrs", "series"
            )).casefold()
            if q_cf not in haystack:
                continue
        raw_vin = _text(raw.get("vin") or vin_key).upper()
        filtered.append((raw_vin, item))
    filtered.sort(key=lambda pair: _text(pair[1].get("vin")))
    total = len(filtered)
    page_pairs = filtered[off:off + lim]
    seg_base = _text(segments_base).rstrip("/")
    owner_map = (
        groups_ds.lookup_owner_ids_by_vins([rv for rv, _ in page_pairs if rv], groups_db_path=groups_db_path)
        if seg_base
        else {}
    )
    page: list[dict[str, Any]] = []
    for raw_vin, item in page_pairs:
        oid = owner_map.get(raw_vin, "")
        item["entity_type"] = "vehicle"
        item["owner_url"] = f"{seg_base}/owners/{quote(oid, safe='')}" if (seg_base and oid) else ""
        item["vehicle_url"] = f"{seg_base}/vehicles/{quote(raw_vin, safe='')}" if (seg_base and raw_vin) else ""
        page.append(item)
    return {
        "ok": True,
        "items": page,
        "total": total,
        "limit": lim,
        "offset": off,
        "full_detail": bool(full_detail),
        "synced_at": _text(data.get("synced_at"))[:60] if isinstance(data, dict) else "",
    }


def list_recipients(region: str = "", role: str = "",
                    data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    directory = _resolve_dir(data_dir)
    if directory is None:
        return []
    data, missing, _ = _read_json(directory / "recipients_list.json")
    if missing is not None:
        return []
    raw_list = data.get("recipients") if isinstance(data, dict) else data
    if not isinstance(raw_list, list):
        return []
    region_cf = _bounded(region, 60).casefold()
    role_cf = _bounded(role, 60).casefold()
    out: list[dict[str, Any]] = []
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        regions = raw.get("regions")
        region_values = [str(r).casefold() for r in regions] if isinstance(regions, list) else []
        if _text(raw.get("region")):
            region_values.append(_text(raw.get("region")).casefold())
        if region_cf:
            def _norm_region(value: str) -> str:
                value = value.replace(" ", "")
                return value[:-1] if value.endswith("区") and len(value) > 1 else value
            target_region = _norm_region(region_cf)
            if not any(_norm_region(value) == target_region for value in region_values):
                continue
        if role_cf and _text(raw.get("role")).casefold() != role_cf:
            continue
        # 白名单输出，绝不返回 open_id / token / secret / 手机号等敏感字段
        item = {
            "id": _text(raw.get("id"))[:100],
            "name": mask_person_name(_text(raw.get("name")), True),
            "regions": [str(x)[:100] for x in raw.get("regions")] if isinstance(raw.get("regions"), list) else [],
            "levels": [str(x)[:100] for x in raw.get("levels")] if isinstance(raw.get("levels"), list) else [],
            "role": _text(raw.get("role"))[:100],
            "role_label": _text(raw.get("role_label"))[:100],
        }
        out.append(item)
    out.sort(key=lambda x: (_text(x.get("role")), _text(x.get("name")), _text(x.get("id"))))
    return out
