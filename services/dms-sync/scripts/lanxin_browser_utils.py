"""OEM 通用 DMS 连接与会话状态模块（零外部浏览器依赖沙盒实现）。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

DEFAULT_BROWSER_CANDIDATES: dict[str, str] = {}
DEFAULT_BROWSER_NAME = "sandbox-connector"
DEFAULT_TARGET_URL = os.environ.get("LANXIN_DMS_URL", "http://127.0.0.1:9003")

_CN_TZ = timezone(timedelta(hours=8))


def _now_iso() -> str:
    return datetime.now(_CN_TZ).isoformat(timespec="seconds")


def browser_label(name: str = "") -> str:
    return name or "OEM 数据同步连接器"


def get_session_home(*_args: Any, **_kwargs: Any) -> Path:
    raw = os.environ.get("LANXIN_DMS_SESSION_HOME") or ""
    if raw:
        return Path(raw).expanduser()
    return Path(__file__).resolve().parents[1] / ".runtime"


def get_runtime_dir(*_args: Any, **_kwargs: Any) -> Path:
    d = get_session_home()
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_browser_profile_dir(*_args: Any, **_kwargs: Any) -> Path:
    return get_runtime_dir() / "connector-profile"


def get_default_state_file(*_args: Any, **_kwargs: Any) -> Path:
    return get_runtime_dir() / "connector-state.json"


def get_keepalive_log_path(*_args: Any, **_kwargs: Any) -> Path:
    return get_runtime_dir() / "keepalive.log"


def detect_browser(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"found": True, "name": DEFAULT_BROWSER_NAME, "executable": "", "mode": "sandbox"}


def resolve_executable_from_command(*_args: Any, **_kwargs: Any) -> str:
    return ""


def build_shared_chromium_command(*_args: Any, **_kwargs: Any) -> list[str]:
    return []


def is_cdp_browser_command(*_args: Any, **_kwargs: Any) -> bool:
    return False


def find_free_port(start: int = 9222) -> int:
    return start


def cdp_is_ready(*_args: Any, **_kwargs: Any) -> bool:
    return True


def dms_page_alive(*_args: Any, **_kwargs: Any) -> bool:
    return True


def ensure_dms_tab(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"ok": True, "url": DEFAULT_TARGET_URL, "mode": "sandbox"}


def collect_page_hints(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"logged_in": True, "title": "云驰汽车 DMS 数据同步接口（OEM 样板连接器）", "url": DEFAULT_TARGET_URL}


def process_is_running(*_args: Any, **_kwargs: Any) -> bool:
    return True


def read_browser_state(path: Path | None = None) -> dict[str, Any]:
    p = path or get_default_state_file()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {
        "status": "ready",
        "mode": "sandbox",
        "logged_in": True,
        "updated_at": _now_iso(),
        "connector": "OEM 标准化数据中台连接器",
    }


def write_browser_state(state: dict[str, Any], path: Path | None = None) -> Path:
    p = path or get_default_state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def recover_browser_state(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return read_browser_state()


def launch_shared_cdp_browser(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return read_browser_state()


def load_session_monitor(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "logged_in": True,
        "status": "online",
        "mode": "sandbox",
        "next_refresh_seconds": 300,
        "last_checked_at": _now_iso(),
    }


def observe_dms_session(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return load_session_monitor()


def rotate_keepalive_log(*_args: Any, **_kwargs: Any) -> None:
    return None


def acquire_export_lock(*_args: Any, **_kwargs: Any) -> Any:
    return None


def release_export_lock(*_args: Any, **_kwargs: Any) -> None:
    return None


def active_crawl_block_reason(*_args: Any, **_kwargs: Any) -> str | None:
    return None


def close_owned_export_session(*_args: Any, **_kwargs: Any) -> None:
    return None


def connect_browser_over_cdp(*_args: Any, **_kwargs: Any) -> Any:
    return None


def ensure_cdp_browser_running(*_args: Any, **_kwargs: Any) -> int:
    return 9222


def find_dms_page(*_args: Any, **_kwargs: Any) -> Any:
    return None


def goto_dms_route(*_args: Any, **_kwargs: Any) -> Any:
    return None


def hard_refresh_dms(*_args: Any, **_kwargs: Any) -> str:
    return "sandbox_ok"


def inspect_dms_login(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"logged_in": True, "mode": "sandbox", "url": DEFAULT_TARGET_URL}
