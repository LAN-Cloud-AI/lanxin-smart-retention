"""轻量级只读客户端（仅依赖 Python 标准库），供全平台业务系统引用「门店与用户分群」。

加载优先级：
1. 本地原子导出文件 `LANXIN_GROUPS_EXPORT_PATH`（默认 `/var/lib/lanxin-retention/data/store-groups/store_groups.json`）
2. HTTP 服务 `LANXIN_GROUPS_URL` + 可选 `LANXIN_GROUPS_TOKEN`（`/api/v1/export`）

特性：
- 基于文件 mtime 自动热更新缓存（无需重启下游服务）；
- 未配置或文件缺失时优雅返回空快照，不中断业务进程；
- 提供标准门店目录、原始门店→110店清洗映射、客户群→110店归属、门店分群（含自定义分群）查询。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_EXPORT_PATHS = (
    "/var/lib/lanxin-retention/data/store-groups/store_groups.json",
)

_REGION_ALIASES = {
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中一区": "华中区",
    "华中二区": "华中区",
    "华中": "华中区",
    "华北": "华北区",
    "华东": "华东区",
    "华南": "华南区",
    "西南": "西南区",
    "西北": "西北区",
    "武汉特区": "华中区",
    "华中战区": "华中区",
    "华北战区": "华北区",
    "华东战区": "华东区",
    "华南战区": "华南区",
    "西南战区": "西南区",
    "西北战区": "西北区",
    "东北战区": "华北区",
}


def normalize_store_name(name: str | None) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(]\s*[Tt]\s*[）)]$", "", text).strip()
    text = re.sub(r"[（(][^）)]*预约[^）)]*[）)]$", "", text).strip()
    return re.sub(r"\s+", "", text)


def normalize_region(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _REGION_ALIASES.get(text, text)


class StoreGroupsClient:
    """进程内带自动刷新的门店分群客户端。"""

    def __init__(
        self,
        export_path: str | Path | None = None,
        url: str | None = None,
        token: str | None = None,
        http_ttl: float = 60.0,
    ) -> None:
        self._explicit_path = Path(export_path).expanduser() if export_path else None
        self._explicit_url = (url or "").strip().rstrip("/")
        self._explicit_token = (token or "").strip()
        self._http_ttl = float(http_ttl)
        self._cache_mtime: float = -1.0
        self._cache_path: Path | None = None
        self._cache_fetched_at: float = 0.0
        self._payload: dict[str, Any] = {}
        self._indexes: dict[str, Any] = {}

    def _resolve_path(self) -> Path | None:
        if self._explicit_path is not None:
            return self._explicit_path if self._explicit_path.is_file() else None
        env_path = os.getenv("LANXIN_GROUPS_EXPORT_PATH", "").strip()
        if env_path:
            p = Path(env_path).expanduser()
            return p if p.is_file() else None
        for fallback in DEFAULT_EXPORT_PATHS:
            p = Path(fallback)
            if p.is_file():
                return p
        return None

    def _resolve_url(self) -> tuple[str, str]:
        url = self._explicit_url or os.getenv("LANXIN_GROUPS_URL", "").strip().rstrip("/")
        token = self._explicit_token or os.getenv("LANXIN_GROUPS_TOKEN", "").strip()
        return url, token

    def _rebuild_indexes(self, payload: dict[str, Any]) -> None:
        stores = payload.get("stores") or []
        by_code: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        by_norm: dict[str, dict[str, Any]] = {}
        for s in stores:
            code = str(s.get("code") or "").strip()
            name = str(s.get("name") or "").strip()
            if not code:
                continue
            by_code[code] = s
            if name:
                by_name[name] = s
                by_norm[normalize_store_name(name)] = s

        raw_mappings = payload.get("store_mappings") or {}
        norm_mappings: dict[str, dict[str, Any]] = {}
        code_mappings: dict[str, dict[str, Any]] = {}
        for raw_name, rec in raw_mappings.items():
            if not isinstance(rec, dict):
                continue
            nk = normalize_store_name(raw_name)
            if nk and nk not in norm_mappings:
                norm_mappings[nk] = rec
            rc = str(rec.get("raw_code") or "").strip()
            if rc and rc not in code_mappings:
                code_mappings[rc] = rec

        segments = payload.get("segments") or []
        seg_by_slug = {str(seg.get("slug") or ""): seg for seg in segments if seg.get("slug")}

        self._indexes = {
            "by_code": by_code,
            "by_name": by_name,
            "by_norm": by_norm,
            "raw_mappings": raw_mappings,
            "norm_mappings": norm_mappings,
            "code_mappings": code_mappings,
            "group_assignments": payload.get("group_assignments") or {},
            "seg_by_slug": seg_by_slug,
        }

    def load(self, *, force: bool = False) -> dict[str, Any]:
        path = self._resolve_path()
        if path is not None:
            try:
                mtime = path.stat().st_mtime
                if not force and self._payload and self._cache_path == path and mtime == self._cache_mtime:
                    return self._payload
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._payload = data
                    self._cache_path = path
                    self._cache_mtime = mtime
                    self._rebuild_indexes(data)
                    return self._payload
            except (OSError, ValueError):
                pass

        url, token = self._resolve_url()
        if url:
            now = time.monotonic()
            if not force and self._payload and (now - self._cache_fetched_at) < self._http_ttl:
                return self._payload
            endpoint = url if "/api/v1/export" in url else f"{url}/api/v1/export"
            headers = {"Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(endpoint, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict):
                    self._payload = data
                    self._cache_fetched_at = now
                    self._rebuild_indexes(data)
                    return self._payload
            except (urllib.error.URLError, TimeoutError, ValueError, OSError):
                pass

        return self._payload

    def available(self) -> bool:
        data = self.load()
        return bool(data and data.get("stores"))

    def stores(self) -> list[dict[str, Any]]:
        return list(self.load().get("stores") or [])

    def regions(self) -> list[str]:
        return list(self.load().get("regions") or [])

    def segments(self) -> list[dict[str, Any]]:
        return list(self.load().get("segments") or [])

    def segment_store_codes(self, slug: str) -> list[str]:
        self.load()
        seg = self._indexes.get("seg_by_slug", {}).get(str(slug or "").strip())
        if not seg:
            return []
        return list(seg.get("store_codes") or [])

    def segment_store_names(self, slug: str) -> list[str]:
        self.load()
        by_code = self._indexes.get("by_code", {})
        return [
            by_code[c]["name"]
            for c in self.segment_store_codes(slug)
            if c in by_code and by_code[c].get("name")
        ]

    def store_aliases(self, code: str) -> list[str]:
        self.load()
        st = self._indexes.get("by_code", {}).get(str(code or "").strip())
        return list(st.get("aliases") or []) if st else []

    def store_segments(self, code: str) -> list[str]:
        self.load()
        st = self._indexes.get("by_code", {}).get(str(code or "").strip())
        return list(st.get("segments") or []) if st else []

    def resolve_store(self, raw_name_or_code: str | None) -> dict[str, Any] | None:
        """将任意原始门店名/店编码解析为 110 家标准在网售后门店。

        返回 dict（含 code/name/region/status/source/segments），未知或待分配返回 None
        （若明确标记为 non_store，返回 status='non_store'）。
        """
        key = str(raw_name_or_code or "").strip()
        if not key:
            return None
        self.load()
        idx = self._indexes
        if not idx:
            return None

        by_code = idx["by_code"]
        if key in by_code:
            st = by_code[key]
            return {
                "code": st["code"],
                "name": st["name"],
                "region": st["region"],
                "status": "mapped",
                "source": "exact_code",
                "segments": list(st.get("segments") or []),
            }
        if key in idx["by_name"]:
            st = idx["by_name"][key]
            return {
                "code": st["code"],
                "name": st["name"],
                "region": st["region"],
                "status": "mapped",
                "source": "exact_name",
                "segments": list(st.get("segments") or []),
            }
        nk = normalize_store_name(key)
        if nk in idx["by_norm"]:
            st = idx["by_norm"][nk]
            return {
                "code": st["code"],
                "name": st["name"],
                "region": st["region"],
                "status": "mapped",
                "source": "exact_norm",
                "segments": list(st.get("segments") or []),
            }

        mp = idx["raw_mappings"].get(key) or idx["norm_mappings"].get(nk) or idx["code_mappings"].get(key)
        if mp:
            status = mp.get("status") or "pending"
            tc = mp.get("target_code") or ""
            if status == "mapped" and tc in by_code:
                st = by_code[tc]
                return {
                    "code": st["code"],
                    "name": st["name"],
                    "region": st["region"],
                    "status": "mapped",
                    "source": mp.get("source") or "mapping",
                    "segments": list(st.get("segments") or []),
                }
            return {
                "code": "",
                "name": "",
                "region": "",
                "status": status,
                "source": mp.get("source") or "mapping",
                "segments": [],
            }
        return None

    def resolve_group(
        self,
        room_id: str | None,
        *,
        raw_store: str | None = None,
    ) -> dict[str, Any]:
        """解析客户群归属（优先按 room_id 车辆/人工归属，其次回退 raw_store 映射）。"""
        self.load()
        idx = self._indexes
        rid = str(room_id or "").strip()
        if rid and idx:
            ga = idx.get("group_assignments", {}).get(rid)
            if ga:
                tc = ga.get("target_code") or ""
                st = idx["by_code"].get(tc) if tc else None
                if ga.get("status") == "assigned" and st:
                    return {
                        "code": st["code"],
                        "name": st["name"],
                        "region": st["region"],
                        "status": "assigned",
                        "method": ga.get("method") or "group",
                        "segments": list(st.get("segments") or []),
                    }
                return {
                    "code": "",
                    "name": "",
                    "region": "",
                    "status": ga.get("status") or "pending",
                    "method": ga.get("method") or "pending",
                    "segments": [],
                }
        if raw_store:
            res = self.resolve_store(raw_store)
            if res is not None:
                return {
                    "code": res["code"],
                    "name": res["name"],
                    "region": res["region"],
                    "status": "assigned" if res["status"] == "mapped" else res["status"],
                    "method": f"store_{res['source']}",
                    "segments": res["segments"],
                }
        return {
            "code": "",
            "name": "",
            "region": "",
            "status": "pending",
            "method": "unmatched",
            "segments": [],
        }


_DEFAULT_CLIENT = StoreGroupsClient()


def default_client() -> StoreGroupsClient:
    return _DEFAULT_CLIENT
