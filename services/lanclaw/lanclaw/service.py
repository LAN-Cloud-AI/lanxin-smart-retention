"""LanClaw 核心调度、日志落库、每日×各系统去重人数统计与报表导出服务。"""

from __future__ import annotations

import base64
import io
import json
import re
import sqlite3
from datetime import timedelta
from typing import Any

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from lanxin_auth.lanclaw import (
    ROLE_LABELS,
    SYSTEM_CATALOG,
    build_card_action_blocks,
    build_feishu_card,
    card_has_action_button,
    ensure_card_action_button,
    ensure_post_action_link,
    ensure_text_action_link,
    ensure_todo_action_link,
    extract_trailing_system_url,
    format_buttons_fallback_text,
    get_system_spec,
    is_removed_group_assign_rule,
    normalize_card_buttons,
    normalize_mobile,
    normalize_system_id,
    resolve_action_link,
)
from lanxin_auth.privacy import mask_phone, mask_sensitive_obj, mask_sensitive_text

from . import config, directory
from .feishu_provider import FeishuProvider

CHANNEL_LABELS = {
    "notify": "飞书通知",
    "todo": "飞书待办",
}

SUBTYPE_LABELS = {
    "text": "私聊文本",
    "post": "富文本消息",
    "interactive": "交互卡片",
    "file": "报表附件",
    "chat_text": "群组消息",
    "chat_card": "群组卡片",
    "webhook": "群机器人卡片",
    "card_patch": "卡片状态更新",
    "todo_create": "新建待办",
    "todo_update": "更新待办",
    "todo_complete": "完成待办",
}

STATUS_LABELS = {
    "sent": "已发送",
    "completed": "已完成闭环",
    "cancelled": "已取消",
    "failed": "发送失败",
    "skipped": "已跳过",
    "dry_run": "演练记录",
}


def _extract_card_buttons(card: Any) -> list[dict[str, str]]:
    """从飞书交互卡片结构中提取全部按钮（label/url/type），供卡片发送失败回退纯文本时保留按钮文案与链接。"""
    found: list[dict[str, str]] = []

    def _walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return
        if str(node.get("tag") or "").strip().lower() == "button":
            t_obj = node.get("text")
            lbl = str(t_obj.get("content") or "").strip() if isinstance(t_obj, dict) else str(t_obj or "").strip()
            mu = node.get("multi_url")
            url = ""
            if isinstance(mu, dict):
                url = str(mu.get("url") or mu.get("pc_url") or mu.get("android_url") or mu.get("ios_url") or "").strip()
            if not url:
                url = str(node.get("url") or "").strip()
            if not url and isinstance(node.get("behaviors"), list):
                for bh in node["behaviors"]:
                    if isinstance(bh, dict) and bh.get("default_url"):
                        url = str(bh["default_url"]).strip()
                        break
            if url:
                found.append({"label": lbl or "查看详情", "url": url, "type": str(node.get("type") or "default")})
            return
        for key in ("elements", "actions", "columns", "body", "card"):
            if node.get(key) is not None:
                _walk(node[key])

    _walk(card)
    return found


def extract_card_title_and_preview(card: Any) -> tuple[str, str]:
    """从飞书交互卡片结构中提取可读业务标题与正文摘要。"""
    if not isinstance(card, dict):
        return "", ""
    inner = card.get("card") if isinstance(card.get("card"), dict) else card
    header = inner.get("header") if isinstance(inner.get("header"), dict) else {}
    h_title = header.get("title")
    title = str(h_title.get("content") or "") if isinstance(h_title, dict) else str(h_title or "")

    lines: list[str] = []
    for elem in inner.get("elements") or []:
        if not isinstance(elem, dict):
            continue
        t_obj = elem.get("text")
        if isinstance(t_obj, dict) and t_obj.get("content"):
            lines.append(str(t_obj["content"]))
        for fld in elem.get("fields") or []:
            if isinstance(fld, dict) and isinstance(fld.get("text"), dict):
                fc = str(fld["text"].get("content") or "").strip()
                if fc:
                    lines.append(fc)
    raw_preview = "\n".join(lines).replace("**", "").strip()
    return title.strip()[:200], raw_preview[:600]


def _mask_phone_for_display(phone: str) -> str:
    return mask_phone(phone)


def _mask_rule_snapshot(rule: dict[str, Any]) -> dict[str, Any]:
    """对规则快照中的手机号与 18 位身份证号脱敏，保留其余业务字段原样。"""
    return mask_sensitive_obj(rule)


def _resolve_system_name(system_id: str, system_name: str = "") -> str:
    norm_sys = normalize_system_id(system_id, system_name)
    if norm_sys == "lanclaw":
        return "LanClaw 云爪通知中心"
    spec = SYSTEM_CATALOG.get(norm_sys) or {}
    return str(spec.get("name") or system_name or norm_sys)


def insert_log(
    conn: sqlite3.Connection,
    *,
    created_at: str = "",
    system_id: str,
    system_name: str = "",
    scene: str = "",
    rule_id: str = "",
    channel: str,
    sub_type: str = "",
    recipient_key: str = "",
    recipient_name: str = "",
    recipient_role: str = "",
    region: str = "",
    store_code: str = "",
    store_name: str = "",
    biz_key: str = "",
    title: str = "",
    content_preview: str = "",
    status: str = "sent",
    error_message: str = "",
    remote_id: str = "",
    event_uid: str = "",
) -> int:
    norm_sys = normalize_system_id(system_id, system_name)
    clean_sys_name = _resolve_system_name(norm_sys, system_name)
    ts = str(created_at or config.beijing_now_str()).strip()
    if "T" in ts:
        ts = ts.replace("T", " ")[:19]
    log_date = ts[:10] if len(ts) >= 10 else config.beijing_today_str()
    uid = str(event_uid or "").strip() or None

    with conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO notify_logs (
                event_uid, created_at, log_date, system_id, system_name,
                scene, rule_id, channel, sub_type,
                recipient_key, recipient_name, recipient_role,
                region, store_code, store_name, biz_key,
                title, content_preview, status, error_message, remote_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                ts,
                log_date,
                norm_sys,
                clean_sys_name,
                mask_sensitive_text(str(scene or "").strip())[:120],
                str(rule_id or "").strip()[:80],
                "todo" if channel == "todo" else "notify",
                str(sub_type or "").strip()[:40],
                str(recipient_key or "").strip()[:160],
                mask_sensitive_text(str(recipient_name or "").strip())[:120],
                str(recipient_role or "").strip()[:40],
                str(region or "").strip()[:60],
                str(store_code or "").strip()[:60],
                mask_sensitive_text(str(store_name or "").strip())[:120],
                mask_sensitive_text(str(biz_key or "").strip())[:160],
                mask_sensitive_text(str(title or "").strip())[:240],
                mask_sensitive_text(str(content_preview or "").strip())[:1200],
                str(status or "sent").strip()[:30],
                mask_sensitive_text(str(error_message or "").strip())[:500],
                str(remote_id or "").strip()[:160],
            ),
        )
        return int(cur.lastrowid or 0) if (cur.rowcount and cur.rowcount > 0) else 0


