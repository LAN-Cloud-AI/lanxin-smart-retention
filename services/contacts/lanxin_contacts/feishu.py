"""飞书 LanClaw 客户端：手机号 → open_id 解析、多维表格读取、IM 卡片/文本发送。

约束：
- 手机号解析与 IM 提醒固定走 LanClaw 应用凭据（`CONTACTS_FEISHU_APP_ID` / `APP_ID`），
  不跨应用混用 `open_id`。
- 多维表格读取默认复用 LanClaw 应用凭据；若需隔离权限，可配置独立环境变量
  `CONTACTS_SOURCE_FEISHU_APP_ID` / `CONTACTS_SOURCE_FEISHU_APP_SECRET`（未配置时自动回退 LanClaw）。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Sequence

from . import config

BASE_URL = "https://open.feishu.cn/open-apis"

_TOKEN_INVALID_CODES = frozenset({99991661, 99991663, 99991668})

_lock = threading.Lock()
_token_cache: dict[str, Any] = {"token": "", "expires_at": 0.0, "app_id": ""}
_token_cache_by_app: dict[str, dict[str, Any]] = {}


class FeishuAPIError(RuntimeError):
    """飞书 OpenAPI 请求失败（HTTP 错误或业务错误码非 0）。"""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        http_status: int | None = None,
        msg: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.msg = msg


def feishu_enabled() -> bool:
    app_id, app_secret = config.feishu_credentials()
    return bool(app_id and app_secret)


def source_feishu_credentials() -> tuple[str, str]:
    """读取源多维表格专用的飞书凭据；未配置时自动回退到 LanClaw 凭据。"""
    src_id = os.getenv("CONTACTS_SOURCE_FEISHU_APP_ID", "").strip()
    src_secret = os.getenv("CONTACTS_SOURCE_FEISHU_APP_SECRET", "").strip()
    if src_id and src_secret:
        return src_id, src_secret
    return config.feishu_credentials()


def source_feishu_enabled() -> bool:
    app_id, app_secret = source_feishu_credentials()
    return bool(app_id and app_secret)


def using_separate_source_app() -> bool:
    """源多维表格是否使用了独立于 LanClaw 的应用凭据（独立应用不可复用其 open_id）。"""
    src_id, src_secret = source_feishu_credentials()
    hc_id, _ = config.feishu_credentials()
    return bool(src_id and src_secret and hc_id and src_id != hc_id)


def _normalize_mobile(phone: Any) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def _json_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    payload: dict[str, Any] | None = None,
    timeout: float = 12.0,
) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        code: int | None = None
        msg = ""
        try:
            err_json = json.loads(detail)
            if isinstance(err_json, dict):
                raw_code = err_json.get("code")
                if raw_code is not None:
                    code = int(raw_code)
                msg = str(err_json.get("msg") or "")
        except Exception:  # noqa: BLE001
            pass
        raise FeishuAPIError(
            f"飞书 HTTP {exc.code}: {detail[:200]}",
            code=code,
            http_status=exc.code,
            msg=msg or detail[:200],
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"飞书网络异常: {exc.reason}") from exc
    parsed = json.loads(body) if body else {}
    code_val = int(parsed.get("code") or 0)
    if code_val != 0:
        msg = str(parsed.get("msg") or parsed)
        raise FeishuAPIError(
            f"飞书接口错误({code_val}): {msg}",
            code=code_val,
            http_status=200,
            msg=msg,
        )
    return parsed


def get_tenant_token_for(
    app_id: str,
    app_secret: str,
    *,
    force_refresh: bool = False,
    base_url: str = BASE_URL,
    timeout: float = 12.0,
) -> str:
    app_id = (app_id or "").strip()
    app_secret = (app_secret or "").strip()
    if not app_id or not app_secret:
        raise RuntimeError("未配置飞书 APP_ID / APP_SECRET")
    cache_key = f"{base_url.rstrip('/')}|{app_id}"
    with _lock:
        entry = _token_cache_by_app.get(cache_key)
        if (
            not force_refresh
            and entry
            and entry.get("token")
            and time.time() < float(entry.get("expires_at") or 0.0)
        ):
            return str(entry["token"])
        data = _json_request(
            "POST",
            f"{base_url.rstrip('/')}/auth/v3/tenant_access_token/internal",
            payload={"app_id": app_id, "app_secret": app_secret},
            timeout=timeout,
        )
        token = str(data.get("tenant_access_token") or "")
        if not token:
            raise RuntimeError("飞书未返回 tenant_access_token")
        expires_at = time.time() + int(data.get("expire") or 7200) - 300
        _token_cache_by_app[cache_key] = {"token": token, "expires_at": expires_at, "app_id": app_id}
        hc_id, _ = config.feishu_credentials()
        if app_id == hc_id:
            _token_cache["token"] = token
            _token_cache["app_id"] = app_id
            _token_cache["expires_at"] = expires_at
        return token


def get_tenant_token(*, force_refresh: bool = False) -> str:
    app_id, app_secret = config.feishu_credentials()
    return get_tenant_token_for(app_id, app_secret, force_refresh=force_refresh)


def _lanclaw():
    try:
        from lanxin_auth.lanclaw import LanClawClient, is_lanclaw_enabled

        if is_lanclaw_enabled():
            return LanClawClient("contacts")
    except Exception:  # noqa: BLE001
        return None
    return None


def _extract_card_buttons(card: dict[str, Any] | None) -> list[dict[str, str]]:
    """从飞书交互卡片 elements 中提取标准 buttons 列表，便于透传至 LanClaw 结构化字段。"""
    if not isinstance(card, dict):
        return []
    out: list[dict[str, str]] = []
    target = card.get("card") if isinstance(card.get("card"), dict) else card
    elements = target.get("elements") if isinstance(target, dict) else None
    if not isinstance(elements, list):
        return out
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("tag") == "action" and isinstance(el.get("actions"), list):
            for act in el["actions"]:
                if not isinstance(act, dict) or act.get("tag") != "button":
                    continue
                url = str(act.get("url") or (act.get("multi_url") or {}).get("url") or "").strip()
                if not url:
                    continue
                txt = act.get("text")
                label = str(txt.get("content") if isinstance(txt, dict) else txt or "").strip() or "查看门店联络人"
                btn_type = str(act.get("type") or "default").strip().lower()
                if btn_type not in ("primary", "danger", "default"):
                    btn_type = "default"
                out.append({"label": label, "url": url, "type": btn_type})
    return out


def default_contacts_buttons(
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
) -> list[dict[str, str]]:
    """生成兰芯联络人默认结构化卡片按钮列表。"""
    try:
        from lanxin_auth.lanclaw import current_lanclaw_context, resolve_action_link

        ctx = current_lanclaw_context()
        eff_url, eff_label = resolve_action_link(
            "contacts",
            event_type or str(ctx.get("event_type") or ""),
            action_url=action_url or str(ctx.get("action_url") or ""),
            action_label=action_label or str(ctx.get("action_label") or "") or "查看门店联络人",
            rule_id=str(ctx.get("rule_id") or ""),
            scene=str(ctx.get("scene") or ""),
        )
        return [{"label": eff_label, "url": eff_url, "type": "primary"}]
    except Exception:  # noqa: BLE001
        fallback_url = str(action_url or "").strip() or "https://portal.example.invalid/contacts/"
        fallback_label = str(action_label or "").strip() or "查看门店联络人"
        return [{"label": fallback_label, "url": fallback_url, "type": "primary"}]


def make_lanclaw_client(
    *,
    default_buttons: Sequence[dict[str, Any]] | None = None,
):
    """构建自动携带结构化 `buttons` 的 LanClawClient（供 dispatch_rule_to_recipients 透传按钮）。"""
    from lanxin_auth.lanclaw import LanClawClient, build_card_action_blocks, normalize_card_buttons

    norm = normalize_card_buttons(default_buttons)
    if not norm:
        return LanClawClient("contacts")

    class _ContactsButtonsLanClawClient(LanClawClient):
        def send(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            channel = str(kwargs.get("channel") or "notify").strip().lower()
            if channel in ("notify", "both") and not kwargs.get("buttons"):
                kwargs["buttons"] = list(norm)
                card = kwargs.get("card")
                if isinstance(card, dict) and isinstance(card.get("elements"), list) and len(norm) > 1:
                    new_elems = [
                        el for el in card["elements"]
                        if not (isinstance(el, dict) and el.get("tag") == "action")
                    ]
                    action_blocks = build_card_action_blocks(norm, max_per_row=3)
                    if new_elems and isinstance(new_elems[-1], dict) and new_elems[-1].get("tag") == "note":
                        new_elems = [*new_elems[:-1], *action_blocks, new_elems[-1]]
                    else:
                        new_elems.extend(action_blocks)
                    kwargs["card"] = {**card, "elements": new_elems}
            return super().send(*args, **kwargs)

    return _ContactsButtonsLanClawClient("contacts")


class FeishuClient:
    """飞书应用客户端（复用 tenant_access_token，支持通讯录解析、Bitable 读取与 IM 推送）。"""

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        *,
        base_url: str = BASE_URL,
        timeout: float = 15.0,
    ) -> None:
        if app_id is None and app_secret is None:
            app_id, app_secret = config.feishu_credentials()
        self.app_id = (app_id or "").strip()
        self.app_secret = (app_secret or "").strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)

    def _use_lanclaw(self):
        if self.base_url == BASE_URL and not isinstance(self, BitableClient):
            return _lanclaw()
        return None

    @property
    def is_configured(self) -> bool:
        return bool((self.app_id and self.app_secret) or self._use_lanclaw() is not None)

    def get_tenant_token(self, *, force_refresh: bool = False) -> str:
        return get_tenant_token_for(
            self.app_id,
            self.app_secret,
            force_refresh=force_refresh,
            base_url=self.base_url,
            timeout=self.timeout,
        )

    def _auth_request(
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
            clean_params = {k: v for k, v in params.items() if v is not None and v != ""}
            if clean_params:
                url = f"{url}?{urllib.parse.urlencode(clean_params)}"
        last_exc: Exception | None = None
        for attempt in range(2):
            token = self.get_tenant_token(force_refresh=(attempt > 0))
            try:
                return _json_request(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    payload=payload,
                    timeout=timeout or self.timeout,
                )
            except FeishuAPIError as exc:
                last_exc = exc
                if attempt == 0 and exc.code in _TOKEN_INVALID_CODES:
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def resolve_phones_batch(self, phones: list[str]) -> dict[str, str]:
        """批量按手机号解析本应用下的飞书 open_id。返回 {phone: open_id}（仅包含命中项）。"""
        clean: list[str] = []
        seen: set[str] = set()
        for p in phones:
            digits = _normalize_mobile(p)
            if len(digits) == 11 and digits.startswith("1") and digits not in seen:
                seen.add(digits)
                clean.append(digits)
        if not clean or not self.is_configured:
            return {}
        hc = self._use_lanclaw()
        if hc is not None:
            return hc.resolve_phones(clean)
        out: dict[str, str] = {}
        # 飞书 batch_get_id 单次上限 50 个手机号
        for idx in range(0, len(clean), 50):
            chunk = clean[idx : idx + 50]
            data = self._auth_request(
                "POST",
                "/contact/v3/users/batch_get_id",
                params={"user_id_type": "open_id"},
                payload={"mobiles": chunk, "emails": [], "include_resigned": False},
                timeout=15.0,
            )
            for item in (data.get("data") or {}).get("user_list") or []:
                digits = _normalize_mobile(item.get("mobile"))
                oid = str(item.get("user_id") or item.get("open_id") or "").strip()
                if digits and oid:
                    out[digits] = oid
        return out

    def resolve_phone(self, phone: str) -> str:
        res = self.resolve_phones_batch([phone])
        return res.get(_normalize_mobile(phone), "")

    def list_bitable_fields(
        self,
        app_token: str,
        table_id: str,
        *,
        page_size: int = 100,
    ) -> list[dict[str, Any]]:
        """分页列出多维表格数据表的所有字段定义。"""
        items: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(50):
            data = self._auth_request(
                "GET",
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                params={"page_size": page_size, "page_token": page_token},
                timeout=20.0,
            )
            body = data.get("data") or {}
            items.extend(body.get("items") or [])
            if not body.get("has_more"):
                break
            page_token = str(body.get("page_token") or "")
            if not page_token:
                break
        return items

    def list_bitable_records(
        self,
        app_token: str,
        table_id: str,
        *,
        view_id: str = "",
        page_size: int = 200,
        use_search: bool = False,
        field_names: list[str] | None = None,
        max_pages: int = 200,
    ) -> list[dict[str, Any]]:
        """分页读取多维表格指定表（可选视图）下的全部记录。

        默认使用 `GET /bitable/v1/apps/{app_token}/tables/{table_id}/records`（返回纯文本标量字段），
        也可通过 `use_search=True` 使用 `POST .../records/search`。
        """
        items: list[dict[str, Any]] = []
        page_token = ""
        size = max(1, min(int(page_size), 500))
        for _ in range(max_pages):
            if use_search:
                payload: dict[str, Any] = {}
                if view_id:
                    payload["view_id"] = view_id
                if field_names:
                    payload["field_names"] = list(field_names)
                data = self._auth_request(
                    "POST",
                    f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                    params={"page_size": size, "page_token": page_token},
                    payload=payload,
                    timeout=20.0,
                )
            else:
                params: dict[str, Any] = {"page_size": size}
                if view_id:
                    params["view_id"] = view_id
                if page_token:
                    params["page_token"] = page_token
                if field_names:
                    params["field_names"] = json.dumps(list(field_names), ensure_ascii=False)
                data = self._auth_request(
                    "GET",
                    f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                    params=params,
                    timeout=20.0,
                )
            body = data.get("data") or {}
            items.extend(body.get("items") or [])
            if not body.get("has_more"):
                break
            page_token = str(body.get("page_token") or "")
            if not page_token:
                break
        return items

    def send_message(
        self,
        receive_id: str,
        *,
        msg_type: str,
        content: dict[str, Any],
        receive_id_type: str = "open_id",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """调用 `POST /im/v1/messages` 向指定接收人发送消息（默认附带结构化飞书卡片按钮）。"""
        rid = (receive_id or "").strip()
        if not rid:
            raise ValueError("receive_id 不能为空")

        eff_buttons: list[dict[str, Any]] = list(buttons) if buttons else []
        if not eff_buttons:
            try:
                from lanxin_auth.lanclaw import current_lanclaw_context

                ctx_btns = current_lanclaw_context().get("buttons")
                if isinstance(ctx_btns, (list, tuple)) and ctx_btns:
                    eff_buttons = [dict(b) for b in ctx_btns if isinstance(b, dict)]
            except Exception:  # noqa: BLE001
                pass
        if not eff_buttons and msg_type == "interactive":
            eff_buttons = _extract_card_buttons(content)
        if not eff_buttons:
            eff_buttons = default_contacts_buttons(
                action_url=action_url,
                action_label=action_label,
                event_type=event_type,
            )

        hc = self._use_lanclaw()
        if hc is not None:
            if receive_id_type == "chat_id":
                if msg_type == "interactive":
                    title = str(((content.get("header") or {}).get("title") or {}).get("content") or "")
                    res = hc.send_chat_card(
                        rid,
                        content,
                        title=title,
                        event_type=event_type,
                        action_url=action_url,
                        action_label=action_label,
                        buttons=eff_buttons,
                    )
                else:
                    res = hc.send_chat_text(
                        rid,
                        str(content.get("text") or ""),
                        event_type=event_type,
                        action_url=action_url,
                        action_label=action_label,
                        buttons=eff_buttons,
                    )
            else:
                if msg_type == "interactive":
                    title = str(((content.get("header") or {}).get("title") or {}).get("content") or "")
                    res = hc.send_card(
                        rid,
                        content,
                        title=title,
                        event_type=event_type,
                        action_url=action_url,
                        action_label=action_label,
                        buttons=eff_buttons,
                    )
                else:
                    res = hc.send_text(
                        rid,
                        str(content.get("text") or ""),
                        event_type=event_type,
                        action_url=action_url,
                        action_label=action_label,
                        buttons=eff_buttons,
                    )
            if not res.get("ok"):
                raise FeishuAPIError(str(res.get("error") or "LanClaw 发送失败"))
            return {"message_id": str(res.get("external_id") or res.get("message_id") or "")}

        out_content = content
        try:
            from lanxin_auth.lanclaw import (
                ensure_card_action_button,
                ensure_text_action_link,
                resolve_action_link,
            )

            eff_url, eff_label = resolve_action_link(
                "contacts",
                event_type,
                action_url=action_url,
                action_label=action_label,
            )
            if msg_type == "interactive":
                out_content = ensure_card_action_button(content, eff_url, eff_label, buttons=eff_buttons)
            elif msg_type == "text":
                out_content = {"text": ensure_text_action_link(str(content.get("text") or ""), eff_url, eff_label)}
        except Exception:  # noqa: BLE001
            out_content = content

        data = self._auth_request(
            "POST",
            "/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            payload={
                "receive_id": rid,
                "msg_type": msg_type,
                "content": json.dumps(out_content, ensure_ascii=False),
            },
            timeout=15.0,
        )
        return data.get("data") or {}

    def send_interactive_card(
        self,
        open_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str = "open_id",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """通过 LanClaw 向指定 open_id 发送飞书交互卡片。"""
        return self.send_message(
            open_id,
            msg_type="interactive",
            content=card,
            receive_id_type=receive_id_type,
            action_url=action_url,
            action_label=action_label,
            event_type=event_type,
            buttons=buttons,
        )

    def send_text(
        self,
        open_id: str,
        text: str,
        *,
        receive_id_type: str = "open_id",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """通过 LanClaw 向指定 open_id 发送纯文本消息（附带结构化卡片按钮）。"""
        return self.send_message(
            open_id,
            msg_type="text",
            content={"text": str(text)},
            receive_id_type=receive_id_type,
            action_url=action_url,
            action_label=action_label,
            event_type=event_type,
            buttons=buttons,
        )


class BitableClient(FeishuClient):
    """多维表格读取客户端：优先使用 `CONTACTS_SOURCE_FEISHU_APP_ID/SECRET`，否则回退 LanClaw。"""

    def __init__(
        self,
        app_id: str | None = None,
        app_secret: str | None = None,
        *,
        base_url: str = BASE_URL,
        timeout: float = 20.0,
    ) -> None:
        if app_id is None and app_secret is None:
            app_id, app_secret = source_feishu_credentials()
        super().__init__(app_id, app_secret, base_url=base_url, timeout=timeout)

    def list_records(
        self,
        app_token: str,
        table_id: str,
        *,
        view_id: str = "",
        page_size: int = 200,
        use_search: bool = False,
        field_names: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        return self.list_bitable_records(
            app_token,
            table_id,
            view_id=view_id,
            page_size=page_size,
            use_search=use_search,
            field_names=field_names,
        )


def resolve_phones_batch(phones: list[str]) -> dict[str, str]:
    """批量按手机号解析 LanClaw 应用下的飞书 open_id。返回 {phone: open_id}（仅包含命中项）。"""
    return FeishuClient().resolve_phones_batch(phones)


def resolve_phone(phone: str) -> str:
    return FeishuClient().resolve_phone(phone)


def list_bitable_records(
    app_token: str,
    table_id: str,
    *,
    view_id: str = "",
    page_size: int = 200,
    use_search: bool = False,
    field_names: list[str] | None = None,
) -> list[dict[str, Any]]:
    return BitableClient().list_bitable_records(
        app_token,
        table_id,
        view_id=view_id,
        page_size=page_size,
        use_search=use_search,
        field_names=field_names,
    )


def send_interactive_card(
    open_id: str,
    card: dict[str, Any],
    *,
    receive_id_type: str = "open_id",
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return FeishuClient().send_interactive_card(
        open_id,
        card,
        receive_id_type=receive_id_type,
        action_url=action_url,
        action_label=action_label,
        event_type=event_type,
        buttons=buttons,
    )


def send_text(
    open_id: str,
    text: str,
    *,
    receive_id_type: str = "open_id",
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return FeishuClient().send_text(
        open_id,
        text,
        receive_id_type=receive_id_type,
        action_url=action_url,
        action_label=action_label,
        event_type=event_type,
        buttons=buttons,
    )


PhoneResolver = Callable[[list[str]], dict[str, str]]
