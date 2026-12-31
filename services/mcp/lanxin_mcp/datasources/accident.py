"""事故车提醒（accident）只读数据源（安全只读 JSON，支持门店行级隔离与敏感信息脱敏）。"""
from __future__ import annotations

from collections import defaultdict
import os
from pathlib import Path
from typing import Any

from ..masking import mask_person_name, mask_phone, mask_sensitive_text
from ..safe_io import list_regular_files_nofollow, open_dir_nofollow, open_subdir_nofollow, read_json_path

MAX_QUERY_CHARS = 100
MAX_OFFSET = 10000
DEFAULT_OVERDUE_THRESHOLD = 7


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _clamp(value: Any, default: int = 50, maximum: int = 200) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        num = default
    return max(1, min(num, maximum))


def _offset(value: Any) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(num, MAX_OFFSET))


def _resolve_dir(data_dir: str | Path | None = None) -> Path | None:
    raw = _text(data_dir) if data_dir is not None else _text(os.getenv("LANXIN_ACCIDENT_DATA_DIR"))
    if not raw:
        return None
    return Path(raw).expanduser()


def _find_latest_snapshot_path(base: Path) -> Path | None:
    try:
        base_fd = open_dir_nofollow(base)
    except OSError:
        return None
    try:
        sub_fd = open_subdir_nofollow(base_fd, "repair_orders")
        if sub_fd is not None:
            try:
                files = list_regular_files_nofollow(sub_fd, suffix=".json")
                names = sorted((n for n, _ in files if n.startswith("repair_orders_")), reverse=True)
                if names:
                    return base / "repair_orders" / names[0]
            finally:
                os.close(sub_fd)
        files = list_regular_files_nofollow(base_fd, suffix=".json")
        names = sorted((n for n, _ in files if n.startswith("repair_orders_")), reverse=True)
        if names:
            return base / names[0]
    finally:
        os.close(base_fd)
    return None


def _matches_store_scope(
    rec: dict[str, Any],
    allowed_codes: set[str],
    allowed_names: set[str],
) -> bool:
    sc = _text(rec.get("store_code")).upper()
    sn = _text(rec.get("store_name")).casefold()
    if sc and sc in allowed_codes:
        return True
    if sn and sn in allowed_names:
        return True
    return False


def _load_snapshot_records(
    data_dir: str | Path | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str]:
    base = _resolve_dir(data_dir)
    if base is None:
        return None, [], "LANXIN_ACCIDENT_DATA_DIR 未配置"
    snap_path = _find_latest_snapshot_path(base)
    if snap_path is None:
        return None, [], "未找到事故车工单快照文件"
    data, status, detail = read_json_path(snap_path, max_bytes=64 * 1024 * 1024)
    if status is not None or not isinstance(data, dict):
        return None, [], f"事故车快照读取失败（{detail or status}）"
    raw_records = data.get("records")
    records = [r for r in raw_records if isinstance(r, dict)] if isinstance(raw_records, list) else []
    active = [
        r for r in records
        if not r.get("is_qc_completed")
        and _text(r.get("current_stage")) != "已作废"
        and _text(r.get("_store_group_status")) != "non_store"
    ]
    return data, active, ""


def get_summary(
    data_dir: str | Path | None = None,
    *,
    overdue_days: int = DEFAULT_OVERDUE_THRESHOLD,
    allowed_store_codes: set[str] | None = None,
    allowed_store_names: set[str] | None = None,
) -> dict[str, Any]:
    threshold = max(1, int(overdue_days or DEFAULT_OVERDUE_THRESHOLD))
    if allowed_store_codes is not None and not allowed_store_codes:
        return {
            "ok": True,
            "snapshot_date": "",
            "active_count": 0,
            "overdue_count": 0,
            "overdue_threshold_days": threshold,
            "by_region": [],
            "by_store": [],
            "notice": "当前门店账号尚未绑定归属门店，暂无可见数据。",
        }
    snap, records, err = _load_snapshot_records(data_dir)
    if err or snap is None:
        return {"ok": False, "error": err or "事故车数据不可用"}

    if allowed_store_codes is not None:
        names_cf = {n.casefold() for n in (allowed_store_names or set()) if n}
        records = [r for r in records if _matches_store_scope(r, allowed_store_codes, names_cf)]

    reg_agg: dict[str, dict[str, Any]] = {}
    st_agg: dict[str, dict[str, Any]] = {}
    overdue_cnt = 0
    for rec in records:
        days = int(rec.get("days_in_shop") or 0)
        is_ov = days >= threshold
        if is_ov:
            overdue_cnt += 1
        reg = mask_sensitive_text(_text(rec.get("region")) or "未分区")
        r_ent = reg_agg.setdefault(reg, {"region": reg, "active": 0, "overdue": 0})
        r_ent["active"] += 1
        if is_ov:
            r_ent["overdue"] += 1

        sc = _text(rec.get("store_code")).upper()
        sn = mask_sensitive_text(_text(rec.get("store_name")) or sc or "未命名门店")
        sk = sc or sn
        s_ent = st_agg.setdefault(sk, {"store_code": sc, "store_name": sn, "region": reg, "active": 0, "overdue": 0})
        s_ent["active"] += 1
        if is_ov:
            s_ent["overdue"] += 1

    return {
        "ok": True,
        "snapshot_date": _text(snap.get("snapshot_date")),
        "active_count": len(records),
        "overdue_count": overdue_cnt,
        "overdue_threshold_days": threshold,
        "region_count": len(reg_agg),
        "store_count": len(st_agg),
        "by_region": sorted(reg_agg.values(), key=lambda x: (-x["overdue"], -x["active"], x["region"])),
        "by_store": sorted(st_agg.values(), key=lambda x: (-x["overdue"], -x["active"], x["store_name"])),
    }


