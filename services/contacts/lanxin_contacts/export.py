"""原子导出 store_directory.json 与统一 API 负载构建。

导出格式与下游所有系统（VIP、区域报表/reportdb、NSS、事故车、MCP）完全兼容：
{
  "schema_version": 1,
  "source": "lanxin-contacts",
  "version": <int>,
  "synced_at": "YYYY-MM-DD HH:MM:SS",
  "store_count": <int>,
  "retired_count": <int>,
  "regions": [...],
  "stores": [
    {
      "code": "...",
      "name": "...",
      "region": "华中区",
      "province": "...",
      "city": "...",
      "district": "...",
      "status": "active",
      "supervisor": {"name": "...", "phone": "...", "open_id": "..."},
      "service_manager": {"name": "...", "phone": "...", "open_id": "..."},
      "service_managers": [{"slot": 1, "name": "...", "phone": "...", "open_id": "..."}]
    }
  ]
}
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from . import config, db, ops


def build_directory_payload(
    conn: sqlite3.Connection,
    *,
    include_retired: bool = False,
    version: int | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    status_filter = "all" if include_retired else "active"
    stores = ops.list_stores(conn, status=status_filter)
    active_regions = sorted({s["region"] for s in stores if s["status"] == "active" and s["region"]})
    retired_count = conn.execute("SELECT COUNT(*) FROM stores WHERE status = 'retired'").fetchone()[0]
    active_count = conn.execute("SELECT COUNT(*) FROM stores WHERE status = 'active'").fetchone()[0]
    ver = version if version is not None else int(db.get_meta(conn, "export_version", "0") or 0)
    ts = synced_at or db.get_meta(conn, "exported_at", "") or config.now_beijing()
    return {
        "schema_version": 1,
        "source": "lanxin-contacts",
        "version": ver,
        "synced_at": ts,
        "store_count": int(active_count),
        "retired_count": int(retired_count),
        "regions": active_regions,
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
                "address": s.get("address", ""),
                "email": s.get("email", ""),
                "joined_at": s.get("joined_at", ""),
                "tech_support": s.get("tech_support", ""),
                "tech_director": s.get("tech_director", ""),
                "tech_region": s.get("tech_region", ""),
                "status": s["status"],
                "retired_at": s["retired_at"],
                "retired_reason": s["retired_reason"],
                "note": s["note"],
                "supervisor": dict(s["supervisor"]),
                "service_manager": dict(s["service_manager"]),
                "service_managers": [dict(m) for m in s["service_managers"]],
            }
            for s in stores
        ],
    }


def export_directory(
    conn: sqlite3.Connection,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """跨进程锁保护的原子导出（0600）；写入成功后才递增 export_version。"""
    target = config.export_path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_file = target.parent / f".{target.name}.lock"
    with open(lock_file, "a", encoding="utf-8") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        next_ver = int(db.get_meta(conn, "export_version", "0") or 0) + 1
        now = config.now_beijing()
        payload = build_directory_payload(conn, include_retired=False, version=next_ver, synced_at=now)
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}-", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(content)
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
        return payload


def try_export_directory(conn: sqlite3.Connection, out_path: str | Path | None = None) -> tuple[bool, str]:
    """业务写操作后的安全导出：失败不回滚业务，记录 export_pending 与 export_error。"""
    try:
        export_directory(conn, out_path)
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
    parser = argparse.ArgumentParser(description="导出兰芯联络人在网门店目录 JSON")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径")
    parser.add_argument("--out", default=None, help="导出 JSON 路径")
    args = parser.parse_args()
    conn = db.connect(args.db)
    try:
        payload = export_directory(conn, args.out)
        print(
            f"[lanxin_contacts.export] 已导出 {payload['store_count']} 家在网门店"
            f"（退网 {payload['retired_count']} 家），区域 {len(payload['regions'])} 个，"
            f"version={payload['version']} -> {config.export_path(args.out)}"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