def dispatch_unified(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    provider: FeishuProvider | None = None,
) -> dict[str, Any]:
    """LanClaw `/api/v1/notify/send` 统一分发入口。"""
    prov = provider or FeishuProvider()
    sys_id = normalize_system_id(payload.get("system_id") or payload.get("system"), payload.get("system_name"))
    spec = get_system_spec(sys_id)
    sys_name = spec["name"]

    channel = str(payload.get("channel") or "notify").strip().lower()
    if channel not in ("notify", "todo", "both"):
        channel = "notify"
    dry_run = bool(payload.get("dry_run", False))

    open_id = str(payload.get("open_id") or "").strip()
    phone = normalize_mobile(payload.get("phone") or "")
    chat_id = str(payload.get("chat_id") or "").strip()
    webhook_url = str(payload.get("webhook_url") or "").strip()
    recipient_name = str(payload.get("recipient_name") or "").strip()
    recipient_role = str(payload.get("recipient_role") or "").strip()
    if recipient_role == "manager":
        recipient_role = "store"

    region = str(payload.get("region") or "").strip()
    store_code = str(payload.get("store_code") or "").strip()
    store_name = str(payload.get("store_name") or "").strip()
    biz_key = str(payload.get("biz_key") or "").strip()
    scene = str(payload.get("scene") or "").strip() or sys_name
    rule_id = str(payload.get("rule_id") or "").strip()
    event_uid = str(payload.get("event_uid") or "").strip()

    # 若仅传入手机号，优先查本地统一人员目录与缓存；非演练模式下再调飞书通讯录解析 open_id
    resolve_err = ""
    if not open_id and phone and not chat_id and not webhook_url:
        if dry_run:
            local_oid, _ = directory.resolve_phone_to_open_id(conn, phone)
            if local_oid:
                open_id = local_oid
        else:
            try:
                resolved = prov.resolve_phones(conn, [phone])
                open_id = resolved.get(phone, "")
                if not open_id:
                    local_oid, _ = directory.resolve_phone_to_open_id(conn, phone)
                    open_id = local_oid
                if not open_id:
                    resolve_err = "未匹配到企业飞书账号，请确认该人员已在企业飞书注册或改按姓名选择接收人"
            except Exception as exc:  # noqa: BLE001
                resolve_err = str(exc)

    if open_id and phone:
        directory.upsert_phone_cache(conn, phone, open_id, recipient_name)

    is_group = bool(chat_id or webhook_url or str(payload.get("sub_type") or "").strip() in ("chat_text", "chat_card", "webhook"))
    recipient_key = open_id or phone or chat_id or (webhook_url[-24:] if webhook_url else "") or recipient_name
    display_recip = directory.resolve_recipient_name(
        conn,
        open_id=open_id,
        phone=phone,
        recipient_key=recipient_key,
        recipient_name=recipient_name,
        recipient_role=recipient_role,
        store_code=store_code,
        store_name=store_name,
        is_group=is_group,
    )

    card_obj_raw = payload.get("card") if isinstance(payload.get("card"), dict) else None
    post_obj_raw = payload.get("post") if isinstance(payload.get("post"), dict) else None
    raw_buttons = payload.get("buttons") if isinstance(payload.get("buttons"), list) else None
    norm_buttons = normalize_card_buttons(raw_buttons) if raw_buttons else []
    link_url = str(payload.get("link_url") or "").strip()
    detail_url = str(payload.get("detail_url") or "").strip()
    eff_link_url = link_url or detail_url

    card_title, card_preview = extract_card_title_and_preview(card_obj_raw) if card_obj_raw else ("", "")
    text_body_raw = str(payload.get("text") or "").strip()
    cleaned_body, trailing_url, trailing_label = extract_trailing_system_url(text_body_raw)
    title = (
        str(payload.get("title") or "").strip()
        or card_title
        or ((cleaned_body or text_body_raw).splitlines()[0][:80] if (cleaned_body or text_body_raw) else scene)
    )

    raw_todo_in = payload.get("todo") if isinstance(payload.get("todo"), dict) else {}
    event_type = str(payload.get("event_type") or raw_todo_in.get("event_type") or "").strip()
    req_action_url = str(
        payload.get("action_url")
        or eff_link_url
        or trailing_url
        or raw_todo_in.get("action_url")
        or raw_todo_in.get("origin_url")
        or ""
    ).strip()
    req_action_label = str(
        payload.get("action_label")
        or payload.get("link_label")
        or raw_todo_in.get("action_label")
        or ""
    ).strip()
    if not req_action_label and raw_todo_in.get("origin_title"):
        ot_val = str(raw_todo_in.get("origin_title") or "").strip()
        if ot_val and (ot_val != "前往处理" or req_action_url):
            req_action_label = ot_val
    if not req_action_label and (eff_link_url or trailing_url):
        req_action_label = trailing_label or "查看详情"
    action_url, action_label = resolve_action_link(
        sys_id,
        event_type,
        action_url=req_action_url,
        action_label=req_action_label,
        rule_id=rule_id,
        scene=scene,
    )

    sub_type = str(
        payload.get("sub_type")
        or ("interactive" if card_obj_raw else ("post" if post_obj_raw else "text"))
    ).strip()
    is_file_or_post = bool(sub_type in ("file", "post") or payload.get("file_b64") or post_obj_raw is not None)
    if card_obj_raw is not None:
        card_obj = ensure_card_action_button(
            card_obj_raw,
            action_url,
            action_label,
            buttons=norm_buttons or None,
        )
    elif not is_file_or_post and (norm_buttons or eff_link_url or trailing_url):
        card_template = str(payload.get("card_template") or payload.get("template") or "blue").strip() or "blue"
        card_footer = str(payload.get("footer") or f"兰芯智能保客 · {sys_name}").strip()
        if norm_buttons:
            card_obj = build_feishu_card(
                title,
                cleaned_body or text_body_raw or title,
                template=card_template,
                footer=card_footer,
                buttons=norm_buttons,
            )
        else:
            fb_label = str(
                payload.get("action_label") or payload.get("link_label") or trailing_label or "查看详情"
            ).strip() or "查看详情"
            card_obj = build_feishu_card(
                title,
                cleaned_body or text_body_raw or title,
                template=card_template,
                footer=card_footer,
                link_url=action_url,
                link_label=fb_label,
            )
        if sub_type == "webhook" or webhook_url:
            sub_type = "webhook"
        elif chat_id or sub_type == "chat_text":
            sub_type = "chat_card"
        else:
            sub_type = "interactive"
    else:
        card_obj = None

    post_obj = (
        ensure_post_action_link(post_obj_raw, action_url, action_label)
        if post_obj_raw is not None
        else None
    )
    if sub_type in ("text", "chat_text") or (sub_type == "webhook" and card_obj is None):
        text_body = ensure_text_action_link(text_body_raw or title, action_url, action_label)
    else:
        text_body = text_body_raw
    preview = (cleaned_body if (card_obj is not None and trailing_url) else "") or text_body_raw or card_preview or title
    effective_fallback_buttons = (
        norm_buttons
        or (_extract_card_buttons(card_obj) if card_obj is not None else [])
        or ([{"label": action_label, "url": action_url, "type": "primary"}] if action_url else [])
    )

    log_ids: list[int] = []
    notify_ok = False
    todo_ok = False
    fallback_text_used = False
    notify_res: dict[str, Any] = {}
    todo_res_dict: dict[str, Any] = {}
    errors: list[str] = []

    # 1. 执行飞书通知分支
    if channel in ("notify", "both"):
        if dry_run:
            notify_ok = True
            notify_res = {"dry_run": True}
            lid = insert_log(
                conn,
                system_id=sys_id,
                system_name=sys_name,
                scene=scene,
                rule_id=rule_id,
                channel="notify",
                sub_type=sub_type,
                recipient_key=recipient_key,
                recipient_name=display_recip,
                recipient_role=recipient_role,
                region=region,
                store_code=store_code,
                store_name=store_name,
                biz_key=biz_key,
                title=title,
                content_preview=preview,
                status="dry_run",
                event_uid=(f"{event_uid}:notify" if event_uid else ""),
            )
            log_ids.append(lid)
        elif resolve_err and not (chat_id or webhook_url or open_id):
            errors.append(resolve_err)
            lid = insert_log(
                conn,
                system_id=sys_id,
                system_name=sys_name,
                scene=scene,
                rule_id=rule_id,
                channel="notify",
                sub_type=sub_type,
                recipient_key=recipient_key,
                recipient_name=display_recip,
                recipient_role=recipient_role,
                region=region,
                store_code=store_code,
                store_name=store_name,
                biz_key=biz_key,
                title=title,
                content_preview=preview,
                status="failed",
                error_message=resolve_err,
                event_uid=(f"{event_uid}:notify" if event_uid else ""),
            )
            log_ids.append(lid)
        else:
            try:
                logged_sub_type = sub_type
                if sub_type == "webhook" or webhook_url:
                    if card_obj is not None:
                        try:
                            notify_res = prov.post_webhook(webhook_url, card_obj)
                        except Exception:
                            fb_txt = format_buttons_fallback_text(
                                title,
                                cleaned_body or card_preview or text_body_raw,
                                effective_fallback_buttons,
                            )
                            notify_res = prov.post_webhook(
                                webhook_url,
                                {"msg_type": "text", "content": {"text": fb_txt}},
                            )
                            fallback_text_used = True
                    else:
                        notify_res = prov.post_webhook(
                            webhook_url,
                            {"msg_type": "text", "content": {"text": text_body or title}},
                        )
                    msg_id = "webhook"
                elif sub_type == "file" or payload.get("file_b64"):
                    fname = str(payload.get("file_name") or "report.xlsx")
                    fbytes = base64.b64decode(str(payload.get("file_b64") or ""))
                    rid_type = "chat_id" if (chat_id and not open_id) else "open_id"
                    notify_res = prov.upload_and_send_file(open_id or chat_id, file_name=fname, file_bytes=fbytes, receive_id_type=rid_type)
                    msg_id = str(notify_res.get("message_id") or "")
                elif sub_type == "post" or post_obj is not None:
                    rid_type = "chat_id" if (chat_id and not open_id) else "open_id"
                    notify_res = prov.send_im_message(
                        open_id or chat_id,
                        receive_id_type=rid_type,
                        msg_type="post",
                        content_obj=post_obj or ensure_post_action_link({"zh_cn": {"title": title, "content": [[{"tag": "text", "text": text_body_raw or title}]]}}, action_url, action_label),
                    )
                    msg_id = str(notify_res.get("message_id") or "")
                elif sub_type == "chat_card" or (chat_id and card_obj):
                    try:
                        notify_res = prov.send_im_message(chat_id, receive_id_type="chat_id", msg_type="interactive", content_obj=card_obj or {})
                    except Exception:
                        fb_txt = format_buttons_fallback_text(
                            title,
                            cleaned_body or card_preview or text_body_raw,
                            effective_fallback_buttons,
                        )
                        notify_res = prov.send_im_message(chat_id, receive_id_type="chat_id", msg_type="text", content_obj={"text": fb_txt})
                        logged_sub_type = "chat_text"
                        fallback_text_used = True
                    msg_id = str(notify_res.get("message_id") or "")
                elif sub_type == "chat_text" or chat_id:
                    notify_res = prov.send_im_message(chat_id, receive_id_type="chat_id", msg_type="text", content_obj={"text": text_body or title})
                    msg_id = str(notify_res.get("message_id") or "")
                elif sub_type == "interactive" or card_obj:
                    try:
                        notify_res = prov.send_im_message(open_id, receive_id_type="open_id", msg_type="interactive", content_obj=card_obj or {})
                    except Exception:
                        fb_txt = format_buttons_fallback_text(
                            title,
                            cleaned_body or card_preview or text_body_raw,
                            effective_fallback_buttons,
                        )
                        notify_res = prov.send_im_message(open_id, receive_id_type="open_id", msg_type="text", content_obj={"text": fb_txt})
                        logged_sub_type = "text"
                        fallback_text_used = True
                    msg_id = str(notify_res.get("message_id") or "")
                else:
                    notify_res = prov.send_im_message(open_id, receive_id_type="open_id", msg_type="text", content_obj={"text": text_body or title})
                    msg_id = str(notify_res.get("message_id") or "")
                notify_ok = True
                lid = insert_log(
                    conn,
                    system_id=sys_id,
                    system_name=sys_name,
                    scene=scene,
                    rule_id=rule_id,
                    channel="notify",
                    sub_type=logged_sub_type,
                    recipient_key=recipient_key,
                    recipient_name=display_recip,
                    recipient_role=recipient_role,
                    region=region,
                    store_code=store_code,
                    store_name=store_name,
                    biz_key=biz_key,
                    title=title,
                    content_preview=preview,
                    status="sent",
                    remote_id=msg_id,
                    event_uid=(f"{event_uid}:notify" if event_uid else ""),
                )
                log_ids.append(lid)
            except Exception as exc:  # noqa: BLE001
                err_s = str(exc)
                errors.append(err_s)
                lid = insert_log(
                    conn,
                    system_id=sys_id,
                    system_name=sys_name,
                    scene=scene,
                    rule_id=rule_id,
                    channel="notify",
                    sub_type=sub_type,
                    recipient_key=recipient_key,
                    recipient_name=display_recip,
                    recipient_role=recipient_role,
                    region=region,
                    store_code=store_code,
                    store_name=store_name,
                    biz_key=biz_key,
                    title=title,
                    content_preview=preview,
                    status="failed",
                    error_message=err_s,
                    event_uid=(f"{event_uid}:notify" if event_uid else ""),
                )
                log_ids.append(lid)

    # 2. 执行飞书待办（Todo）分支
    if channel in ("todo", "both"):
        raw_todo = dict(payload.get("todo") or {})
        assignees = [str(x).strip() for x in (raw_todo.get("assignee_open_ids") or []) if str(x).strip()]
        if not assignees and open_id:
            assignees = [open_id]
        raw_todo["assignee_open_ids"] = assignees
        raw_todo.setdefault("summary", title)
        raw_todo.setdefault("description", preview)
        raw_todo.setdefault("origin_name", sys_name)
        raw_todo.setdefault("system", sys_id)
        raw_todo = ensure_todo_action_link(
            raw_todo,
            sys_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            rule_id=rule_id,
            scene=scene,
        )
        todo_summary = str(raw_todo.get("summary") or title).strip()
        todo_action = str(raw_todo.get("action") or "create").strip().lower()
        sub_todo = "todo_complete" if todo_action == "complete" else ("todo_update" if (todo_action == "update" or raw_todo.get("existing_task_guid")) else "todo_create")
        todo_recip_key = (assignees[0] if assignees else recipient_key)

        if dry_run:
            todo_ok = True
            todo_res_dict = {"ok": True, "action": "dry_run", "task_guid": str(raw_todo.get("existing_task_guid") or "")}
            lid = insert_log(
                conn,
                system_id=sys_id,
                system_name=sys_name,
                scene=scene,
                rule_id=rule_id,
                channel="todo",
                sub_type=sub_todo,
                recipient_key=todo_recip_key,
                recipient_name=display_recip,
                recipient_role=recipient_role,
                region=region,
                store_code=store_code,
                store_name=store_name,
                biz_key=biz_key,
                title=todo_summary,
                content_preview=str(raw_todo.get("description") or preview),
                status="dry_run",
                event_uid=(f"{event_uid}:todo" if event_uid else ""),
            )
            log_ids.append(lid)
        elif resolve_err and not assignees and todo_action != "complete":
            errors.append(resolve_err)
            todo_res_dict = {"ok": False, "action": "error", "error": resolve_err}
            lid = insert_log(
                conn,
                system_id=sys_id,
                system_name=sys_name,
                scene=scene,
                rule_id=rule_id,
                channel="todo",
                sub_type=sub_todo,
                recipient_key=todo_recip_key,
                recipient_name=display_recip,
                recipient_role=recipient_role,
                region=region,
                store_code=store_code,
                store_name=store_name,
                biz_key=biz_key,
                title=todo_summary,
                content_preview=str(raw_todo.get("description") or preview),
                status="failed",
                error_message=resolve_err,
                event_uid=(f"{event_uid}:todo" if event_uid else ""),
            )
            log_ids.append(lid)
        else:
            tr = prov.execute_todo(raw_todo, dry_run=False)
            todo_ok = bool(tr.ok)
            todo_res_dict = {
                "ok": tr.ok,
                "task_guid": tr.task_guid,
                "url": tr.url,
                "action": tr.action,
                "permission_missing": tr.permission_missing,
                "missing_scopes": tr.missing_scopes,
                "error": mask_sensitive_text(tr.error) if tr.error else "",
            }
            if not tr.ok and tr.error:
                errors.append(tr.error)
            actual_sub = "todo_complete" if tr.action == "completed" else ("todo_update" if tr.action == "updated" else "todo_create")
            st_val = "completed" if tr.action == "completed" else ("sent" if tr.ok else "failed")
            # 若同一任务针对多个执行人，逐人落库以确保「给多少人发了Todo」人数统计精确到人
            target_keys = assignees if assignees else [todo_recip_key]
            for idx, rk in enumerate(target_keys):
                uid_part = f"{event_uid}:todo:{idx}" if event_uid else ""
                rk_name = (
                    display_recip
                    if len(target_keys) == 1
                    else directory.resolve_recipient_name(
                        conn,
                        open_id=rk if rk.startswith("ou_") else "",
                        recipient_key=rk,
                        recipient_name=recipient_name if idx == 0 else "",
                        recipient_role=recipient_role,
                        store_code=store_code,
                        store_name=store_name,
                    )
                )
                lid = insert_log(
                    conn,
                    system_id=sys_id,
                    system_name=sys_name,
                    scene=scene,
                    rule_id=rule_id,
                    channel="todo",
                    sub_type=actual_sub,
                    recipient_key=rk,
                    recipient_name=rk_name,
                    recipient_role=recipient_role,
                    region=region,
                    store_code=store_code,
                    store_name=store_name,
                    biz_key=biz_key,
                    title=todo_summary,
                    content_preview=str(raw_todo.get("description") or preview),
                    status=st_val,
                    error_message=tr.error if not tr.ok else "",
                    remote_id=tr.task_guid,
                    event_uid=uid_part,
                )
                log_ids.append(lid)

    overall_ok = (notify_ok if channel == "notify" else todo_ok if channel == "todo" else (notify_ok or todo_ok))
    return {
        "ok": overall_ok,
        "system_id": sys_id,
        "channel": channel,
        "notify_ok": notify_ok,
        "todo_ok": todo_ok,
        "fallback_text": fallback_text_used,
        "message_id": str(notify_res.get("message_id") or ""),
        "task_guid": str(todo_res_dict.get("task_guid") or ""),
        "notify_result": notify_res,
        "todo_result": todo_res_dict,
        "open_id": open_id,
        "log_ids": log_ids,
        "error": mask_sensitive_text("；".join(errors)),
    }


