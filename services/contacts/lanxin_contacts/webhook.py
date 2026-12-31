"""飞书多维表格变更 Webhook 调度器：强秘钥校验 + 防抖合并 + 单飞后台静默同步。

设计约束：
- 仅执行多维表格 → 联络人库静默同步（含原子导出 store_directory.json），绝不触发飞书催办卡片；
- 连续编辑单元格触发的多次推送在防抖窗口内自动合并为一次同步，并设有最大等待上限防止饥饿；
- 同步执行期间若再收到新推送，在当前同步结束后自动补跑一次，保证不漏最终状态；
- 日志与状态结构绝不记录秘钥或手机号。
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config, db, sync_job

log = logging.getLogger("lanxin_contacts.webhook")

DEFAULT_DEBOUNCE_SECONDS = 15.0
DEFAULT_MAX_WAIT_SECONDS = 45.0


def configured_webhook_token(explicit: str | None = None) -> str:
    if explicit is not None:
        return str(explicit).strip()
    return (os.getenv("CONTACTS_BITABLE_WEBHOOK_TOKEN") or "").strip()


def configured_debounce_seconds(explicit: float | None = None) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (os.getenv("CONTACTS_BITABLE_WEBHOOK_DEBOUNCE") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_DEBOUNCE_SECONDS


def extract_request_token(headers: Any) -> str:
    direct = str(headers.get("X-Webhook-Token") or "").strip()
    if direct:
        return direct
    auth = str(headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def verify_webhook_token(provided: str, expected: str) -> bool:
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


SyncRunner = Callable[[Path, Path, dict[str, Any]], dict[str, Any]]


def _default_sync_runner(db_file: Path, export_file: Path, meta: dict[str, Any]) -> dict[str, Any]:
    conn = db.connect(db_file)
    try:
        res = sync_job.sync_from_bitable(
            conn,
            export_out=export_file,
            do_export=True,
            actor="bitable-webhook",
        )
        return {
            "source_count": res.get("source_count", 0),
            "added_count": res.get("added_count", 0),
            "updated_count": res.get("updated_count", 0),
            "restored_count": res.get("restored_count", 0),
            "retired_count": res.get("retired_count", 0),
            "unchanged_count": res.get("unchanged_count", 0),
            "retire_guard_triggered": bool(res.get("retire_guard_triggered")),
        }
    finally:
        conn.close()


class BitableWebhookScheduler:
    """进程内防抖 + 单飞后台同步调度器。"""

    def __init__(
        self,
        db_file: Path,
        export_file: Path,
        *,
        debounce_seconds: float | None = None,
        max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
        sync_runner: SyncRunner | None = None,
    ) -> None:
        self.db_file = Path(db_file)
        self.export_file = Path(export_file)
        self.debounce_seconds = configured_debounce_seconds(debounce_seconds)
        self.max_wait_seconds = max(self.debounce_seconds, float(max_wait_seconds))
        self._runner: SyncRunner = sync_runner or _default_sync_runner

        self._lock = threading.Lock()
        self._idle_event = threading.Event()
        self._idle_event.set()
        self._timer: threading.Timer | None = None
        self._running = False
        self._rerun_requested = False
        self._burst_started_at: float | None = None
        self._pending_events = 0
        self._total_received = 0
        self._total_runs = 0
        self._last_event_at = ""
        self._last_event_meta: dict[str, Any] = {}
        self._last_run_at = ""
        self._last_result: dict[str, Any] | None = None
        self._last_error = ""

    def schedule(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = _sanitize_payload(payload)
        now_mono = time.monotonic()
        now_str = config.now_beijing()
        with self._lock:
            self._total_received += 1
            self._pending_events += 1
            self._last_event_at = now_str
            self._last_event_meta = meta
            self._idle_event.clear()

            if self._running:
                self._rerun_requested = True
                return {
                    "status": "queued_rerun",
                    "debounce_seconds": self.debounce_seconds,
                    "pending_events": self._pending_events,
                }

            if self._burst_started_at is None:
                self._burst_started_at = now_mono

            elapsed = now_mono - self._burst_started_at
            remaining_cap = max(0.0, self.max_wait_seconds - elapsed)
            delay = min(self.debounce_seconds, remaining_cap)

            if self._timer is not None:
                self._timer.cancel()
            t = threading.Timer(delay, self._run_worker)
            t.daemon = True
            self._timer = t
            t.start()
            return {
                "status": "scheduled",
                "debounce_seconds": round(delay, 3),
                "pending_events": self._pending_events,
            }

    def _run_worker(self) -> None:
        while True:
            with self._lock:
                self._timer = None
                self._running = True
                self._rerun_requested = False
                self._burst_started_at = None
                batch_events = self._pending_events
                self._pending_events = 0
                meta = dict(self._last_event_meta)

            run_err = ""
            run_res: dict[str, Any] | None = None
            try:
                run_res = self._runner(self.db_file, self.export_file, meta)
                log.info(
                    "bitable webhook sync ok (coalesced=%d): %s",
                    batch_events,
                    run_res,
                )
            except Exception as exc:  # noqa: BLE001
                run_err = f"{type(exc).__name__}: {exc}"
                log.exception("bitable webhook sync failed (coalesced=%d)", batch_events)

            finished_at = config.now_beijing()
            with self._lock:
                self._total_runs += 1
                self._last_run_at = finished_at
                if run_err:
                    self._last_error = run_err[:300]
                else:
                    self._last_error = ""
                    self._last_result = run_res
                if self._rerun_requested:
                    # 同步期间收到新变更，延迟一个防抖窗口补跑，不阻塞当前锁
                    self._running = False
                    self._rerun_requested = False
                    self._burst_started_at = time.monotonic()
                    t = threading.Timer(self.debounce_seconds, self._run_worker)
                    t.daemon = True
                    self._timer = t
                    t.start()
                    return
                self._running = False
                if self._timer is None and self._pending_events == 0:
                    self._idle_event.set()
                return

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "pending_timer": self._timer is not None,
                "pending_events": self._pending_events,
                "total_received": self._total_received,
                "total_runs": self._total_runs,
                "debounce_seconds": self.debounce_seconds,
                "last_event_at": self._last_event_at,
                "last_event": dict(self._last_event_meta),
                "last_run_at": self._last_run_at,
                "last_result": dict(self._last_result) if isinstance(self._last_result, dict) else None,
                "last_error": self._last_error,
            }

    def wait_idle(self, timeout: float = 5.0) -> bool:
        return self._idle_event.wait(timeout=timeout)


def _sanitize_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    keep = ("source", "event", "table", "record_id", "store_code", "store_name")
    out: dict[str, Any] = {}
    for k in keep:
        v = payload.get(k)
        if v is not None and str(v).strip():
            out[k] = str(v).strip()[:120]
    return out
