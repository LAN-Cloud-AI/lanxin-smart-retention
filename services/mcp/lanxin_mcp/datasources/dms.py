"""DMS 数据同步控制台只读数据源（安全读取 catalog.json 与数据集状态，零敏感凭据泄露）。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..masking import mask_sensitive_text
from ..safe_io import read_json_path


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _resolve_dir(data_dir: str | Path | None = None) -> Path | None:
    raw = _text(data_dir) if data_dir is not None else _text(os.getenv("LANXIN_DMS_DATA_DIR"))
    if not raw:
        return None
    return Path(raw).expanduser()


def get_sync_status(data_dir: str | Path | None = None) -> dict[str, Any]:
    base = _resolve_dir(data_dir)
    if base is None:
        return {"ok": False, "error": "LANXIN_DMS_DATA_DIR 未配置"}
    cat_data, status, detail = read_json_path(base / "catalog.json")
    if status == "missing":
        return {"ok": False, "error": "未找到 DMS 数据目录 catalog.json"}
    if status is not None or not isinstance(cat_data, dict):
        return {"ok": False, "error": f"读取 DMS 目录状态失败（{detail or status}）"}

    raw_datasets = cat_data.get("datasets")
    datasets_out: list[dict[str, Any]] = []
    if isinstance(raw_datasets, dict):
        for key, item in sorted(raw_datasets.items()):
            if not isinstance(item, dict):
                continue
            datasets_out.append({
                "key": _text(key),
                "name": mask_sensitive_text(_text(item.get("name") or item.get("label") or key)),
                "status": _text(item.get("status") or ("ready" if item.get("synced_at") or item.get("updated_at") else "unknown")),
                "synced_at": _text(item.get("synced_at") or item.get("updated_at") or item.get("last_sync_at")),
                "snapshot_date": _text(item.get("snapshot_date") or item.get("date")),
                "row_count": int(item.get("row_count") or item.get("total_rows") or item.get("count") or 0),
                "error": mask_sensitive_text(_text(item.get("error") or item.get("last_error")))[:160],
            })
    elif isinstance(raw_datasets, list):
        for item in raw_datasets:
            if not isinstance(item, dict):
                continue
            datasets_out.append({
                "key": _text(item.get("key") or item.get("id")),
                "name": mask_sensitive_text(_text(item.get("name") or item.get("label"))),
                "status": _text(item.get("status") or "unknown"),
                "synced_at": _text(item.get("synced_at") or item.get("updated_at")),
                "snapshot_date": _text(item.get("snapshot_date") or item.get("date")),
                "row_count": int(item.get("row_count") or item.get("count") or 0),
                "error": mask_sensitive_text(_text(item.get("error")))[:160],
            })

    return {
        "ok": True,
        "updated_at": _text(cat_data.get("updated_at") or cat_data.get("synced_at")),
        "dataset_count": len(datasets_out),
        "datasets": datasets_out,
    }
