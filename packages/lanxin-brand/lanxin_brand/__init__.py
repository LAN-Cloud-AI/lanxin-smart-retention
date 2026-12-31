"""OEM 白标与平台品牌配置统一加载器（读取 config/oem_brand.json）。"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

_DEFAULT_BRAND: dict[str, Any] = {
    "vendor": {
        "name_zh": "兰芯云朵",
        "name_en": "LAN Cloud AI",
        "company_zh": "四川兰芯云朵智能科技有限公司",
        "website": "https://lancloudtech.com",
        "contact_email": "lance@lancloudtech.com",
        "repo_url": "https://github.com/LAN-Cloud-AI/lanxin-smart-retention",
        "pages_url": "https://lan-cloud-ai.github.io/lanxin-smart-retention/",
    },
    "suite": {
        "name_zh": "兰芯智能保客",
        "name_en": "Lanxin Smart Retention",
        "portal_title": "兰芯智能保客 · 运营门户",
        "contacts_name": "兰芯联络人",
        "groups_name": "门店与用户分群",
        "gateway_name": "LanClaw 云爪通知中心",
        "mcp_name": "兰芯保客 MCP",
        "dms_name": "DMS 数据同步控制台",
        "report_name": "区域报表",
        "accident_name": "事故车提醒",
        "vip_name": "VIP 保养提醒",
        "nss_name": "NSS 问卷提醒",
        "wecom_name": "企业微信管理",
    },
    "oem": {
        "brand_zh": "云驰汽车",
        "brand_en": "YunChi Auto",
        "short_prefix": "云驰",
        "vin_wmi": "LYC",
        "store_code_prefix": "YC",
        "vehicle_series": ["全新YC-7", "YC-9", "YC-9L", "YC-X5"],
        "nss_eligible_series": ["全新YC-7"],
        "wecom_default_keyword": "YC-9-VIP",
        "wecom_bot_name": "云朵企微管家",
    },
    "ports": {
        "accident": 9000,
        "vip": 9002,
        "dms_sync": 9003,
        "hub": 9004,
        "nss": 9005,
        "report": 9013,
        "mcp": 9014,
        "contacts": 9015,
        "groups": 9016,
        "lanclaw": 9017,
        "store_map": 9018,
        "heatmap": 9019,
        "website": 9020,
        "wecom": 5001,
    },
}


def find_repo_root(start: Path | None = None) -> Path:
    env_root = (os.environ.get("LANXIN_REPO_ROOT") or "").strip()
    if env_root:
        p = Path(env_root).expanduser().resolve()
        if p.exists():
            return p
    cur = (start or Path(__file__).resolve()).resolve()
    for parent in [cur, *cur.parents]:
        if (parent / "config" / "oem_brand.json").is_file():
            return parent
    return Path(__file__).resolve().parents[3]


def brand_config_path() -> Path:
    env_path = (os.environ.get("LANXIN_BRAND_CONFIG") or "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    return find_repo_root() / "config" / "oem_brand.json"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


@lru_cache(maxsize=4)
def _load_cached(path_str: str, mtime_ns: int) -> dict[str, Any]:
    del mtime_ns
    p = Path(path_str)
    if not p.is_file():
        return dict(_DEFAULT_BRAND)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(_DEFAULT_BRAND, raw)
    except (OSError, json.JSONDecodeError):
        pass
    return dict(_DEFAULT_BRAND)


def get_brand() -> dict[str, Any]:
    p = brand_config_path()
    try:
        mtime = p.stat().st_mtime_ns
    except OSError:
        mtime = 0
    return _load_cached(str(p), mtime)


def oem_name() -> str:
    return str(get_brand()["oem"]["brand_zh"])


def oem_prefix() -> str:
    return str(get_brand()["oem"]["short_prefix"])


def suite_name() -> str:
    return str(get_brand()["suite"]["name_zh"])


def vendor_name() -> str:
    return str(get_brand()["vendor"]["name_zh"])


def vehicle_series() -> list[str]:
    return list(get_brand()["oem"]["vehicle_series"])


def nss_eligible_series() -> list[str]:
    return list(get_brand()["oem"]["nss_eligible_series"])


def wecom_default_keyword() -> str:
    return str(get_brand()["oem"]["wecom_default_keyword"])


def wecom_bot_name() -> str:
    return str(get_brand()["oem"]["wecom_bot_name"])
