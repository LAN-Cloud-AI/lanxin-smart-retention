"""监听兰芯联络人快照变更，自动轻量同步在网门店与大区分群并刷新 store_groups.json。

性能与安全特性：
- 仅比较 `store_directory.json` / `contacts.sqlite3` 的 `(mtime_ns, size)`，无变更时开销为微秒级 stat；
- 变更时加进程内锁 + 跨进程 `flock`，只执行轻量 `engine.sync_contacts` + 原子重导出 `store_groups.json`；
- 失败时只记录告警日志，不阻断页面正常浏览。
"""

from __future__ import annotations

import fcntl
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import config, db, engine, export

log = logging.getLogger("lanxin_groups.watcher")


def _contacts_signature() -> tuple[tuple[str, int, int], ...]:
    sig: list[tuple[str, int, int]] = []
    for p in (config.contacts_export_path(), config.contacts_db_path()):
        if p is None:
            continue
        try:
            st = os.stat(p)
            sig.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(sig)


class ContactsAutoSyncer:
    """按联络人快照 mtime 自动触发轻量门店同步与 store_groups.json 导出。"""

    def __init__(
        self,
        db_file: Path,
        export_file: Path,
        *,
        min_check_interval: float = 2.0,
    ) -> None:
        self.db_file = Path(db_file)
        self.export_file = Path(export_file)
        self.min_check_interval = max(0.0, float(min_check_interval))
        self._lock = threading.Lock()
        self._last_checked_at = 0.0
        self._last_sig: tuple[tuple[str, int, int], ...] = ()
        self._sync_count = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def check_and_sync(self, *, force: bool = False) -> bool:
        if os.getenv("GROUPS_AUTO_WATCH_CONTACTS", "1").strip().lower() in ("0", "false", "no", "off"):
            return False
        now_mono = time.monotonic()
        with self._lock:
            if not force and (now_mono - self._last_checked_at) < self.min_check_interval:
                return False
            self._last_checked_at = now_mono
            sig = _contacts_signature()
            if not sig:
                return False
            if not force and sig == self._last_sig:
                return False

            # 先记录已尝试的签名，若同步成功则保持，避免高频重复报错
            prev_sig = self._last_sig
            try:
                changed = self._run_sync_locked(sig)
                self._last_sig = sig
                if changed:
                    self._sync_count += 1
                return changed
            except Exception:  # noqa: BLE001
                log.exception("auto sync from lanxin-contacts failed")
                self._last_sig = prev_sig
                return False

    def _run_sync_locked(self, sig: tuple[tuple[str, int, int], ...]) -> bool:
        sig_key = "|".join(f"{p}:{m}:{s}" for p, m, s in sig)
        lock_path = self.db_file.parent / f".{self.db_file.name}.contacts-sync.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a", encoding="utf-8") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            conn = db.connect(self.db_file)
            try:
                saved = db.get_meta(conn, "contacts_auto_sig", "")
                if saved == sig_key and self.export_file.is_file():
                    return False
                res = engine.sync_contacts(conn)
                with conn:
                    db.set_meta(conn, "contacts_auto_sig", sig_key)
                ok, err = export.try_export_payload(conn, self.export_file)
                if not ok:
                    log.warning("auto sync re-export failed: %s", err)
                else:
                    log.info(
                        "auto synced contacts -> groups (active=%s, retired=%s)",
                        res.get("active", 0),
                        res.get("retired", 0),
                    )
                return True
            finally:
                conn.close()

    def start_background(self, *, interval_seconds: float = 5.0) -> None:
        if os.getenv("GROUPS_AUTO_WATCH_CONTACTS", "1").strip().lower() in ("0", "false", "no", "off"):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        interval = max(1.0, float(interval_seconds))
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.check_and_sync()
                except Exception:  # noqa: BLE001
                    log.exception("contacts watcher loop error")
                self._stop_event.wait(interval)

        t = threading.Thread(target=_loop, name="lanxin_groups-contacts-watcher", daemon=True)
        t.start()
        self._thread = t

    def stop_background(self) -> None:
        self._stop_event.set()