_OTP_SCENE_LABELS: dict[str, str] = {
    "login": "登录验证码",
    "change_password": "修改密码验证码",
    "bind_phone": "更换绑定手机号验证码",
}


def send_auth_otp(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    provider: FeishuProvider | None = None,
) -> tuple[int, dict[str, Any]]:
    """专用身份验证码飞书私聊发送通道：严格不写 notify_logs、不记录明文验证码、不污染每日通知统计。"""
    prov = provider or FeishuProvider()
    phone = normalize_mobile(payload.get("phone") or "")
    if not re.fullmatch(r"1[3-9]\d{9}", phone):
        return 400, {"ok": False, "error": "invalid_phone", "message": "请输入有效的 11 位手机号"}
    code = re.sub(r"\s+", "", str(payload.get("code") or ""))
    if not re.fullmatch(r"\d{6}", code):
        return 400, {"ok": False, "error": "invalid_code", "message": "验证码格式不正确"}
    try:
        ttl_minutes = max(1, min(int(payload.get("ttl_minutes") or 5), 30))
    except (TypeError, ValueError):
        ttl_minutes = 5
    raw_scene = str(payload.get("scene") or "login").strip().lower()
    scene_label = _OTP_SCENE_LABELS.get(raw_scene, _OTP_SCENE_LABELS["login"])

    # 1) 解析在职飞书账号 open_id
    try:
        resolved = prov.resolve_phones(conn, [phone], use_cache=True)
        open_id = str(resolved.get(phone) or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 502, {"ok": False, "error": "feishu_resolve_failed", "message": f"飞书账号校验失败：{mask_sensitive_text(str(exc))}"}

    if not open_id:
        return 404, {
            "ok": False,
            "error": "phone_not_in_feishu",
            "message": "该手机号未绑定企业飞书账号，请核对后重试",
        }

    # 2) 解析飞书真实姓名（缓存/本地目录优先，缺失时实时调用 contact/v3/users/{open_id}）
    real_name = ""
    try:
        row = conn.execute("SELECT name FROM phone_cache WHERE phone = ?", (phone,)).fetchone()
        if row and row["name"]:
            real_name = directory._clean_real_name(row["name"])
    except Exception:  # noqa: BLE001
        pass
    if not real_name:
        try:
            hit = directory.load_directory(conn).by_phone.get(phone) or {}
            real_name = directory._clean_real_name(hit.get("name") or "")
        except Exception:  # noqa: BLE001
            pass
    if not real_name:
        try:
            prof = prov.get_user_profile(open_id, conn=conn, phone=phone)
            real_name = directory._clean_real_name(prof.get("name") or "")
        except Exception:  # noqa: BLE001
            pass

    # 3) 通过飞书私聊发送简洁验证码卡片（仅允许白名单 scene_label，严禁写 notify_logs 或打印明文验证码）
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": f"兰芯智能保客 · {scene_label}"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"您的{scene_label}为：\n\n**{code}**\n\n"
                        f"{ttl_minutes} 分钟内有效。请勿泄露给他人，如非本人操作请忽略。"
                    ),
                },
            }
        ],
    }
    try:
        res = prov.send_im_message(
            open_id,
            receive_id_type="open_id",
            msg_type="interactive",
            content_obj=card,
        )
    except Exception as exc:  # noqa: BLE001
        return 502, {
            "ok": False,
            "error": "feishu_send_failed",
            "message": f"飞书验证码发送失败：{mask_sensitive_text(str(exc))}",
        }

    return 200, {
        "ok": True,
        "open_id": open_id,
        "name": real_name,
        "message_id": str((res or {}).get("message_id") or ""),
    }


