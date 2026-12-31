"""LanClaw 云爪通知中心运行配置。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DS_DIR = PROJECT_ROOT / "ds"
DATA_DIR = PROJECT_ROOT / "data"
BEIJING_TZ = timezone(timedelta(hours=8))


def db_path() -> Path:
    explicit = (os.getenv("LANCLAW_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (DATA_DIR / "lanclaw.sqlite3").resolve()


def feishu_credentials() -> tuple[str, str]:
    for id_k, sec_k in (
        ("LANCLAW_FEISHU_APP_ID", "LANCLAW_FEISHU_APP_SECRET"),
        ("APP_ID", "APP_SECRET"),
        ("FEISHU_APP_ID", "FEISHU_APP_SECRET"),
        ("CONTACTS_FEISHU_APP_ID", "CONTACTS_FEISHU_APP_SECRET"),
    ):
        aid = (os.getenv(id_k) or "").strip()
        sec = (os.getenv(sec_k) or "").strip()
        if aid and sec:
            return aid, sec
    return "", ""


def feishu_verification_token() -> str:
    for k in ("LANCLAW_FEISHU_VERIFICATION_TOKEN", "FEISHU_VERIFICATION_TOKEN"):
        val = (os.getenv(k) or "").strip()
        if val:
            return val
    return ""


def feishu_encrypt_key() -> str:
    for k in ("LANCLAW_FEISHU_ENCRYPT_KEY", "FEISHU_ENCRYPT_KEY"):
        val = (os.getenv(k) or "").strip()
        if val:
            return val
    return ""


def hub_db_path() -> Path | None:
    explicit = (os.getenv("LANXIN_HUB_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    for cand in (
        Path("/var/lib/lanxin-retention/data/hub/hub.sqlite3"),
        Path("/home/ubuntu/lanxin-prod/lanxin-hub/data/hub.sqlite3"),
        PROJECT_ROOT.parent / "lanxin-hub" / "data" / "hub.sqlite3",
    ):
        if cand.is_file():
            return cand
    return None


def service_api_tokens() -> set[str]:
    """内部业务系统调用 `/api/v1/notify/*` 的凭证集合。"""
    tokens: set[str] = set()
    raw = (os.getenv("LANXIN_LANCLAW_TOKEN") or "").strip()
    if raw:
        tokens.add(raw)
    multi = (os.getenv("LANXIN_AUTH_LANCLAW_SERVICE_TOKENS") or os.getenv("LANXIN_AUTH_SERVICE_TOKENS") or "").strip()
    for part in multi.replace("\n", ",").split(","):
        segs = part.strip().split(":", 2)
        if len(segs) == 3 and segs[2].strip():
            tokens.add(segs[2].strip())
    return tokens


def beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ)


def beijing_now_str() -> str:
    return beijing_now().strftime("%Y-%m-%d %H:%M:%S")


def beijing_today_str() -> str:
    return beijing_now().strftime("%Y-%m-%d")
