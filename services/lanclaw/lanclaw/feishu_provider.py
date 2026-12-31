"""LanClaw 统一飞书执行器（封装 IM 文本/卡片/文件/群消息/群机器人/卡片更新与飞书待办 Task v2）。"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Sequence

from lanxin_auth.feishu_todo import FeishuTodoClient, FeishuTodoResult
from lanxin_auth.lanclaw import (
    build_card_action_blocks,
    build_feishu_card,
    format_buttons_fallback_text,
    normalize_card_buttons,
    normalize_mobile,
)

from . import config, db

logger = logging.getLogger("lanclaw.feishu_provider")

BASE_URL = "https://open.feishu.cn/open-apis"
_TOKEN_INVALID_CODES = frozenset({99991661, 99991663, 99991664, 99991668})

_lock = threading.Lock()
_token_cache: dict[str, tuple[str, float]] = {}
_brand_icon_cache: dict[str, str] = {}
_brand_icon_fail_until: dict[str, float] = {}

_MIME_BY_EXT = {
    "xlsx": ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "xls": ("xlsx", "application/vnd.ms-excel"),
    "pdf": ("pdf", "application/pdf"),
    "docx": ("docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "doc": ("docx", "application/msword"),
    "pptx": ("pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "csv": ("stream", "text/csv"),
}


class FeishuProviderError(RuntimeError):
    def __init__(self, message: str, *, code: int | None = None, http_status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def clear_token_cache() -> None:
    with _lock:
        _token_cache.clear()


def clear_brand_icon_cache() -> None:
    with _lock:
        _brand_icon_cache.clear()
        _brand_icon_fail_until.clear()


class FeishuProvider:
    """LanClaw 服务端直接对接飞书开放平台（内部禁用客户端递归代理）。"""

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        *,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
    ) -> None:
        if app_id is None and app_secret is None:
            app_id, app_secret = config.feishu_credentials()
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.base_url = (base_url or BASE_URL).rstrip("/")
        self.timeout = float(timeout)

    @property
    def is_configured(self) -> bool:
        return bool(self.app_id and self.app_secret)

    def _json_req(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            code_val: int | None = None
            msg_val = detail[:240]
            try:
                err_obj = json.loads(detail)
                if isinstance(err_obj, dict):
                    if err_obj.get("code") is not None:
                        code_val = int(err_obj["code"])
                    msg_val = str(err_obj.get("msg") or msg_val)
            except Exception:  # noqa: BLE001
                pass
            raise FeishuProviderError(
                f"飞书接口 HTTP {exc.code}: {msg_val}",
                code=code_val,
                http_status=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise FeishuProviderError(f"飞书网络连接异常: {exc.reason}") from exc

        parsed = json.loads(raw) if raw.strip() else {}
        code = int(parsed.get("code") or 0)
        if code != 0:
            msg = str(parsed.get("msg") or parsed)
            raise FeishuProviderError(f"飞书返回错误({code}): {msg}", code=code, http_status=200)
        return parsed

    def get_tenant_token(self, *, force_refresh: bool = False) -> str:
        if not self.is_configured:
            raise FeishuProviderError("未配置 LanClaw 飞书应用凭据")
        cache_key = f"{self.base_url}|{self.app_id}"
        if not force_refresh:
            with _lock:
                hit = _token_cache.get(cache_key)
                if hit and hit[1] > time.time():
                    return hit[0]
        data = self._json_req(
            "POST",
            f"{self.base_url}/auth/v3/tenant_access_token/internal",
            payload={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=15.0,
        )
        tok = str(data.get("tenant_access_token") or "").strip()
        if not tok:
            raise FeishuProviderError("飞书未返回访问令牌")
        exp = time.time() + int(data.get("expire") or 7200) - 240
        with _lock:
            _token_cache[cache_key] = (tok, exp)
        return tok

    def _authed_req(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"
        last_err: Exception | None = None
        for attempt in range(2):
            token = self.get_tenant_token(force_refresh=(attempt == 1))
            try:
                return self._json_req(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    payload=payload,
                    timeout=timeout,
                )
            except FeishuProviderError as exc:
                last_err = exc
                if attempt == 0 and (exc.http_status == 401 or exc.code in _TOKEN_INVALID_CODES):
                    continue
                raise
        assert last_err is not None
        raise last_err

    def resolve_phones(self, conn: sqlite3.Connection, phones: Sequence[str], *, use_cache: bool = True) -> dict[str, str]:
        from . import directory as dir_mod

        clean: list[str] = []
        seen: set[str] = set()
        for p in phones:
            d = normalize_mobile(p)
            if len(d) == 11 and d.startswith("1") and d not in seen:
                seen.add(d)
                clean.append(d)
        if not clean:
            return {}
        out: dict[str, str] = {}
        missing: list[str] = []
        if use_cache:
            placeholders = ",".join("?" for _ in clean)
            rows = conn.execute(
                f"SELECT phone, open_id FROM phone_cache WHERE phone IN ({placeholders})",
                tuple(clean),
            ).fetchall()
            cached = {str(r["phone"]): str(r["open_id"]) for r in rows if r["open_id"]}
            for ph in clean:
                if ph in cached:
                    out[ph] = cached[ph]
                else:
                    missing.append(ph)
        else:
            missing = list(clean)

        # 优先查统一内部人员目录（store_directory / contacts.sqlite3 / 各系统 recipients / phone_open_ids）
        if missing:
            staff_dir = dir_mod.load_directory(conn)
            still_missing: list[str] = []
            for ph in missing:
                hit = staff_dir.by_phone.get(ph)
                oid = str((hit or {}).get("open_id") or "").strip()
                if oid:
                    out[ph] = oid
                    dir_mod.upsert_phone_cache(conn, ph, oid, str((hit or {}).get("name") or ""))
                else:
                    still_missing.append(ph)
            missing = still_missing

        if not missing or not self.is_configured:
            return out

        staff_dir = dir_mod.load_directory(conn)
        now_str = config.beijing_now_str()
        for idx in range(0, len(missing), 50):
            chunk = missing[idx : idx + 50]
            data = self._authed_req(
                "POST",
                "/contact/v3/users/batch_get_id",
                params={"user_id_type": "open_id"},
                payload={"mobiles": chunk, "emails": [], "include_resigned": False},
                timeout=15.0,
            )
            found_in_chunk: set[str] = set()
            with conn:
                for item in (data.get("data") or {}).get("user_list") or []:
                    d = normalize_mobile(item.get("mobile"))
                    oid = str(item.get("user_id") or item.get("open_id") or "").strip()
                    if d and oid:
                        out[d] = oid
                        found_in_chunk.add(d)
                        nm = str((staff_dir.by_phone.get(d) or {}).get("name") or "")
                        conn.execute(
                            """
                            INSERT INTO phone_cache(phone, open_id, name, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(phone) DO UPDATE SET
                                open_id = excluded.open_id,
                                name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE phone_cache.name END,
                                updated_at = excluded.updated_at
                            """,
                            (d, oid, nm, now_str),
                        )

            # 对首次未命中的手机号自动重试 +86 前缀格式
            retry_chunk = [ph for ph in chunk if ph not in found_in_chunk]
            if retry_chunk:
                try:
                    data_86 = self._authed_req(
                        "POST",
                        "/contact/v3/users/batch_get_id",
                        params={"user_id_type": "open_id"},
                        payload={"mobiles": [f"+86{ph}" for ph in retry_chunk], "emails": [], "include_resigned": False},
                        timeout=15.0,
                    )
                    with conn:
                        for item in (data_86.get("data") or {}).get("user_list") or []:
                            d = normalize_mobile(item.get("mobile"))
                            oid = str(item.get("user_id") or item.get("open_id") or "").strip()
                            if d and oid:
                                out[d] = oid
                                nm = str((staff_dir.by_phone.get(d) or {}).get("name") or "")
                                conn.execute(
                                    """
                                    INSERT INTO phone_cache(phone, open_id, name, updated_at)
                                    VALUES (?, ?, ?, ?)
                                    ON CONFLICT(phone) DO UPDATE SET
                                        open_id = excluded.open_id,
                                        name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE phone_cache.name END,
                                        updated_at = excluded.updated_at
                                    """,
                                    (d, oid, nm, now_str),
                                )
                except Exception:  # noqa: BLE001
                    pass
        return out

    def batch_get_open_ids_by_phones(self, phones: Sequence[str]) -> dict[str, str]:
        """直接调用飞书 `contact/v3/users/batch_get_id` 权威验真手机号 -> open_id（不读本地缓存）。"""
        clean: list[str] = []
        seen: set[str] = set()
        for p in phones:
            d = normalize_mobile(p)
            if len(d) == 11 and d.startswith("1") and d not in seen:
                seen.add(d)
                clean.append(d)
        if not clean or not self.is_configured:
            return {}
        out: dict[str, str] = {}
        for idx in range(0, len(clean), 50):
            chunk = clean[idx : idx + 50]
            data = self._authed_req(
                "POST",
                "/contact/v3/users/batch_get_id",
                params={"user_id_type": "open_id"},
                payload={"mobiles": chunk, "emails": [], "include_resigned": False},
                timeout=15.0,
            )
            found_in_chunk: set[str] = set()
            for item in (data.get("data") or {}).get("user_list") or []:
                d = normalize_mobile(item.get("mobile"))
                oid = str(item.get("user_id") or item.get("open_id") or "").strip()
                if d and oid:
                    out[d] = oid
                    found_in_chunk.add(d)
            retry_chunk = [ph for ph in chunk if ph not in found_in_chunk]
            if retry_chunk:
                try:
                    data_86 = self._authed_req(
                        "POST",
                        "/contact/v3/users/batch_get_id",
                        params={"user_id_type": "open_id"},
                        payload={"mobiles": [f"+86{ph}" for ph in retry_chunk], "emails": [], "include_resigned": False},
                        timeout=15.0,
                    )
                    for item in (data_86.get("data") or {}).get("user_list") or []:
                        d = normalize_mobile(item.get("mobile"))
                        oid = str(item.get("user_id") or item.get("open_id") or "").strip()
                        if d and oid:
                            out[d] = oid
                except Exception:  # noqa: BLE001
                    pass
        return out

    def upload_image(
        self,
        image_bytes: bytes,
        *,
        filename: str = "icon-180.png",
        image_type: str = "message",
    ) -> str:
        """上传图片至飞书 `POST /open-apis/im/v1/images`，返回 `image_key`。"""
        if not image_bytes:
            raise FeishuProviderError("图片内容为空")
        ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "png")
        mime = {
            "png": "image/png",
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "webp": "image/webp",
            "gif": "image/gif",
        }.get(ext, "image/png")
        boundary = f"----lanclawimg{uuid.uuid4().hex}"
        body = b"".join(
            [
                f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"\r\n\r\n{image_type}\r\n'.encode("utf-8"),
                (
                    f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{filename}"\r\n'
                    f"Content-Type: {mime}\r\n\r\n"
                ).encode("utf-8")
                + image_bytes
                + b"\r\n",
                f"--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        last_err: Exception | None = None
        for attempt in range(2):
            token = self.get_tenant_token(force_refresh=(attempt == 1))
            req = urllib.request.Request(
                f"{self.base_url}/im/v1/images",
                data=body,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    uploaded = json.loads(resp.read().decode("utf-8", errors="replace"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                if attempt == 0 and exc.code == 401:
                    last_err = exc
                    continue
                raise FeishuProviderError(f"上传图片 HTTP {exc.code}: {detail[:200]}", http_status=exc.code) from exc
            except Exception as exc:  # noqa: BLE001
                raise FeishuProviderError(f"上传图片异常: {exc}") from exc
            code = int(uploaded.get("code") or 0)
            if code != 0:
                if attempt == 0 and code in _TOKEN_INVALID_CODES:
                    last_err = FeishuProviderError(f"上传图片返回错误({code})", code=code)
                    continue
                raise FeishuProviderError(f"上传图片失败({code}): {uploaded.get('msg') or uploaded}", code=code)
            image_key = str((uploaded.get("data") or {}).get("image_key") or "").strip()
            if not image_key:
                raise FeishuProviderError("上传图片未返回 image_key")
            return image_key
        assert last_err is not None
        raise last_err

    def ensure_brand_icon_key(
        self,
        conn: sqlite3.Connection | None = None,
        *,
        icon_path: str | Path | None = None,
    ) -> str:
        """读取本地云驰蓝标 `ds/brand/icon-180.png` 上传一次并缓存到进程内存与 `kv_cache`，失败时平滑返回空串。"""
        kv_key = f"brand_icon_image_key:{self.app_id or 'default'}"
        with _lock:
            mem_hit = _brand_icon_cache.get(kv_key)
            if mem_hit:
                return mem_hit
            fail_until = _brand_icon_fail_until.get(kv_key, 0.0)
            if fail_until > time.monotonic():
                return ""

        if conn is not None:
            try:
                db_hit = db.get_kv(conn, kv_key).strip()
                if db_hit:
                    with _lock:
                        _brand_icon_cache[kv_key] = db_hit
                    return db_hit
            except Exception:  # noqa: BLE001
                pass

        if not self.is_configured:
            return ""

        target_path = Path(icon_path) if icon_path is not None else (config.DS_DIR / "brand" / "icon-180.png")
        if not target_path.is_file():
            return ""

        try:
            image_key = self.upload_image(
                target_path.read_bytes(),
                filename=target_path.name,
                image_type="message",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ensure_brand_icon_key failed (non-fatal): %s", exc)
            with _lock:
                _brand_icon_fail_until[kv_key] = time.monotonic() + 60.0
            return ""

        with _lock:
            _brand_icon_cache[kv_key] = image_key
            _brand_icon_fail_until.pop(kv_key, None)
        if conn is not None:
            try:
                db.set_kv(conn, kv_key, image_key)
            except Exception:  # noqa: BLE001
                pass
        return image_key

    def get_user_profile(
        self,
        open_id: str,
        *,
        conn: sqlite3.Connection | None = None,
        phone: str = "",
    ) -> dict[str, Any]:
        """调用飞书 contact/v3/users/{open_id} 读取员工真实姓名，并顺手回填 phone_cache。"""
        oid = str(open_id or "").strip()
        if not oid:
            return {"open_id": "", "name": "", "user": {}}
        if not self.is_configured:
            return {"open_id": oid, "name": "", "user": {}}
        encoded = urllib.parse.quote(oid, safe="")
        data = self._authed_req(
            "GET",
            f"/contact/v3/users/{encoded}",
            params={"user_id_type": "open_id"},
            timeout=15.0,
        )
        user = (data.get("data") or {}).get("user") or {}
        if not isinstance(user, dict):
            user = {}
        name = str(user.get("name") or "").strip()[:60]
        clean_ph = normalize_mobile(phone)
        if conn is not None and len(clean_ph) == 11 and clean_ph.startswith("1") and name:
            now_str = config.beijing_now_str()
            with conn:
                conn.execute(
                    """
                    INSERT INTO phone_cache(phone, open_id, name, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        open_id = excluded.open_id,
                        name = excluded.name,
                        updated_at = excluded.updated_at
                    """,
                    (clean_ph, oid, name, now_str),
                )
        return {"open_id": oid, "name": name, "user": user}

    def send_im_message(
        self,
        receive_id: str,
        *,
        receive_id_type: str = "open_id",
        msg_type: str = "text",
        content_obj: dict[str, Any],
    ) -> dict[str, Any]:
        rid = str(receive_id or "").strip()
        if not rid:
            raise FeishuProviderError("接收人标识为空")
        data = self._authed_req(
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            payload={
                "receive_id": rid,
                "msg_type": msg_type,
                "content": json.dumps(content_obj, ensure_ascii=False),
            },
            timeout=20.0,
        )
        return data.get("data") or {}

    def upload_and_send_file(
        self,
        receive_id: str,
        *,
        file_name: str,
        file_bytes: bytes,
        receive_id_type: str = "open_id",
    ) -> dict[str, Any]:
        ext = (file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "xlsx")
        file_type, mime = _MIME_BY_EXT.get(ext, ("stream", "application/octet-stream"))
        boundary = f"----lanclaw{uuid.uuid4().hex}"
        chunks = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="file_type"\r\n\r\n{file_type}\r\n'.encode("utf-8"),
            f'--{boundary}\r\nContent-Disposition: form-data; name="file_name"\r\n\r\n{file_name}\r\n'.encode("utf-8"),
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
            + file_bytes
            + b"\r\n",
            f"--{boundary}--\r\n".encode("utf-8"),
        ]
        body = b"".join(chunks)
        token = self.get_tenant_token()
        req = urllib.request.Request(
            f"{self.base_url}/im/v1/files",
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60.0) as resp:
                uploaded = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            raise FeishuProviderError(f"上传附件失败: {exc}") from exc
        if int(uploaded.get("code") or 0) != 0:
            raise FeishuProviderError(f"上传附件失败: {uploaded.get('msg') or uploaded}")
        file_key = str((uploaded.get("data") or {}).get("file_key") or "").strip()
        if not file_key:
            raise FeishuProviderError("上传附件未返回文件凭证")
        return self.send_im_message(
            receive_id,
            receive_id_type=receive_id_type,
            msg_type="file",
            content_obj={"file_key": file_key},
        )

    def patch_card(self, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
        mid = str(message_id or "").strip()
        if not mid:
            raise FeishuProviderError("消息标识为空")
        encoded = urllib.parse.quote(mid, safe="")
        data = self._authed_req(
            "PATCH",
            f"/im/v1/messages/{encoded}",
            payload={"content": json.dumps(card, ensure_ascii=False)},
            timeout=15.0,
        )
        return data.get("data") or {}

    def post_webhook(self, webhook_url: str, card_or_payload: dict[str, Any]) -> dict[str, Any]:
        url = str(webhook_url or "").strip()
        if not url:
            raise FeishuProviderError("群机器人地址为空")
        if "msg_type" in card_or_payload:
            payload = card_or_payload
        else:
            payload = {"msg_type": "interactive", "card": card_or_payload}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise FeishuProviderError(f"群机器人 HTTP {exc.code}: {detail[:200]}") from exc
        except Exception as exc:  # noqa: BLE001
            raise FeishuProviderError(f"群机器人发送异常: {exc}") from exc
        parsed = json.loads(raw) if raw.strip() else {}
        ok = int(parsed.get("code", 0) or 0) == 0 and int(parsed.get("StatusCode", 0) or 0) == 0
        if not ok:
            raise FeishuProviderError(f"群机器人返回失败: {parsed.get('msg') or parsed}")
        return parsed

    def execute_todo(self, todo_spec: dict[str, Any], *, dry_run: bool = False) -> FeishuTodoResult:
        """在服务端本地直接执行飞书 Task v2，确保不递归回弹 LanClaw 客户端。"""
        prev = os.environ.get("_LANCLAW_SERVER_INTERNAL")
        os.environ["_LANCLAW_SERVER_INTERNAL"] = "1"
        try:
            client = FeishuTodoClient(
                self.app_id,
                self.app_secret,
                enabled=True,
                dry_run=dry_run,
                base_url=self.base_url,
            )
            action = str(todo_spec.get("action") or "create").strip().lower()
            if action == "delete":
                guid = str(todo_spec.get("task_guid") or todo_spec.get("existing_task_guid") or "").strip()
                return client.delete_todo(guid)
            if action == "complete":
                guid = str(todo_spec.get("task_guid") or todo_spec.get("existing_task_guid") or "").strip()
                return client.complete_todo(guid)
            if action == "update" and todo_spec.get("task_guid") and not todo_spec.get("assignee_open_ids"):
                return client.update_todo(
                    str(todo_spec["task_guid"]),
                    summary=todo_spec.get("summary"),
                    description=todo_spec.get("description"),
                    due_at=todo_spec.get("due_at"),
                    is_all_day=bool(todo_spec.get("is_all_day", False)),
                )
            if action in ("upsert", "update"):
                return client.upsert_todo(
                    str(todo_spec.get("existing_task_guid") or todo_spec.get("task_guid") or ""),
                    summary=str(todo_spec.get("summary") or ""),
                    assignee_open_ids=list(todo_spec.get("assignee_open_ids") or []),
                    follower_open_ids=list(todo_spec.get("follower_open_ids") or []),
                    description=str(todo_spec.get("description") or ""),
                    due_at=todo_spec.get("due_at"),
                    is_all_day=bool(todo_spec.get("is_all_day", False)),
                    origin_name=str(todo_spec.get("origin_name") or ""),
                    origin_url=str(todo_spec.get("origin_url") or ""),
                    origin_title=str(todo_spec.get("origin_title") or "前往处理"),
                    action_url=str(todo_spec.get("action_url") or ""),
                    action_label=str(todo_spec.get("action_label") or ""),
                    event_type=str(todo_spec.get("event_type") or ""),
                    system=str(todo_spec.get("system") or ""),
                    dedup_key=str(todo_spec.get("dedup_key") or ""),
                    mode=int(todo_spec.get("mode") or 2),
                    reminder_minutes=todo_spec.get("reminder_minutes"),
                )
            return client.create_todo(
                summary=str(todo_spec.get("summary") or ""),
                assignee_open_ids=list(todo_spec.get("assignee_open_ids") or []),
                follower_open_ids=list(todo_spec.get("follower_open_ids") or []),
                description=str(todo_spec.get("description") or ""),
                due_at=todo_spec.get("due_at"),
                is_all_day=bool(todo_spec.get("is_all_day", False)),
                origin_name=str(todo_spec.get("origin_name") or ""),
                origin_url=str(todo_spec.get("origin_url") or ""),
                origin_title=str(todo_spec.get("origin_title") or "前往处理"),
                action_url=str(todo_spec.get("action_url") or ""),
                action_label=str(todo_spec.get("action_label") or ""),
                event_type=str(todo_spec.get("event_type") or ""),
                system=str(todo_spec.get("system") or ""),
                dedup_key=str(todo_spec.get("dedup_key") or ""),
                mode=int(todo_spec.get("mode") or 2),
                reminder_minutes=todo_spec.get("reminder_minutes"),
            )
        finally:
            if prev is None:
                os.environ.pop("_LANCLAW_SERVER_INTERNAL", None)
            else:
                os.environ["_LANCLAW_SERVER_INTERNAL"] = prev

    def delete_todo(self, task_guid: str, *, dry_run: bool = False) -> FeishuTodoResult:
        """在服务端直接调用飞书 Task v2 DELETE 删除指定待办（404/1470404 幂等成功）。"""
        return self.execute_todo({"action": "delete", "task_guid": task_guid}, dry_run=dry_run)


class SandboxFeishuProvider(FeishuProvider):
    """零外部依赖本地沙盒执行器：无需真实飞书凭证即可完整跑通卡片投递、待办创建与完成闭环。"""

    def __init__(self) -> None:
        super().__init__(app_id="cli_demo_lanclaw_app", app_secret="demo_sandbox_secret")

    @property
    def is_configured(self) -> bool:
        return True

    def get_tenant_token(self, *, force_refresh: bool = False) -> str:
        del force_refresh
        return "t-demo-sandbox-tenant-token"

    def resolve_phones(self, conn: sqlite3.Connection, phones: Sequence[str], *, use_cache: bool = True) -> dict[str, str]:
        import hashlib
        out: dict[str, str] = {}
        for raw in phones:
            m = normalize_mobile(raw)
            if not m:
                continue
            oid = "ou_demo_" + hashlib.sha256(m.encode("utf-8")).hexdigest()[:16]
            out[m] = oid
        return out

    def batch_get_open_ids_by_phones(self, phones: Sequence[str]) -> dict[str, str]:
        import hashlib
        out: dict[str, str] = {}
        for raw in phones:
            m = normalize_mobile(raw)
            if m:
                out[m] = "ou_demo_" + hashlib.sha256(m.encode("utf-8")).hexdigest()[:16]
        return out

    def upload_image(self, image_bytes: bytes, *, filename: str = "image.png", image_type: str = "message") -> str:
        del image_bytes, filename, image_type
        return f"img_demo_{uuid.uuid4().hex[:12]}"

    def ensure_brand_icon_key(self, conn: sqlite3.Connection, *, icon_path: Path | None = None) -> str:
        del conn, icon_path
        return "img_demo_lanxin_brand"

    def get_user_profile(self, open_id: str, *, conn: sqlite3.Connection | None = None, phone: str = "") -> dict[str, Any]:
        del conn, phone
        return {"open_id": open_id, "name": "云驰运营成员", "sandbox": True}

    def send_im_message(
        self,
        receive_id: str,
        *,
        receive_id_type: str = "open_id",
        msg_type: str = "interactive",
        content_obj: dict[str, Any] | str,
    ) -> dict[str, Any]:
        del receive_id_type, content_obj
        return {
            "message_id": f"om_demo_{uuid.uuid4().hex[:16]}",
            "receive_id": receive_id,
            "msg_type": msg_type,
            "sandbox": True,
        }

    def upload_and_send_file(
        self,
        receive_id: str,
        *,
        file_name: str,
        file_bytes: bytes,
        receive_id_type: str = "open_id",
    ) -> dict[str, Any]:
        del file_bytes, receive_id_type
        return {
            "message_id": f"om_demo_file_{uuid.uuid4().hex[:12]}",
            "file_key": f"file_demo_{uuid.uuid4().hex[:12]}",
            "receive_id": receive_id,
            "file_name": file_name,
            "sandbox": True,
        }

    def patch_card(self, message_id: str, card: dict[str, Any]) -> dict[str, Any]:
        del card
        return {"code": 0, "message_id": message_id, "sandbox": True}

    def post_webhook(self, webhook_url: str, card_or_payload: dict[str, Any]) -> dict[str, Any]:
        del webhook_url, card_or_payload
        return {"code": 0, "StatusCode": 0, "sandbox": True}

    def execute_todo(self, todo_spec: dict[str, Any], *, dry_run: bool = False) -> FeishuTodoResult:
        del dry_run
        guid = str(todo_spec.get("task_guid") or todo_spec.get("existing_task_guid") or f"task_demo_{uuid.uuid4().hex[:14]}")
        action = str(todo_spec.get("action") or "create").strip().lower()
        return FeishuTodoResult(
            ok=True,
            task_guid=guid,
            status="completed" if action == "complete" else ("deleted" if action == "delete" else "created"),
            detail="sandbox",
        )
