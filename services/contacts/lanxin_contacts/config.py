"""配置读取与路径管理。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DS_DIR = PROJECT_ROOT / "ds"
DATA_DIR = PROJECT_ROOT / "data"

load_dotenv(PROJECT_ROOT / ".env")

BEIJING_TZ = timezone(timedelta(hours=8))

STANDARD_REGIONS = (
    "华北区",
    "华东区",
    "华南区",
    "华中区",
    "西南区",
    "西北区",
)


def now_beijing() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def db_path(override: str | Path | None = None) -> Path:
    raw = str(override) if override is not None else os.getenv("CONTACTS_DB", "").strip()
    if raw:
        return Path(raw).expanduser()
    return PROJECT_ROOT / "data" / "contacts.sqlite3"


def export_path(override: str | Path | None = None) -> Path:
    raw = str(override) if override is not None else os.getenv("CONTACTS_EXPORT_PATH", "").strip()
    if raw:
        return Path(raw).expanduser()
    return PROJECT_ROOT / "data" / "store_directory.json"


def feishu_credentials() -> tuple[str, str]:
    app_id = (os.getenv("CONTACTS_FEISHU_APP_ID") or os.getenv("APP_ID") or "").strip()
    app_secret = (os.getenv("CONTACTS_FEISHU_APP_SECRET") or os.getenv("APP_SECRET") or "").strip()
    return app_id, app_secret


def notify_rules_path(db_override: str | Path | None = None) -> Path:
    raw = os.getenv("CONTACTS_NOTIFY_RULES_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return db_path(db_override).resolve().parent / "lanclaw_notify_rules.json"


def admin_remind_targets() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for raw_oid in (os.getenv("CONTACTS_ADMIN_REMIND_OPEN_IDS") or "").replace("\n", ",").split(","):
        oid = raw_oid.strip()
        if oid:
            out.append({"name": "系统管理员", "open_id": oid, "phone": "", "role": "admin"})
    phones_raw = os.getenv("CONTACTS_ADMIN_REMIND_PHONES") or os.getenv("ADMIN_MOBILE") or ""
    for raw_ph in phones_raw.replace("\n", ",").split(","):
        ph = "".join(ch for ch in raw_ph if ch.isdigit())
        if ph.startswith("86") and len(ph) == 13:
            ph = ph[2:]
        if len(ph) == 11 and ph.startswith("1"):
            out.append({"name": "系统管理员", "open_id": "", "phone": ph, "role": "admin"})
    return out