def resolve_open_id_for_auth(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    provider: FeishuProvider | None = None,
) -> tuple[int, dict[str, Any]]:
    """供 Hub 飞书一键登录精准反查 open_id 对应的已有 11 位手机号（三级精准匹配，绝不猜测）。

    1. 查 `lanclaw.sqlite3` `phone_cache`（`WHERE open_id = ?`）；
    2. 查统一人员目录 `directory.load_directory(conn)`（含 `contacts.sqlite3`）；
    3. 若传入 `candidate_phones`，调用飞书 `batch_get_id` 权威验真 `returned_open_id == open_id`，
       命中后写回 `phone_cache` 并返回；未验真绝不返回猜测手机号。
    """
    open_id = str(payload.get("open_id") or "").strip()
    feishu_name = directory._clean_real_name(payload.get("name") or "")
    if not open_id or not open_id.startswith("ou_"):
        return 400, {"ok": False, "error": "invalid_open_id", "message": "无效的飞书 open_id"}

    # Tier 1: phone_cache
    try:
        row = conn.execute(
            """
            SELECT phone, name FROM phone_cache
            WHERE open_id = ?
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (open_id,),
        ).fetchone()
        if row:
            ph = normalize_mobile(row["phone"] or "")
            if len(ph) == 11 and ph.startswith("1"):
                nm = feishu_name or directory._clean_real_name(row["name"] or "")
                return 200, {
                    "ok": True,
                    "found": True,
                    "phone": ph,
                    "open_id": open_id,
                    "name": nm,
                    "source": "phone_cache",
                }
    except Exception:  # noqa: BLE001
        pass

    # Tier 2: unified directory (contacts.sqlite3 / store_directory.json / recipients)
    try:
        staff_dir = directory.load_directory(conn)
        hit = staff_dir.by_open_id.get(open_id)
        if hit:
            ph = normalize_mobile(hit.get("phone") or "")
            if len(ph) == 11 and ph.startswith("1"):
                nm = feishu_name or directory._clean_real_name(hit.get("name") or "")
                directory.upsert_phone_cache(conn, ph, open_id, nm)
                return 200, {
                    "ok": True,
                    "found": True,
                    "phone": ph,
                    "open_id": open_id,
                    "name": nm,
                    "source": "directory",
                }
    except Exception:  # noqa: BLE001
        pass

    # Tier 3: authoritative verification of candidate_phones via Feishu batch_get_id
    raw_cands = payload.get("candidate_phones")
    candidates: list[str] = []
    if isinstance(raw_cands, list):
        seen: set[str] = set()
        for item in raw_cands:
            d = normalize_mobile(item)
            if len(d) == 11 and d.startswith("1") and d not in seen:
                seen.add(d)
                candidates.append(d)
                if len(candidates) >= 20:
                    break

    if candidates:
        prov = provider or FeishuProvider()
        resolved_map: dict[str, str] = {}
        try:
            if hasattr(prov, "batch_get_open_ids_by_phones"):
                resolved_map = prov.batch_get_open_ids_by_phones(candidates)
            elif hasattr(prov, "resolve_phones"):
                resolved_map = prov.resolve_phones(conn, candidates, use_cache=False)
        except Exception:  # noqa: BLE001
            resolved_map = {}

        for cand_phone in candidates:
            returned_oid = str(resolved_map.get(cand_phone) or "").strip()
            if returned_oid and returned_oid == open_id:
                directory.upsert_phone_cache(conn, cand_phone, open_id, feishu_name)
                return 200, {
                    "ok": True,
                    "found": True,
                    "phone": cand_phone,
                    "open_id": open_id,
                    "name": feishu_name,
                    "source": "feishu_batch_get_id",
                }

    return 200, {
        "ok": True,
        "found": False,
        "phone": "",
        "open_id": open_id,
        "name": feishu_name,
        "source": "",
    }


def complete_todo_unified(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    provider: FeishuProvider | None = None,
) -> dict[str, Any]:
    prov = provider or FeishuProvider()
    raw_sys = payload.get("system_id") or payload.get("system")
    sys_id = normalize_system_id(raw_sys, payload.get("system_name"))
    guid = str(payload.get("task_guid") or "").strip()
    dry_run = bool(payload.get("dry_run", False))
    tr = prov.execute_todo({"action": "complete", "task_guid": guid}, dry_run=dry_run)
    # 尝试从库中反查原任务所属系统、接收人与标题，使闭环记录归属与上下文完整
    orig = conn.execute(
        "SELECT system_id, system_name, recipient_key, recipient_name, recipient_role, region, store_code, store_name, biz_key, title FROM notify_logs WHERE remote_id=? AND channel='todo' ORDER BY id ASC LIMIT 1",
        (guid,),
    ).fetchone()
    if orig and orig["system_id"] and (not raw_sys or sys_id == "lanclaw"):
        sys_id = normalize_system_id(orig["system_id"], orig["system_name"])
    spec = get_system_spec(sys_id)
    orig_rk = str(orig["recipient_key"]) if orig else ""
    orig_rn = directory.resolve_recipient_name(
        conn,
        open_id=orig_rk if orig_rk.startswith("ou_") else "",
        recipient_key=orig_rk,
        recipient_name=str(orig["recipient_name"]) if orig else "",
        recipient_role=str(orig["recipient_role"]) if orig else "",
        store_code=str(orig["store_code"]) if orig else "",
        store_name=str(orig["store_name"]) if orig else "",
    )
    insert_log(
        conn,
        system_id=sys_id,
        system_name=spec["name"],
        scene=str(payload.get("scene") or "待办自动闭环"),
        channel="todo",
        sub_type="todo_complete",
        recipient_key=orig_rk,
        recipient_name=orig_rn,
        recipient_role=str(orig["recipient_role"]) if orig else "",
        region=str(orig["region"]) if orig else "",
        store_code=str(orig["store_code"]) if orig else "",
        store_name=str(orig["store_name"]) if orig else "",
        biz_key=str(payload.get("biz_key") or (orig["biz_key"] if orig else "") or ""),
        title=str(orig["title"]) if orig else "飞书待办已完成闭环",
        content_preview="业务事项已处理完毕，飞书待办自动标记完成。",
        status="dry_run" if dry_run else ("completed" if tr.ok else "failed"),
        error_message=tr.error if not tr.ok else "",
        remote_id=guid,
    )
    return {
        "ok": tr.ok,
        "todo_ok": tr.ok,
        "task_guid": guid,
        "todo_result": {
            "ok": tr.ok,
            "task_guid": guid,
            "action": tr.action,
            "permission_missing": tr.permission_missing,
            "missing_scopes": tr.missing_scopes,
            "error": mask_sensitive_text(tr.error) if tr.error else "",
        },
        "error": mask_sensitive_text(tr.error) if tr.error else "",
    }


def patch_card_unified(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    provider: FeishuProvider | None = None,
) -> dict[str, Any]:
    prov = provider or FeishuProvider()
    raw_sys = payload.get("system_id") or payload.get("system")
    sys_id = normalize_system_id(raw_sys, payload.get("system_name"))
    mid = str(payload.get("message_id") or "").strip()
    orig = conn.execute(
        "SELECT system_id, system_name, recipient_key, recipient_name, recipient_role, region, store_code, store_name, biz_key FROM notify_logs WHERE remote_id=? AND channel='notify' ORDER BY id ASC LIMIT 1",
        (mid,),
    ).fetchone()
    if orig and orig["system_id"] and (not raw_sys or sys_id == "lanclaw"):
        sys_id = normalize_system_id(orig["system_id"], orig["system_name"])
    spec = get_system_spec(sys_id)
    card = payload.get("card") if isinstance(payload.get("card"), dict) else {}
    c_title, c_prev = extract_card_title_and_preview(card)
    orig_rk = str(orig["recipient_key"]) if orig else ""
    orig_rn = directory.resolve_recipient_name(
        conn,
        open_id=orig_rk if orig_rk.startswith("ou_") else "",
        recipient_key=orig_rk,
        recipient_name=str(orig["recipient_name"]) if orig else "",
        recipient_role=str(orig["recipient_role"]) if orig else "",
        store_code=str(orig["store_code"]) if orig else "",
        store_name=str(orig["store_name"]) if orig else "",
    ) if orig else ""
    ctx_kwargs = {
        "recipient_key": orig_rk,
        "recipient_name": orig_rn,
        "recipient_role": str(orig["recipient_role"]) if orig else "",
        "region": str(orig["region"]) if orig else "",
        "store_code": str(orig["store_code"]) if orig else "",
        "store_name": str(orig["store_name"]) if orig else "",
        "biz_key": str(payload.get("biz_key") or (orig["biz_key"] if orig else "") or ""),
    }
    try:
        data = prov.patch_card(mid, card)
        insert_log(
            conn,
            system_id=sys_id,
            system_name=spec["name"],
            scene=str(payload.get("scene") or "交互卡片状态更新"),
            channel="notify",
            sub_type="card_patch",
            title=c_title or "交互卡片已更新",
            content_preview=c_prev,
            status="sent",
            remote_id=mid,
            **ctx_kwargs,
        )
        return {"ok": True, "data": data}
    except Exception as exc:  # noqa: BLE001
        insert_log(
            conn,
            system_id=sys_id,
            system_name=spec["name"],
            scene=str(payload.get("scene") or "交互卡片状态更新"),
            channel="notify",
            sub_type="card_patch",
            title=c_title or "交互卡片更新失败",
            content_preview=c_prev,
            status="failed",
            error_message=str(exc),
            remote_id=mid,
            **ctx_kwargs,
        )
        return {"ok": False, "error": mask_sensitive_text(str(exc))}


# --------------------------------------------------------------------------- 统计分析与日志筛选查询
def query_dashboard_stats(
    conn: sqlite3.Connection,
    *,
    date_from: str = "",
    date_to: str = "",
    system_id: str = "",
) -> dict[str, Any]:
    """查询每日×各系统给多少人打了通知、发了多少条通知、给多少人发了待办、待办闭环与趋势。"""
    today = config.beijing_today_str()
    if not date_to:
        date_to = today
    if not date_from:
        date_from = (config.beijing_now() - timedelta(days=29)).strftime("%Y-%m-%d")

    where = ["log_date >= ?", "log_date <= ?"]
    params: list[Any] = [date_from, date_to]
    if system_id:
        where.append("system_id = ?")
        params.append(normalize_system_id(system_id))
    w_sql = " AND ".join(where)

    # 1. 今日实时 KPI
    t_where = "log_date = ? AND status <> 'dry_run'" + (" AND system_id = ?" if system_id else "")
    t_params = [today] + ([normalize_system_id(system_id)] if system_id else [])
    today_row = conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
            COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
            COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
            COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count
        FROM notify_logs
        WHERE {t_where}
        """,
        t_params,
    ).fetchone()

    # 2. 所选时间区间总 KPI
    range_row = conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
            COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
            COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
            COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
            COALESCE(SUM(CASE WHEN channel='todo' AND status='completed' THEN 1 ELSE 0 END), 0) AS todo_completed,
            COALESCE(SUM(CASE WHEN status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS ok_total,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_total
        FROM notify_logs
        WHERE {w_sql} AND status <> 'dry_run'
        """,
        params,
    ).fetchone()

    # 3. 核心表：每天 × 每个业务系统统计（给多少人打了通知、给多少人发了Todo）
    daily_system_rows = [
        {**dict(r), "system_name": _resolve_system_name(str(r["system_id"] or ""), str(r["system_name"] or ""))}
        for r in conn.execute(
            f"""
            SELECT
                log_date,
                system_id,
                MAX(system_name) AS system_name,
                COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
                COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
                COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
                COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
                COALESCE(SUM(CASE WHEN channel='todo' AND status='completed' THEN 1 ELSE 0 END), 0) AS todo_completed,
                COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count
            FROM notify_logs
            WHERE {w_sql} AND status <> 'dry_run'
            GROUP BY log_date, system_id
            ORDER BY log_date DESC, (notify_count + todo_count) DESC, system_id ASC
            """,
            params,
        ).fetchall()
    ]

    # 4. 每日跨系统汇总趋势
    daily_totals = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT
                log_date,
                COUNT(DISTINCT system_id) AS active_systems,
                COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
                COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
                COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
                COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
                COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count
            FROM notify_logs
            WHERE {w_sql} AND status <> 'dry_run'
            GROUP BY log_date
            ORDER BY log_date DESC
            """,
            params,
        ).fetchall()
    ]

    # 5. 按业务系统全区间汇总（包含 0 记录的已接入系统）
    by_sys_db = {
        str(r["system_id"]): dict(r)
        for r in conn.execute(
            f"""
            SELECT
                system_id,
                COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
                COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
                COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
                COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
                COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count,
                MAX(created_at) AS last_sent_at
            FROM notify_logs
            WHERE {w_sql} AND status <> 'dry_run'
            GROUP BY system_id
            """,
            params,
        ).fetchall()
    }
    reg_rules = get_registered_systems_rules(conn)
    system_totals: list[dict[str, Any]] = []
    for sid, spec in SYSTEM_CATALOG.items():
        if system_id and sid != normalize_system_id(system_id):
            continue
        hit = by_sys_db.get(sid) or {}
        rules_list = reg_rules.get(sid) or spec.get("default_rules") or []
        enabled_rules = sum(1 for r in rules_list if r.get("enabled", True))
        system_totals.append(
            {
                "system_id": sid,
                "system_name": spec["name"],
                "enabled_rules": enabled_rules,
                "total_rules": len(rules_list),
                "notify_people": int(hit.get("notify_people") or 0),
                "notify_count": int(hit.get("notify_count") or 0),
                "todo_people": int(hit.get("todo_people") or 0),
                "todo_count": int(hit.get("todo_count") or 0),
                "failed_count": int(hit.get("failed_count") or 0),
                "last_sent_at": str(hit.get("last_sent_at") or "—"),
            }
        )
    system_totals.sort(key=lambda x: (-(x["notify_count"] + x["todo_count"]), x["system_id"]))

    ok_n = int(range_row["ok_total"] or 0)
    fail_n = int(range_row["failed_total"] or 0)
    denom = ok_n + fail_n
    success_rate = f"{(ok_n / denom * 100):.1f}%" if denom > 0 else "100.0%"

    return {
        "date_from": date_from,
        "date_to": date_to,
        "system_id": system_id,
        "today": {
            "date": today,
            "notify_people": int(today_row["notify_people"] or 0),
            "notify_count": int(today_row["notify_count"] or 0),
            "todo_people": int(today_row["todo_people"] or 0),
            "todo_count": int(today_row["todo_count"] or 0),
        },
        "range": {
            "notify_people": int(range_row["notify_people"] or 0),
            "notify_count": int(range_row["notify_count"] or 0),
            "todo_people": int(range_row["todo_people"] or 0),
            "todo_count": int(range_row["todo_count"] or 0),
            "todo_completed": int(range_row["todo_completed"] or 0),
            "ok_total": ok_n,
            "failed_total": fail_n,
            "success_rate": success_rate,
        },
        "daily_system_rows": daily_system_rows,
        "daily_totals": daily_totals,
        "system_totals": system_totals,
    }


