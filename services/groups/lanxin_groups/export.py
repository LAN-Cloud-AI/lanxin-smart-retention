"""原子导出 store_groups.json（0600，跨进程 flock 加锁）与标准 API 负载构建。

所有下游系统（超时系统、VIP、NSS、事故车、区域报表、MCP）均通过本文件或 `/api/v1/export` 引用统一门店分群。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from . import config, db, engine, ops, privacy

log = logging.getLogger("lanxin_groups.export")


def _cleaner_refresh_url() -> str:
    if os.getenv("LANXIN_GROUPS_NOTIFY_CLEANER", "1").strip().lower() in ("0", "false", "no", "off"):
        return ""
    explicit = os.getenv("LANXIN_CLEANER_REFRESH_URL", "").strip()
    if explicit:
        return explicit
    base = os.getenv("LANXIN_CLEANER_URL", "").strip().rstrip("/")
    if base:
        return f"{base}/api/internal/groups-refresh"
    if not os.getenv("PYTEST_CURRENT_TEST") and Path("/var/lib/lanxin-retention").is_dir():
        return "http://127.0.0.1:5001/api/internal/groups-refresh"
    return ""


def notify_downstream_cleaner(*, version: int | None = None, blocking: bool = False) -> bool:
    """导出新快照后主动通知超时统计系统立即增量同步，避免等待页面访问或轮询周期。"""
    url = _cleaner_refresh_url()
    if not url:
        return False
    token = os.getenv("LANXIN_GROUPS_TOKEN", "").strip()
    body = json.dumps({"source": "lanxin-groups", "version": version}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def _send() -> bool:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("notify store-timeout-cleaner refresh failed (%s): %s", url, exc)
            return False

    if blocking:
        return _send()
    t = threading.Thread(target=_send, name="lanxin_groups-notify-cleaner", daemon=True)
    t.start()
    return True


def build_export_payload(
    conn: sqlite3.Connection,
    *,
    version: int | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    ver = version if version is not None else int(db.get_meta(conn, "export_version", "0") or 0)
    ts = synced_at or db.get_meta(conn, "exported_at", "") or config.now_beijing()
    stores = ops.list_stores(conn, status="active")
    segments = ops.list_segments(conn)
    summary = engine.summarize(conn)
    owner_summary = ops.owner_stats(conn)

    active_by_code = {s["code"]: s for s in stores}
    seg_slugs_by_store: dict[str, list[str]] = {s["code"]: [] for s in stores}
    for seg in segments:
        slug = seg["slug"]
        for sc in seg.get("store_codes") or []:
            if sc in seg_slugs_by_store and slug not in seg_slugs_by_store[sc]:
                seg_slugs_by_store[sc].append(slug)
    store_mappings: dict[str, dict[str, Any]] = {}
    for m in conn.execute("SELECT raw_name, raw_code, target_code, status, source, confidence FROM store_mappings ORDER BY raw_name"):
        tc = m["target_code"] or ""
        st = active_by_code.get(tc)
        store_mappings[m["raw_name"]] = {
            "raw_code": m["raw_code"] or "",
            "target_code": tc if st else "",
            "target_name": st["name"] if st else "",
            "region": st["region"] if st else "",
            "status": m["status"] if (m["status"] != "mapped" or st) else "pending",
            "source": m["source"],
            "confidence": m["confidence"],
        }

    group_assignments: dict[str, dict[str, Any]] = {}
    for g in conn.execute(
        "SELECT room_id, target_code, target_name, target_region, status, method, raw_store, linked_vins_json, series_json "
        "FROM group_assignments ORDER BY room_id"
    ):
        tc = g["target_code"] or ""
        st = active_by_code.get(tc)
        try:
            vins = json.loads(g["linked_vins_json"] or "[]")
        except ValueError:
            vins = []
        try:
            series = json.loads(g["series_json"] or "[]")
        except ValueError:
            series = []
        group_assignments[g["room_id"]] = {
            "target_code": tc if st else "",
            "target_name": st["name"] if st else "",
            "region": st["region"] if st else "",
            "status": g["status"] if (g["status"] != "assigned" or st) else "pending",
            "method": g["method"],
            "raw_store": g["raw_store"] or "",
            "vin_count": len(vins),
            "series": series,
        }

    regions = [r for r in config.STANDARD_REGIONS if any(s["region"] == r for s in stores)]
    for s in stores:
        if s["region"] and s["region"] not in regions:
            regions.append(s["region"])

    return {
        "schema_version": 1,
        "source": "lanxin-groups",
        "version": ver,
        "synced_at": ts,
        "contacts_version": db.get_meta(conn, "contacts_version", ""),
        "store_count": len(stores),
        "regions": regions,
        "summary": summary,
        "owner_summary": owner_summary,
        "stores": [
            {
                "code": s["code"],
                "name": s["name"],
                "full_name": s.get("full_name", ""),
                "legacy_code": s.get("legacy_code", ""),
                "legacy_name": s.get("legacy_name", ""),
                "store_type": s.get("store_type", ""),
                "store_func": s.get("store_func", ""),
                "region": s["region"],
                "province": s["province"],
                "city": s["city"],
                "district": s["district"],
                "address": privacy.mask_sensitive_text(s.get("address", "")),
                "email": privacy.mask_sensitive_text(s.get("email", "")),
                "joined_at": s.get("joined_at", ""),
                "supervisor_name": s.get("supervisor_name", ""),
                "service_managers": s.get("service_managers", []),
                "service_manager_names": s.get("service_manager_names", []),
                "feishu_ready": bool(s.get("feishu_ready")),
                "tech_support": s.get("tech_support", ""),
                "tech_director": s.get("tech_director", ""),
                "tech_region": s.get("tech_region", ""),
                "status": s["status"],
                "group_count": s["group_count"],
                "robot_group_count": s["robot_group_count"],
                "vehicle_count": s["vehicle_count"],
                "delivered_vehicle_count": s.get("delivered_vehicle_count", 0),
                "owner_count": s.get("owner_count", 0),
                "vip_owner_count": s.get("vip_owner_count", 0),
                "aliases": s["aliases"],
                "segments": seg_slugs_by_store.get(s["code"]) or [seg["slug"] for seg in s["segments"]],
            }
            for s in stores
        ],
        "store_mappings": store_mappings,
        "group_assignments": group_assignments,
        "segments": [
            {
                "slug": seg["slug"],
                "name": seg["name"],
                "category": seg["category"],
                "cohort_mode": seg.get("cohort_mode", "builtin" if seg.get("is_system") else "manual"),
                "description": seg["description"],
                "color": seg["color"],
                "is_system": seg["is_system"],
                "store_codes": seg["store_codes"],
                "store_count": seg["store_count"],
            }
            for seg in segments
        ],
    }


def export_payload(
    conn: sqlite3.Connection,
    out_path: str | Path | None = None,
    *,
    notify_blocking: bool = False,
) -> dict[str, Any]:
    target = config.export_path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.parent / f".{target.name}.lock"
    with open(lock_file, "a", encoding="utf-8") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        next_ver = int(db.get_meta(conn, "export_version", "0") or 0) + 1
        now = config.now_beijing()
        payload = build_export_payload(conn, version=next_ver, synced_at=now)
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        with conn:
            db.set_meta(conn, "export_version", str(next_ver))
            db.set_meta(conn, "exported_at", now)
            db.set_meta(conn, "export_pending", "0")
            db.set_meta(conn, "export_error", "")
    notify_downstream_cleaner(version=next_ver, blocking=notify_blocking)
    return payload


def try_export_payload(conn: sqlite3.Connection, out_path: str | Path | None = None) -> tuple[bool, str]:
    try:
        export_payload(conn, out_path)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        try:
            with conn:
                db.set_meta(conn, "export_pending", "1")
                db.set_meta(conn, "export_error", err)
        except Exception:  # noqa: BLE001
            pass
        return False, err


def main() -> int:
    parser = argparse.ArgumentParser(description="同步并导出门店与用户分群 JSON")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径")
    parser.add_argument("--out", default=None, help="导出 JSON 路径")
    parser.add_argument("--sync", action="store_true", help="导出前先执行一次全量规则同步")
    parser.add_argument("--import-order-links", default=None, help="导入订单-车架号-企微群关联表（xlsx/csv）并同步导出")
    parser.add_argument("--actor", default="system", help="审计操作人姓名")
    args = parser.parse_args()
    conn = db.connect(args.db)
    try:
        if args.import_order_links:
            res = engine.import_order_group_links(conn, args.import_order_links, actor=args.actor)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif args.sync:
            engine.full_sync(conn)
        payload = export_payload(conn, args.out, notify_blocking=True)
        s = payload["summary"]
        print(
            f"[lanxin_groups.export] 门店 {payload['store_count']} 家 / 售后区域 {len(payload['regions'])} 个 / "
            f"门店关联 {s['raw_stores_mapped']}/{s['raw_stores_total']}（待分配 {s['raw_stores_pending']}） / "
            f"客户群归属 {s['groups_assigned']}/{s['groups_total']}（待分配 {s['groups_pending']}，非门店 {s['groups_non_store']}） / "
            f"分群 {len(payload['segments'])} 个 -> {config.export_path(args.out)}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