def query_orders(
    data_dir: str | Path | None = None,
    *,
    store: str = "",
    region: str = "",
    overdue_only: bool = False,
    overdue_days: int = DEFAULT_OVERDUE_THRESHOLD,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
    allowed_store_codes: set[str] | None = None,
    allowed_store_names: set[str] | None = None,
) -> dict[str, Any]:
    lim = _clamp(limit, 50, 200)
    off = _offset(offset)
    threshold = max(1, int(overdue_days or DEFAULT_OVERDUE_THRESHOLD))
    store_q = _text(store)[:MAX_QUERY_CHARS]
    reg_q = _text(region)[:MAX_QUERY_CHARS]
    kw = _text(q)[:MAX_QUERY_CHARS].casefold()

    if allowed_store_codes is not None and not allowed_store_codes:
        return {
            "ok": True,
            "snapshot_date": "",
            "total": 0,
            "limit": lim,
            "offset": off,
            "items": [],
            "notice": "当前门店账号尚未绑定归属门店，暂无可见数据。",
        }

    snap, records, err = _load_snapshot_records(data_dir)
    if err or snap is None:
        return {"ok": False, "error": err or "事故车数据不可用"}

    names_cf = {n.casefold() for n in (allowed_store_names or set()) if n}
    if allowed_store_codes is not None:
        if store_q:
            su = store_q.upper()
            sc_cf = store_q.casefold()
            if su not in allowed_store_codes and not any(sc_cf in n or n in sc_cf for n in names_cf):
                return {"ok": False, "forbidden": True, "error": "当前账号为门店角色，无权查询非本店事故车工单"}
        records = [r for r in records if _matches_store_scope(r, allowed_store_codes, names_cf)]

    filtered: list[dict[str, Any]] = []
    for rec in records:
        days = int(rec.get("days_in_shop") or 0)
        if overdue_only and days < threshold:
            continue
        sc = _text(rec.get("store_code")).upper()
        sn = _text(rec.get("store_name"))
        rg = _text(rec.get("region"))
        if store_q:
            sq = store_q.casefold()
            if sq not in sc.casefold() and sq not in sn.casefold():
                continue
        if reg_q and reg_q.casefold() not in rg.casefold():
            continue
        if kw:
            hay = " ".join([
                sc, sn, rg,
                _text(rec.get("vin")),
                _text(rec.get("work_order_no") or rec.get("order_no")),
                _text(rec.get("current_stage")),
                _text(rec.get("plate_no")),
            ]).casefold()
            if kw not in hay:
                continue
        filtered.append({
            "work_order_no": mask_sensitive_text(_text(rec.get("work_order_no") or rec.get("order_no"))),
            "vin": mask_sensitive_text(_text(rec.get("vin"))),
            "plate_no": mask_sensitive_text(_text(rec.get("plate_no"))),
            "store_code": sc,
            "store_name": mask_sensitive_text(sn),
            "region": mask_sensitive_text(rg),
            "days_in_shop": days,
            "current_stage": mask_sensitive_text(_text(rec.get("current_stage"))),
            "entered_at": _text(rec.get("entered_at") or rec.get("enter_time") or rec.get("open_time")),
            "owner_name": mask_person_name(_text(rec.get("owner_name") or rec.get("customer_name")), True),
            "owner_phone": mask_phone(_text(rec.get("owner_phone") or rec.get("customer_phone"))) if _text(rec.get("owner_phone") or rec.get("customer_phone")) else "",
            "is_overdue": days >= threshold,
        })

    filtered.sort(key=lambda x: (-x["days_in_shop"], x["store_code"], x["vin"]))
    page = filtered[off : off + lim]
    return {
        "ok": True,
        "snapshot_date": _text(snap.get("snapshot_date")),
        "total": len(filtered),
        "limit": lim,
        "offset": off,
        "items": page,
    }