def query_logs(
    conn: sqlite3.Connection,
    *,
    system: str = "",
    channel: str = "",
    role: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    recipient: str = "",
    q: str = "",
    page: int = 1,
    per_page: int = 40,
    max_per_page: int = 500,
) -> dict[str, Any]:
    where: list[str] = ["1=1"]
    params: list[Any] = []

    if system:
        where.append("system_id = ?")
        params.append(normalize_system_id(system))
    if channel in ("notify", "todo"):
        where.append("channel = ?")
        params.append(channel)
    if role:
        where.append("recipient_role = ?")
        params.append(role)
    if status:
        where.append("status = ?")
        params.append(status)
    if date_from:
        where.append("log_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("log_date <= ?")
        params.append(date_to)
    if recipient.strip():
        rk = f"%{recipient.strip()}%"
        where.append("(recipient_name LIKE ? OR recipient_key LIKE ?)")
        params.extend([rk, rk])
    if q.strip():
        kw = f"%{q.strip()}%"
        where.append(
            "(recipient_name LIKE ? OR store_name LIKE ? OR store_code LIKE ? OR region LIKE ? OR scene LIKE ? OR title LIKE ? OR content_preview LIKE ? OR biz_key LIKE ?)"
        )
        params.extend([kw] * 8)

    w_sql = " AND ".join(where)
    agg = conn.execute(
        f"""
        SELECT
            COUNT(*) AS total,
            COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
            COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
            COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
            COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) AS failed_count
        FROM notify_logs
        WHERE {w_sql}
        """,
        params,
    ).fetchone()

    total = int(agg["total"] or 0)
    per_page = max(1, min(int(per_page), max(1, int(max_per_page))))
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(int(page), pages))
    offset = (page - 1) * per_page

    rows = conn.execute(
        f"""
        SELECT
            id, created_at, log_date, system_id, system_name, scene, rule_id,
            channel, sub_type, recipient_key, recipient_name, recipient_role,
            region, store_code, store_name, biz_key,
            title, content_preview, status, error_message
        FROM notify_logs
        WHERE {w_sql}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (*params, per_page, offset),
    ).fetchall()

    # 近 7 日触达统计（供子系统通知管理页 KPI 拉取，跨通道按接收人严格去重）
    d7 = (config.beijing_now() - timedelta(days=6)).strftime("%Y-%m-%d")
    d7_where = "log_date >= ? AND status <> 'dry_run'" + (" AND system_id = ?" if system else "")
    d7_params = [d7] + ([normalize_system_id(system)] if system else [])
    d7_row = conn.execute(
        f"""
        SELECT
            COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS np,
            COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS tp,
            COUNT(DISTINCT CASE WHEN ((channel='notify' AND sub_type<>'card_patch' AND status='sent') OR (channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed'))) AND recipient_key<>'' THEN recipient_key END) AS all_p
        FROM notify_logs
        WHERE {d7_where}
        """,
        d7_params,
    ).fetchone()

    staff_dir = directory.load_directory(conn)
    formatted: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["system_name"] = _resolve_system_name(str(d.get("system_id") or ""), str(d.get("system_name") or ""))
        rk_val = str(d.pop("recipient_key", "") or "")
        rn_val = str(d.get("recipient_name") or "").strip()
        if directory.is_placeholder_or_phone_name(rn_val):
            is_grp = d.get("sub_type") in ("chat_text", "chat_card", "webhook") or rk_val.startswith("oc_")
            d["recipient_name"] = staff_dir.resolve_name(
                open_id=rk_val if rk_val.startswith("ou_") else "",
                recipient_key=rk_val,
                recipient_name=rn_val,
                recipient_role=str(d.get("recipient_role") or ""),
                store_code=str(d.get("store_code") or ""),
                store_name=str(d.get("store_name") or ""),
                is_group=is_grp,
            )
        for text_col in (
            "scene",
            "recipient_name",
            "region",
            "store_name",
            "biz_key",
            "title",
            "content_preview",
            "error_message",
        ):
            if text_col in d and isinstance(d[text_col], str) and d[text_col]:
                d[text_col] = mask_sensitive_text(d[text_col])
        d["channel_label"] = CHANNEL_LABELS.get(d["channel"], d["channel"])
        d["sub_type_label"] = SUBTYPE_LABELS.get(d["sub_type"], d["sub_type"] or d["channel_label"])
        d["role_label"] = ROLE_LABELS.get(d["recipient_role"], d["recipient_role"] or "—")
        d["status_label"] = STATUS_LABELS.get(d["status"], d["status"])
        formatted.append(d)

    return {
        "logs": formatted,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "summary": {
            "notify_people": int(agg["notify_people"] or 0),
            "notify_count": int(agg["notify_count"] or 0),
            "todo_people": int(agg["todo_people"] or 0),
            "todo_count": int(agg["todo_count"] or 0),
            "failed_count": int(agg["failed_count"] or 0),
            "people_7d": int(d7_row["all_p"] or 0),
            "notify_people_7d": int(d7_row["np"] or 0),
            "todo_people_7d": int(d7_row["tp"] or 0),
        },
    }


RULE_AUDIT_ACTION_LABELS = {
    "create": "新建规则",
    "update": "修改配置",
    "enable": "启用规则",
    "disable": "停用规则",
    "reset": "恢复默认",
    "delete": "删除规则",
    "sync": "同步配置",
}


def _normalize_registered_rule(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    raw_en = out.get("enabled", True)
    if isinstance(raw_en, str):
        out["enabled"] = raw_en.strip().lower() not in ("0", "false", "off", "no")
    else:
        out["enabled"] = bool(raw_en)
    mode = str(out.get("delivery_mode") or "").strip().lower()
    if mode not in ("notify", "todo", "both"):
        send_n = bool(out.get("send_notify", True))
        send_t = bool(out.get("send_todo", out.get("create_todo", False)))
        mode = "both" if (send_n and send_t) else ("todo" if send_t else "notify")
    out["delivery_mode"] = mode
    out["name"] = mask_sensitive_text(str(out.get("name") or out.get("id") or "未命名规则").strip())[:120]
    return _mask_rule_snapshot(out)


def _summarize_rules(rules: list[dict[str, Any]]) -> dict[str, int]:
    enabled = [r for r in rules if r.get("enabled", True)]
    return {
        "total_rules": len(rules),
        "enabled_rules": len(enabled),
        "disabled_rules": len(rules) - len(enabled),
        "notify_rules": sum(1 for r in enabled if r.get("delivery_mode") in ("notify", "both")),
        "todo_rules": sum(1 for r in enabled if r.get("delivery_mode") in ("todo", "both")),
    }


def insert_rule_audit(
    conn: sqlite3.Connection,
    *,
    system_id: str,
    actor: str = "管理员",
    action: str = "update",
    rule_id: str = "",
    rule_name: str = "",
    summary: str = "",
    created_at: str = "",
) -> int:
    sid = normalize_system_id(system_id)
    spec = get_system_spec(sid)
    ts = str(created_at or config.beijing_now_str()).strip()
    if "T" in ts:
        ts = ts.replace("T", " ")[:19]
    resolved_actor = directory.resolve_actor_name(conn, str(actor or "管理员"))
    with conn:
        cur = conn.execute(
            """
            INSERT INTO rule_audit_logs (created_at, system_id, system_name, actor, action, rule_id, rule_name, summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ts,
                sid,
                spec["name"],
                resolved_actor[:80],
                str(action or "update").strip()[:30],
                str(rule_id or "").strip()[:80],
                mask_sensitive_text(str(rule_name or "").strip())[:120],
                mask_sensitive_text(str(summary or "").strip())[:300],
            ),
        )
        return int(cur.lastrowid or 0)


def query_rule_audit(
    conn: sqlite3.Connection,
    *,
    system: str = "",
    limit: int = 30,
) -> list[dict[str, Any]]:
    where = "WHERE system_id = ?" if system else ""
    params: list[Any] = [normalize_system_id(system)] if system else []
    lim = max(1, min(int(limit), 200))
    rows = conn.execute(
        f"""
        SELECT id, created_at, system_id, system_name, actor, action, rule_id, rule_name, summary
        FROM rule_audit_logs
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (*params, lim),
    ).fetchall()
    staff_dir = directory.load_directory(conn)
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        d["system_name"] = _resolve_system_name(str(d.get("system_id") or ""), str(d.get("system_name") or ""))
        if directory.is_phone_like(str(d.get("actor") or "")):
            d["actor"] = staff_dir.resolve_actor(str(d.get("actor") or ""))
        for col in ("actor", "rule_name", "summary"):
            if isinstance(d.get(col), str) and d[col]:
                d[col] = mask_sensitive_text(d[col])
        d["action_label"] = RULE_AUDIT_ACTION_LABELS.get(d["action"], d["action"])
        out.append(d)
    return out


def save_system_rules_registry(
    conn: sqlite3.Connection,
    system_id: str,
    rules: list[dict[str, Any]],
    *,
    system_name: str = "",
    manage_path: str = "/notifications",
    actor: str = "",
    change_summary: str = "",
    audit_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    sid = normalize_system_id(system_id, system_name)
    spec = get_system_spec(sid)
    normalized = [
        _normalize_registered_rule(r)
        for r in rules
        if isinstance(r, dict) and not is_removed_group_assign_rule(r, system_id=sid)
    ]
    now_ts = config.beijing_now_str()
    raw_actor = str(
        (audit_entry or {}).get("actor") if isinstance(audit_entry, dict) else ""
    ).strip() or str(actor or "").strip()
    if not raw_actor and normalized:
        raw_actor = str(normalized[0].get("updated_by") or "").strip()
    clean_actor = directory.resolve_actor_name(conn, raw_actor) if raw_actor else ""
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO system_rules_registry(system_id, system_name, manage_path, rules_json, updated_at, updated_by)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                spec["name"],
                str(manage_path or spec.get("manage_path") or "/notifications"),
                json.dumps(normalized, ensure_ascii=False),
                now_ts,
                clean_actor,
            ),
        )
    if isinstance(audit_entry, dict) and (audit_entry.get("summary") or audit_entry.get("action")):
        insert_rule_audit(
            conn,
            system_id=sid,
            actor=str(audit_entry.get("actor") or clean_actor or "管理员"),
            action=str(audit_entry.get("action") or "update"),
            rule_id=str(audit_entry.get("rule_id") or ""),
            rule_name=str(audit_entry.get("rule_name") or ""),
            summary=str(audit_entry.get("summary") or change_summary or "更新通知规则"),
            created_at=str(audit_entry.get("ts") or now_ts),
        )
    elif change_summary:
        insert_rule_audit(
            conn,
            system_id=sid,
            actor=clean_actor or "管理员",
            action="update",
            summary=str(change_summary),
            created_at=now_ts,
        )
    return {
        "system_id": sid,
        "system_name": spec["name"],
        "manage_path": str(manage_path or spec.get("manage_path") or "/notifications"),
        "rules": normalized,
        "summary": _summarize_rules(normalized),
        "updated_at": now_ts,
        "updated_by": clean_actor,
    }


def get_system_config_registry(conn: sqlite3.Connection, system_id: str) -> dict[str, Any]:
    sid = normalize_system_id(system_id)
    spec = get_system_spec(sid)
    row = conn.execute(
        "SELECT system_id, system_name, manage_path, rules_json, updated_at, updated_by FROM system_rules_registry WHERE system_id=?",
        (sid,),
    ).fetchone()
    if row is not None:
        try:
            parsed = json.loads(str(row["rules_json"] or "[]"))
            rules = [
                _normalize_registered_rule(x)
                for x in parsed
                if isinstance(x, dict) and not is_removed_group_assign_rule(x, system_id=sid)
            ]
        except ValueError:
            rules = []
        raw_upd_by = str(row["updated_by"] or "")
        clean_upd_by = (
            directory.resolve_actor_name(conn, raw_upd_by)
            if (raw_upd_by and directory.is_phone_like(raw_upd_by))
            else mask_sensitive_text(raw_upd_by)
        )
        return {
            "system_id": sid,
            "system_name": spec["name"],
            "manage_path": str(row["manage_path"] or spec.get("manage_path") or "/notifications"),
            "rules": rules,
            "summary": _summarize_rules(rules),
            "updated_at": str(row["updated_at"] or ""),
            "updated_by": clean_upd_by,
            "source": "registry",
        }
    defaults = [_normalize_registered_rule(r) for r in (spec.get("default_rules") or [])]
    return {
        "system_id": sid,
        "system_name": spec["name"],
        "manage_path": str(spec.get("manage_path") or "/notifications"),
        "rules": defaults,
        "summary": _summarize_rules(defaults),
        "updated_at": "",
        "updated_by": "",
        "source": "default",
    }


def list_all_system_configs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [get_system_config_registry(conn, sid) for sid in SYSTEM_CATALOG.keys()]


def get_registered_systems_rules(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    rows = conn.execute("SELECT system_id, rules_json FROM system_rules_registry").fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        try:
            parsed = json.loads(str(r["rules_json"] or "[]"))
            if isinstance(parsed, list):
                sid_r = str(r["system_id"])
                out[sid_r] = [
                    _normalize_registered_rule(x)
                    for x in parsed
                    if isinstance(x, dict) and not is_removed_group_assign_rule(x, system_id=sid_r)
                ]
        except ValueError:
            pass
    return out


def list_all_systems_overview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    reg_rows = {
        str(r["system_id"]): dict(r)
        for r in conn.execute(
            "SELECT system_id, manage_path, rules_json, updated_at, updated_by FROM system_rules_registry"
        ).fetchall()
    }
    stats_map = {
        str(r["system_id"]): dict(r)
        for r in conn.execute(
            """
            SELECT
                system_id,
                COUNT(DISTINCT CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' AND recipient_key<>'' THEN recipient_key END) AS notify_people,
                COALESCE(SUM(CASE WHEN channel='notify' AND sub_type<>'card_patch' AND status='sent' THEN 1 ELSE 0 END), 0) AS notify_count,
                COUNT(DISTINCT CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') AND recipient_key<>'' THEN recipient_key END) AS todo_people,
                COALESCE(SUM(CASE WHEN channel='todo' AND sub_type IN ('todo_create','todo_update') AND status IN ('sent','completed') THEN 1 ELSE 0 END), 0) AS todo_count,
                MAX(created_at) AS last_sent_at
            FROM notify_logs
            WHERE status <> 'dry_run'
            GROUP BY system_id
            """
        ).fetchall()
    }
    staff_dir = directory.load_directory(conn)
    items: list[dict[str, Any]] = []
    for sid, spec in SYSTEM_CATALOG.items():
        reg_row = reg_rows.get(sid)
        rules: list[dict[str, Any]] = []
        if reg_row:
            try:
                parsed = json.loads(str(reg_row.get("rules_json") or "[]"))
                if isinstance(parsed, list):
                    rules = [
                        _normalize_registered_rule(x)
                        for x in parsed
                        if isinstance(x, dict) and not is_removed_group_assign_rule(x, system_id=sid)
                    ]
            except ValueError:
                rules = []
        if not rules and not reg_row:
            rules = [_normalize_registered_rule(r) for r in (spec.get("default_rules") or [])]
        rule_sum = _summarize_rules(rules)
        st = stats_map.get(sid) or {}
        raw_upd_by = str((reg_row or {}).get("updated_by") or "")
        clean_upd_by = staff_dir.resolve_actor(raw_upd_by) if (raw_upd_by and directory.is_phone_like(raw_upd_by)) else raw_upd_by
        items.append(
            {
                "id": sid,
                "name": spec["name"],
                "description": spec.get("description", ""),
                "local_url": spec.get("local_url", ""),
                "gateway_prefix": spec.get("gateway_prefix", ""),
                "manage_path": str((reg_row or {}).get("manage_path") or spec.get("manage_path") or "/notifications"),
                "rules": rules,
                "enabled_rules": rule_sum["enabled_rules"],
                "disabled_rules": rule_sum["disabled_rules"],
                "notify_rules": rule_sum["notify_rules"],
                "todo_rules": rule_sum["todo_rules"],
                "rules_updated_at": str((reg_row or {}).get("updated_at") or ""),
                "rules_updated_by": clean_upd_by,
                "notify_people": int(st.get("notify_people") or 0),
                "notify_count": int(st.get("notify_count") or 0),
                "todo_people": int(st.get("todo_people") or 0),
                "todo_count": int(st.get("todo_count") or 0),
                "last_sent_at": str(st.get("last_sent_at") or "—"),
            }
        )
    return items


def _safe_excel_val(v: Any) -> Any:
    if isinstance(v, str) and v and v[0] in ("=", "+", "-", "@"):
        return "'" + v
    return v


def _style_worksheet(ws: Any, widths: list[int]) -> None:
    fill = PatternFill("solid", fgColor="EFF6FF")
    font = Font(bold=True, color="0F172A")
    ws.freeze_panes = "A2"
    for idx, cell in enumerate(ws[1], start=1):
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(vertical="center")
        if idx <= len(widths):
            ws.column_dimensions[get_column_letter(idx)].width = widths[idx - 1]


def export_daily_stats_xlsx(stats: dict[str, Any]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "每日各系统统计"
    ws.append(["日期", "业务系统", "通知人数（去重）", "通知条数", "待办人数（去重）", "待办条数", "待办闭环数", "失败条数"])
    for r in stats.get("daily_system_rows") or []:
        ws.append([
            _safe_excel_val(r["log_date"]),
            _safe_excel_val(r["system_name"]),
            int(r["notify_people"]),
            int(r["notify_count"]),
            int(r["todo_people"]),
            int(r["todo_count"]),
            int(r["todo_completed"]),
            int(r["failed_count"]),
        ])
    _style_worksheet(ws, [14, 22, 18, 14, 18, 14, 14, 12])

    ws2 = wb.create_sheet("按系统汇总")
    ws2.append(["业务系统", "启用规则数", "通知人数（去重）", "通知条数", "待办人数（去重）", "待办条数", "失败条数", "最近发送时间"])
    for s in stats.get("system_totals") or []:
        ws2.append([
            _safe_excel_val(s["system_name"]),
            int(s["enabled_rules"]),
            int(s["notify_people"]),
            int(s["notify_count"]),
            int(s["todo_people"]),
            int(s["todo_count"]),
            int(s["failed_count"]),
            _safe_excel_val(s["last_sent_at"]),
        ])
    _style_worksheet(ws2, [22, 14, 18, 14, 18, 14, 12, 22])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_logs_xlsx(logs: list[dict[str, Any]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "通知与待办日志"
    ws.append(["发送时间", "业务系统", "触发场景", "发送形式", "细分类型", "接收对象", "接收角色", "区域", "门店", "标题", "内容摘要", "状态", "异常说明"])
    for item in logs:
        ws.append([
            _safe_excel_val(item.get("created_at") or ""),
            _safe_excel_val(item.get("system_name") or ""),
            _safe_excel_val(mask_sensitive_text(item.get("scene") or "")),
            _safe_excel_val(item.get("channel_label") or ""),
            _safe_excel_val(item.get("sub_type_label") or ""),
            _safe_excel_val(mask_sensitive_text(item.get("recipient_name") or "")),
            _safe_excel_val(item.get("role_label") or ""),
            _safe_excel_val(mask_sensitive_text(item.get("region") or "")),
            _safe_excel_val(mask_sensitive_text(item.get("store_name") or item.get("store_code") or "")),
            _safe_excel_val(mask_sensitive_text(item.get("title") or "")),
            _safe_excel_val(mask_sensitive_text(item.get("content_preview") or "")),
            _safe_excel_val(item.get("status_label") or ""),
            _safe_excel_val(mask_sensitive_text(item.get("error_message") or "")),
        ])
    _style_worksheet(ws, [20, 20, 22, 12, 14, 16, 16, 12, 22, 32, 48, 14, 28])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
