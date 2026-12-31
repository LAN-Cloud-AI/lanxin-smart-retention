"""超级管理员专属全系统写工具（10 个，严格仅限 global admin 可见可调）。

设计安全红线：
1. 全部写工具均标记 `is_write=True, min_role="admin"`，`list_tools` 对非超管完全隐藏，
   且每个工具入口再次执行 `principal.mcp_write_enabled` 纵深校验；
2. 严禁直接写其他业务系统的 SQLite 文件——一律通过本机环回 HTTP 调用各系统已有鉴权写接口，
   使用共享 `LANXIN_AUTH_SSO_SECRET` 签发短效（60s）内部超管 `lx_sso` Cookie 并携带与
   `cfg.resource_origin` 一致的 `Origin` / `X-Forwarded-Host` 头（以及可选服务令牌），完整走完目标系统业务校验与审计日志。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from ..config import Settings
from ..masking import mask_sensitive_text
from ..policy import KNOWN_APPS, LanxinPrincipal
from .common import require_principal

_SSO_TOKEN_PREFIX = "lanxin_sso_v1"
_CSRF_INPUT_RE = re.compile(r'name=["\']csrf["\'][^>]*value=["\']([^"\']+)["\']', re.I)
_CSRF_INPUT_RE2 = re.compile(r'value=["\']([^"\']+)["\'][^>]*name=["\']csrf["\']', re.I)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _sign_internal_admin_sso(cfg: Settings, principal: LanxinPrincipal) -> str:
    sec = (cfg.sso_secret or "").strip()
    if not sec:
        return ""
    now = time.time()
    payload = {
        "sub": principal.username,
        "name": principal.username,
        "dn": principal.display_name or principal.username,
        "em": "",
        "role": "admin",
        "ga": True,
        "gr": False,
        "ap": sorted(KNOWN_APPS),
        "iat": now,
        "exp": now + 60,
        "rv": 0.0,
        "npw": False,
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(
        sec.encode("utf-8"),
        (_SSO_TOKEN_PREFIX + "." + body).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return body + "." + _b64e(mac)


def _require_admin(cfg: Settings) -> LanxinPrincipal:
    principal = require_principal(cfg)
    if not principal.mcp_write_enabled:
        raise ToolError("权限不足：MCP 写入能力仅对超级管理员开放")
    return principal


def _admin_headers(
    cfg: Settings,
    principal: LanxinPrincipal,
    *,
    bearer_token: str = "",
    accept_json: bool = True,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Origin": cfg.resource_origin,
        "X-Forwarded-Host": cfg.resource_host,
        "X-Forwarded-Proto": "https" if cfg.resource_origin.startswith("https://") else "http",
        "X-Requested-With": "XMLHttpRequest",
    }
    if accept_json:
        headers["Accept"] = "application/json"
    sso_tok = _sign_internal_admin_sso(cfg, principal)
    if sso_tok:
        headers["Cookie"] = f"lx_sso={sso_tok}"
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    return headers


async def _internal_request(
    cfg: Settings,
    principal: LanxinPrincipal,
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    form_data: Any = None,
    bearer_token: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    headers = _admin_headers(cfg, principal, bearer_token=bearer_token)
    req_kwargs: dict[str, Any] = {"headers": headers}
    if json_body is not None:
        req_kwargs["json"] = json_body
    elif form_data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        req_kwargs["content"] = urlencode(form_data, doseq=True).encode("utf-8")
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            resp = await client.request(
                method.upper(),
                url,
                **req_kwargs,
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "error": f"内部服务调用失败：{type(exc).__name__}"}

    ct = (resp.headers.get("content-type") or "").lower()
    parsed: dict[str, Any] | None = None
    if "application/json" in ct or (resp.text and resp.text.lstrip().startswith("{")):
        try:
            obj = resp.json()
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None

    if 200 <= resp.status_code < 300:
        if parsed is not None:
            return {"ok": bool(parsed.get("ok", True)), **parsed}
        return {"ok": True, "status": resp.status_code}
    if 300 <= resp.status_code < 400:
        loc = str(resp.headers.get("location") or "")
        if "err=" in loc:
            return {"ok": False, "status": resp.status_code, "error": mask_sensitive_text(loc)[:200]}
        return {"ok": True, "status": resp.status_code}
    err_msg = ""
    if parsed is not None:
        err_msg = str(parsed.get("error") or parsed.get("message") or parsed.get("detail") or "")
    if not err_msg:
        err_msg = f"下游接口返回 HTTP {resp.status_code}"
    return {"ok": False, "status": resp.status_code, "error": mask_sensitive_text(err_msg)[:240]}


def register(server, cfg: Settings) -> None:
    @server.tool(
        name="admin_publish_announcement",
        description="【仅超级管理员】在控制台黄页发布或更新系统公告（支持全体、按角色群体或指定人员，可选置顶/弹窗/飞书推送）。",
    )
    async def admin_publish_announcement(
        title: str,
        content_html: str,
        target_type: str = "all",
        target_values: list[str] | None = None,
        is_pinned: bool = False,
        require_popup: bool = False,
        push_feishu: bool = False,
        status: str = "published",
        announcement_id: int | None = None,
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        payload: dict[str, Any] = {
            "title": str(title or "").strip(),
            "content_html": str(content_html or ""),
            "target_type": str(target_type or "all").strip(),
            "target_values": list(target_values or []),
            "is_pinned": bool(is_pinned),
            "require_popup": bool(require_popup),
            "push_feishu": bool(push_feishu),
            "status": str(status or "published").strip(),
        }
        if announcement_id is not None:
            payload["id"] = int(announcement_id)
        return await _internal_request(
            cfg, principal, "POST", f"{cfg.hub_internal_url.rstrip('/')}/admin/announcements/save",
            json_body=payload,
        )

    @server.tool(
        name="admin_recall_announcement",
        description="【仅超级管理员】撤回、重新发布、置顶或删除黄页系统公告（action 支持 recall/publish/draft/pin/delete）。",
    )
    async def admin_recall_announcement(
        announcement_id: int,
        action: str = "recall",
        is_pinned: bool = False,
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        act = str(action or "recall").strip().lower()
        if act not in ("recall", "publish", "draft", "pin", "delete"):
            raise ToolError("action 仅支持 recall / publish / draft / pin / delete")
        body: dict[str, Any] = {"action": act}
        if act == "pin":
            body["is_pinned"] = bool(is_pinned)
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.hub_internal_url.rstrip('/')}/admin/announcements/{int(announcement_id)}/status",
            json_body=body,
        )

    @server.tool(
        name="admin_review_access_request",
        description="【仅超级管理员】审批员工提交的只读系统权限申请（decision 为 approve 或 reject，通过后实时生效）。",
    )
    async def admin_review_access_request(
        request_id: int,
        decision: str,
        note: str = "",
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        dec = str(decision or "").strip().lower()
        if dec not in ("approve", "reject"):
            raise ToolError("decision 必须为 approve 或 reject")
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.hub_internal_url.rstrip('/')}/admin/access-requests/{int(request_id)}/review",
            json_body={"decision": dec, "note": str(note or "").strip()},
        )

    @server.tool(
        name="admin_update_account_permissions",
        description="【仅超级管理员】修改指定账号的角色群体（admin/readonly_admin/supervisor/store/user）、管辖区域、绑定门店或自定义开放系统。",
    )
    async def admin_update_account_permissions(
        username: str,
        level: str,
        regions: list[str] | None = None,
        store_codes: list[str] | None = None,
        use_template_apps: bool = True,
        custom_apps: list[str] | None = None,
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        pairs: list[tuple[str, str]] = [
            ("name", str(username or "").strip()),
            ("level", str(level or "").strip()),
            ("use_template_apps", "1" if use_template_apps else "0"),
        ]
        for r in regions or []:
            if str(r).strip():
                pairs.append(("regions", str(r).strip()))
        for sc in store_codes or []:
            if str(sc).strip():
                pairs.append(("store_codes", str(sc).strip().upper()))
        for app_id in custom_apps or []:
            if str(app_id).strip():
                pairs.append(("custom_apps", str(app_id).strip()))
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.hub_internal_url.rstrip('/')}/admin/accounts/binding",
            form_data=pairs,
        )

    @server.tool(
        name="admin_review_report_exemption",
        description="【仅超级管理员】审批区域报表豁免/剔除申请（action 为 approve / reject / revoke，自动重算受影响快照）。",
    )
    async def admin_review_report_exemption(
        exemption_ids: list[int],
        action: str,
        comment: str = "",
        effective_from: str = "",
        expires_at: str = "",
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        act = str(action or "").strip().lower()
        if act not in ("approve", "reject", "revoke"):
            raise ToolError("action 必须为 approve / reject / revoke")
        ids = [int(x) for x in (exemption_ids or []) if int(x) > 0]
        if not ids:
            raise ToolError("请提供至少一个待审批申请编号")
        if act == "reject" and not str(comment or "").strip():
            raise ToolError("驳回申请时请填写审批意见")

        base = cfg.report_internal_url.rstrip("/")
        headers = _admin_headers(cfg, principal, accept_json=False)
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                pg = await client.get(f"{base}/admin/exemptions", headers=headers)
                csrf_val = ""
                if pg.status_code == 200:
                    m = _CSRF_INPUT_RE.search(pg.text) or _CSRF_INPUT_RE2.search(pg.text)
                    if m:
                        csrf_val = m.group(1)
                form_pairs: list[tuple[str, str]] = [
                    ("action", act),
                    ("comment", str(comment or "").strip()),
                    ("effective_from", str(effective_from or "").strip()),
                    ("expires_at", str(expires_at or "").strip()),
                    ("csrf", csrf_val),
                    ("back", "/admin/exemptions"),
                ]
                for eid in ids:
                    form_pairs.append(("ids", str(eid)))
                post_headers = dict(headers)
                post_headers["Content-Type"] = "application/x-www-form-urlencoded"
                resp = await client.post(
                    f"{base}/admin/exemptions/review",
                    content=urlencode(form_pairs, doseq=True).encode("utf-8"),
                    headers=post_headers,
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"区域报表审批接口调用失败：{type(exc).__name__}"}

        if 200 <= resp.status_code < 400:
            loc = str(resp.headers.get("location") or "")
            if "err=" in loc:
                return {"ok": False, "error": mask_sensitive_text(loc)[:240]}
            return {"ok": True, "action": act, "exemption_ids": ids, "message": f"已完成审批动作（{act}）"}
        return {"ok": False, "status": resp.status_code, "error": mask_sensitive_text(resp.text)[:240]}

    @server.tool(
        name="admin_update_store_contact",
        description="【仅超级管理员】在「兰芯联络人」中台更新指定门店的联络人或基础资料（门店编码必填）。",
    )
    async def admin_update_store_contact(
        store_code: str,
        name: str | None = None,
        region: str | None = None,
        province: str | None = None,
        city: str | None = None,
        district: str | None = None,
        note: str | None = None,
        supervisor: dict[str, Any] | None = None,
        service_managers: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        sc = str(store_code or "").strip().upper()
        if not sc:
            raise ToolError("store_code 不能为空")
        body: dict[str, Any] = {}
        for k, v in (
            ("name", name), ("region", region), ("province", province),
            ("city", city), ("district", district), ("note", note),
            ("supervisor", supervisor), ("service_managers", service_managers),
        ):
            if v is not None:
                body[k] = v
        if not body:
            raise ToolError("请至少提供一个需要更新的门店字段")
        return await _internal_request(
            cfg, principal, "PUT",
            f"{cfg.contacts_internal_url.rstrip('/')}/api/v1/stores/{quote(sc, safe='')}",
            json_body=body,
            bearer_token=cfg.contacts_token,
        )

    @server.tool(
        name="admin_set_store_mapping",
        description="【仅超级管理员】在「门店与用户分群」中台设置原始门店名称到标准门店编码的关联映射（status 支持 mapped/pending/non_store）。",
    )
    async def admin_set_store_mapping(
        raw_name: str,
        target_code: str = "",
        status: str = "mapped",
        note: str = "",
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        rn = str(raw_name or "").strip()
        if not rn:
            raise ToolError("raw_name 不能为空")
        st = str(status or "mapped").strip().lower()
        if st not in ("mapped", "pending", "non_store"):
            raise ToolError("status 仅支持 mapped / pending / non_store")
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.groups_internal_url.rstrip('/')}/api/v1/mappings",
            json_body={
                "raw_name": rn,
                "target_code": str(target_code or "").strip().upper(),
                "status": st,
                "note": str(note or "").strip(),
            },
            bearer_token=cfg.groups_token,
        )

    @server.tool(
        name="admin_create_cohort",
        description="【仅超级管理员】在「门店与用户分群」中台新建手动门店分群。",
    )
    async def admin_create_cohort(
        name: str,
        store_codes: list[str],
        description: str = "",
        color: str = "blue",
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        cname = str(name or "").strip()
        codes = [str(c).strip().upper() for c in (store_codes or []) if str(c).strip()]
        if not cname or not codes:
            raise ToolError("分群名称与门店编码列表均不能为空")
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.groups_internal_url.rstrip('/')}/api/v1/user-cohorts",
            json_body={
                "name": cname,
                "description": str(description or "").strip(),
                "entity_type": "store",
                "cohort_mode": "manual",
                "store_codes": codes,
                "color": str(color or "blue").strip(),
            },
            bearer_token=cfg.groups_token,
        )

    @server.tool(
        name="admin_assign_wecom_group",
        description="【仅超级管理员】在「企业微信管理」中指派客户群归属标准门店（status 支持 confirmed/non_store/pending）。",
    )
    async def admin_assign_wecom_group(
        room_id: str,
        target_code: str = "",
        status: str = "confirmed",
        note: str = "",
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        rid = str(room_id or "").strip()
        if not rid:
            raise ToolError("客户群标识不能为空")
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.cleaner_internal_url.rstrip('/')}/api/group-assignments/assign",
            json_body={
                "room_id": rid,
                "target_code": str(target_code or "").strip().upper(),
                "status": str(status or "confirmed").strip(),
                "note": str(note or "").strip(),
            },
        )

    @server.tool(
        name="admin_send_lanclaw_message",
        description="【仅超级管理员】通过 LanClaw 通知控制台统一发送飞书通知卡片或飞书待办（支持 dry_run 演练模式）。",
    )
    async def admin_send_lanclaw_message(
        title: str,
        text: str,
        system_id: str = "hub",
        channel: str = "notify",
        recipient_name: str = "",
        phone: str = "",
        open_id: str = "",
        buttons: list[dict[str, str]] | None = None,
        todo: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        principal = _require_admin(cfg)
        if not (str(phone or "").strip() or str(open_id or "").strip()):
            raise ToolError("请提供接收人 phone 或 open_id")
        body: dict[str, Any] = {
            "system_id": str(system_id or "hub").strip(),
            "channel": str(channel or "notify").strip(),
            "title": str(title or "").strip(),
            "text": str(text or "").strip(),
            "recipient_name": str(recipient_name or "").strip(),
            "phone": str(phone or "").strip(),
            "open_id": str(open_id or "").strip(),
            "dry_run": bool(dry_run),
        }
        if buttons:
            body["buttons"] = list(buttons)
        if todo:
            body["todo"] = dict(todo)
        return await _internal_request(
            cfg, principal, "POST",
            f"{cfg.lanclaw_internal_url.rstrip('/')}/api/v1/notify/send",
            json_body=body,
            bearer_token=cfg.lanclaw_token,
        )
