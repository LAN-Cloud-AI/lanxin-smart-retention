"""LanClaw 飞书事件与回调共享核心：验签/AES-256-CBC 解密、智能链接预览 `url.preview.get`、机器人自定义底部菜单。

设计硬约束：
1. 链接预览（`url.preview.get`）全程内存/只读索引查询，响应耗时 < 50ms，严禁任何外部慢 IO；
2. 严禁任何 PII 泄露：车辆/车主路由只返回安全脱敏标题，门店路由绝不暴露手机号或邮箱，
   公告路由严格仅当 `status='published' AND target_type='all'` 时返回标题，定向/草稿公告一律泛化回退；
3. 同一套 `build_url_preview` 与 `handle_bot_menu_event` 同时服务 HTTP 回调（`POST /feishu/callback`）
   与 WebSocket 长连接客户端（`lanclaw.ws_runner`）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from lanxin_auth.lanclaw import DEFAULT_PUBLIC_BASE_URL, build_feishu_card
from lanxin_auth.privacy import mask_sensitive_text
from lanxin_auth.store_groups import lookup_store_detail

from . import config
from .feishu_provider import FeishuProvider

logger = logging.getLogger("lanclaw.feishu_callback")

# ------------------------------------------------------------------ 飞书回调加解密与验签
class FeishuCallbackAuthError(ValueError):
    """飞书回调签名、Token 或加密报文校验失败。"""


def _aes_key_from_encrypt_key(encrypt_key: str) -> bytes:
    return hashlib.sha256(str(encrypt_key).encode("utf-8")).digest()


def encrypt_event_payload(payload: dict[str, Any], encrypt_key: str, *, iv: bytes | None = None) -> str:
    """按飞书开放平台 AES-256-CBC + PKCS7 规范加密事件 JSON（用于测试与工具对称性）。"""
    key = _aes_key_from_encrypt_key(encrypt_key)
    iv_bytes = iv if iv is not None else os.urandom(16)
    if len(iv_bytes) != 16:
        raise ValueError("IV 长度必须为 16 字节")
    plain = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv_bytes))
    encryptor = cipher.encryptor()
    ct = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(iv_bytes + ct).decode("ascii")


def decrypt_event_payload(encrypt_str: str, encrypt_key: str) -> dict[str, Any]:
    """按飞书开放平台规范解密 AES-256-CBC 回调密文并返回 JSON 字典。"""
    if not encrypt_key:
        raise FeishuCallbackAuthError("未配置 Encrypt Key，无法解密飞书加密回调")
    try:
        raw = base64.b64decode(str(encrypt_str or "").strip())
    except Exception as exc:  # noqa: BLE001
        raise FeishuCallbackAuthError("加密报文 Base64 格式无效") from exc
    if len(raw) < 32 or (len(raw) - 16) % 16 != 0:
        raise FeishuCallbackAuthError("加密报文长度无效")
    iv = raw[:16]
    ct = raw[16:]
    key = _aes_key_from_encrypt_key(encrypt_key)
    try:
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(ct) + decryptor.finalize()
        unpadder = sym_padding.PKCS7(128).unpadder()
        plain = unpadder.update(padded) + unpadder.finalize()
        obj = json.loads(plain.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FeishuCallbackAuthError("加密报文解密或解析失败") from exc
    if not isinstance(obj, dict):
        raise FeishuCallbackAuthError("解密结果格式无效")
    return obj


def compute_lark_signature(timestamp: str, nonce: str, encrypt_key: str, raw_body: bytes | str) -> str:
    body_str = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body)
    src = f"{timestamp}{nonce}{encrypt_key}{body_str}"
    return hashlib.sha256(src.encode("utf-8")).hexdigest()


def verify_lark_signature(
    timestamp: str,
    nonce: str,
    encrypt_key: str,
    raw_body: bytes | str,
    signature: str,
) -> bool:
    sig = str(signature or "").strip().lower()
    if not (timestamp and nonce and encrypt_key and sig):
        return False
    expected = compute_lark_signature(str(timestamp), str(nonce), str(encrypt_key), raw_body)
    return hmac.compare_digest(expected, sig)


# ------------------------------------------------------------------ 链接预览路由表与零 PII 解析
_BRAND_TITLE = "兰芯智能保客"

_LEGACY_HOST_PREFIX: dict[str, str] = {
    "portal.example.invalid": "",
    "store-timeout-cleaner.example.invalid": "/timeout",
    "lanxin-after-sales-report.example.invalid": "/report",
    "report-lanxin.example.invalid": "/report",
    "nss-lanxin.example.invalid": "/nss",
    "accident-lanxin.example.invalid": "/accident",
    "vip-lanxin.example.invalid": "/vip",
    "dms-lanxin.example.invalid": "/dms",
    "district-lanxin.example.invalid": "/dms",
    "contacts-lanxin.example.invalid": "/contacts",
    "segments-lanxin.example.invalid": "/segments",
    "groups-lanxin.example.invalid": "/segments",
    "lanclaw-lanxin.example.invalid": "/lanclaw",
}

_PREFIX_SYSTEM_META: dict[str, dict[str, str]] = {
    "/dms": {
        "id": "district",
        "name": "DMS 数据同步控制台",
        "desc": "售后业务数据同步与区域日报推送",
        "template": "green",
    },
    "/contacts": {
        "id": "contacts",
        "name": "兰芯联络人",
        "desc": "特约店、服务督导与售后负责人通讯录",
        "template": "blue",
    },
    "/segments": {
        "id": "groups",
        "name": "门店与用户分群",
        "desc": "在网门店名录、门店关联、车主档案、车辆档案与用户分群",
        "template": "purple",
    },
    "/lanclaw": {
        "id": "lanclaw",
        "name": "LanClaw 云爪通知中心",
        "desc": "全系统飞书消息通知与待办统一发送、统计与日志",
        "template": "blue",
    },
    "/timeout": {
        "id": "cleaner",
        "name": "企业微信管理",
        "desc": "门店客户群超时回复核查与服务质量跟进",
        "template": "blue",
    },
    "/report": {
        "id": "report",
        "name": "区域报表",
        "desc": "全国与各区域售后指标总览、明细与豁免审批",
        "template": "blue",
    },
    "/nss": {
        "id": "nss",
        "name": "NSS 问卷提醒",
        "desc": "交付 90 天售后问卷回访提醒",
        "template": "blue",
    },
    "/accident": {
        "id": "accident",
        "name": "事故车提醒",
        "desc": "事故维修超期跟进与飞书提醒",
        "template": "orange",
    },
    "/vip": {
        "id": "vip",
        "name": "VIP 保养提醒",
        "desc": "VIP 客户保养跟进与飞书提醒",
        "template": "blue",
    },
}

_STORE_ROUTE_RE = re.compile(
    r"^/(?P<prefix>segments|contacts|timeout|nss|accident|vip|report)/stores/(?P<code>[^/?#]+)/?$"
)
_VEHICLE_ROUTE_RE = re.compile(r"^/segments/vehicles/[^/?#]+/?$")
_OWNER_ROUTE_RE = re.compile(r"^/segments/owners/[^/?#]+/?$")
_ANNOUNCEMENT_DETAIL_RE = re.compile(r"^/announcements/(?P<ann_id>\d+)/?$")

_STORE_STATUS_LABELS = {
    "active": "在网营业",
    "mapped": "在网营业",
    "retired": "已退网",
    "pending": "待核实",
    "inactive": "已停用",
}


def _normalize_preview_path(url: str) -> tuple[str, str]:
    """解析目标 URL，返回 `(open_url, canonical_path)`，兼容统一网关与旧 `*.example.invalid` 域名。"""
    raw = str(url or "").strip()
    if not raw:
        return f"{DEFAULT_PUBLIC_BASE_URL}/", "/"
    parsed = urllib.parse.urlsplit(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    if not path.startswith("/"):
        path = "/" + path
    if host in _LEGACY_HOST_PREFIX:
        pfx = _LEGACY_HOST_PREFIX[host]
        if pfx and not (path == pfx or path.startswith(pfx + "/")):
            path = f"{pfx}{path}"
    open_url = raw if parsed.scheme in ("http", "https") else f"{DEFAULT_PUBLIC_BASE_URL}{path}"
    return open_url, path


def _lookup_public_announcement(ann_id: int, hub_db_path: str = "") -> dict[str, str] | None:
    """只读打开 Hub SQLite；严格仅当 `status='published' AND target_type='all'` 时返回标题与元数据。"""
    if hub_db_path:
        db_p: Path | None = Path(hub_db_path).expanduser()
    else:
        db_p = config.hub_db_path()
    if db_p is None or not db_p.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{urllib.parse.quote(str(db_p.resolve()), safe='/')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT id, title, author_name, status, target_type, created_at, updated_at
            FROM announcements
            WHERE id = ?
            LIMIT 1
            """,
            (int(ann_id),),
        ).fetchone()
        if row is None:
            return None
        if str(row["status"] or "") != "published" or str(row["target_type"] or "") != "all":
            return None
        title = mask_sensitive_text(str(row["title"] or "").strip())[:100]
        if not title:
            return None
        author = mask_sensitive_text(str(row["author_name"] or "").strip())[:40] or "系统管理员"
        pub_at = str(row["updated_at"] or row["created_at"] or "").strip()[:19]
        return {"title": title, "author_name": author, "published_at": pub_at}
    except Exception:  # noqa: BLE001
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _make_preview_payload(
    *,
    inline_title: str,
    card_title: str,
    body_md: str,
    open_url: str,
    button_label: str = "立即打开",
    template: str = "blue",
    icon_image_key: str = "",
) -> dict[str, Any]:
    clean_inline = mask_sensitive_text(str(inline_title or _BRAND_TITLE).strip())[:120]
    clean_card_title = mask_sensitive_text(str(card_title or clean_inline).strip())[:120]
    clean_body = mask_sensitive_text(str(body_md or "").strip())
    inline: dict[str, Any] = {
        "title": clean_inline,
        "i18n_title": {"zh_cn": clean_inline},
    }
    if icon_image_key:
        inline["image_key"] = str(icon_image_key).strip()
    card_data = build_feishu_card(
        clean_card_title,
        clean_body or "点击下方按钮进入兰芯智能保客工作台。",
        template=template,
        footer=_BRAND_TITLE,
        buttons=[{"label": button_label, "url": open_url, "type": "primary"}],
    )
    return {
        "inline": inline,
        "card": {
            "type": "raw",
            "data": card_data,
        },
    }


def build_url_preview(
    url: str,
    *,
    hub_db_path: str = "",
    icon_image_key: str = "",
) -> dict[str, Any]:
    """智能生成飞书 `url.preview.get` 响应（<50ms、零 PII、覆盖全部 10 系统与详情页）。"""
    open_url, path = _normalize_preview_path(url)
    norm_path = path.rstrip("/") or "/"

    # 1) 单店详情路由（覆盖 7 大业务系统，绝不暴露手机号/邮箱）
    m_store = _STORE_ROUTE_RE.match(path)
    if m_store:
        pfx = "/" + m_store.group("prefix")
        raw_code = urllib.parse.unquote(m_store.group("code")).strip()
        sys_meta = _PREFIX_SYSTEM_META.get(pfx, {"name": "门店档案", "template": "blue"})
        sys_name = sys_meta["name"]
        detail = lookup_store_detail(raw_code)
        if detail.get("found"):
            store_name = mask_sensitive_text(str(detail.get("name") or detail.get("code") or raw_code).strip())
            region = str(detail.get("region") or "").strip() or "—"
            raw_st = str(detail.get("status") or "active").strip().lower()
            status_lbl = _STORE_STATUS_LABELS.get(raw_st, raw_st or "在网营业")
            supervisor = mask_sensitive_text(str(detail.get("supervisor_name") or "").strip()) or "—"
            lines = [
                f"**门店简称**：{store_name}",
                f"**所属大区**：{region}",
                f"**在网状态**：{status_lbl}",
                f"**服务督导**：{supervisor}",
                f"**所属系统**：{sys_name}",
            ]
            return _make_preview_payload(
                inline_title=f"{_BRAND_TITLE} · {store_name}（{sys_name}）",
                card_title=f"{store_name} · {sys_name}",
                body_md="\n".join(lines),
                open_url=open_url,
                button_label="查看门店档案",
                template=sys_meta.get("template", "blue"),
                icon_image_key=icon_image_key,
            )
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 门店档案（{sys_name}）",
            card_title=f"门店档案 · {sys_name}",
            body_md=f"**所属系统**：{sys_name}\n请登录兰芯智能保客工作台查看授权门店详情。",
            open_url=open_url,
            button_label="查看门店档案",
            template=sys_meta.get("template", "blue"),
            icon_image_key=icon_image_key,
        )

    # 2) 车辆 / 车主路由：严格安全脱敏，绝不泄露姓名、手机号、身份证号或 VIN 明细
    if _VEHICLE_ROUTE_RE.match(path):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 车辆档案",
            card_title="车辆档案 · 门店与用户分群",
            body_md="为保护客户隐私，群聊链接预览不展示具体车辆与车主信息。\n请点击下方按钮登录工作台在授权范围内查看。",
            open_url=open_url,
            button_label="登录查看档案",
            template="purple",
            icon_image_key=icon_image_key,
        )
    if _OWNER_ROUTE_RE.match(path):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 车主档案",
            card_title="车主档案 · 门店与用户分群",
            body_md="为保护客户隐私，群聊链接预览不展示任何车主个人信息。\n请点击下方按钮登录工作台在授权范围内查看。",
            open_url=open_url,
            button_label="登录查看档案",
            template="purple",
            icon_image_key=icon_image_key,
        )

    # 3) 公告详情：仅限已发布的全员公开公告返回标题、发布人与发布时间，定向/草稿一律泛化回退
    m_ann = _ANNOUNCEMENT_DETAIL_RE.match(path)
    if m_ann:
        pub = _lookup_public_announcement(int(m_ann.group("ann_id")), hub_db_path=hub_db_path)
        if pub is not None:
            body_lines = [f"**公告标题**：{pub['title']}", f"**发布人**：{pub['author_name']}"]
            if pub["published_at"]:
                body_lines.append(f"**发布时间**：{pub['published_at']}")
            return _make_preview_payload(
                inline_title=f"{_BRAND_TITLE} · 公告：{pub['title']}",
                card_title=f"系统公告 · {pub['title']}",
                body_md="\n".join(body_lines),
                open_url=open_url,
                button_label="查看公告详情",
                template="blue",
                icon_image_key=icon_image_key,
            )
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 系统公告",
            card_title=f"系统公告 · {_BRAND_TITLE}",
            body_md="请登录兰芯智能保客工作台查看授权公告内容。",
            open_url=open_url,
            button_label="查看公告",
            template="blue",
            icon_image_key=icon_image_key,
        )

    # 4) 权限申请与审批路由
    if norm_path == "/access-requests" or norm_path.startswith("/access-requests/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 权限申请",
            card_title=f"权限申请 · {_BRAND_TITLE}",
            body_md="在线申请业务系统只读访问权限并跟踪审批进度。",
            open_url=open_url,
            button_label="前往权限申请",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/admin/access-requests" or norm_path.startswith("/admin/access-requests/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 权限申请审批",
            card_title=f"权限申请审批 · {_BRAND_TITLE}",
            body_md="超级管理员审批内部员工的只读系统权限申请，通过后实时生效。",
            open_url=open_url,
            button_label="进入审批页面",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path.startswith("/report/admin/exemptions"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 区域报表豁免审批",
            card_title="区域报表豁免审批 · 区域报表",
            body_md="审核门店与区域提交的售后指标豁免申请。",
            open_url=open_url,
            button_label="进入豁免审批",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path.startswith("/report/admin/exclusions"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 区域报表剔除审批",
            card_title="区域报表剔除审批 · 区域报表",
            body_md="审核区域报表异常工单与指标剔除申请。",
            open_url=open_url,
            button_label="进入剔除审批",
            template="blue",
            icon_image_key=icon_image_key,
        )

    # 5) 门户核心页
    if norm_path == "/":
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 工作台首页",
            card_title=f"{_BRAND_TITLE} · 工作台首页",
            body_md="统一访问核心中台、业务应用、网点地图、系统公告与个人权限中心。",
            open_url=open_url,
            button_label="打开工作台",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/announcements":
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 公告中心",
            card_title=f"公告中心 · {_BRAND_TITLE}",
            body_md="查看系统通知、运营公告与已读回执记录。",
            open_url=open_url,
            button_label="打开公告中心",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/admin/announcements":
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 公告管理",
            card_title=f"公告管理 · {_BRAND_TITLE}",
            body_md="发布全员或定向系统公告，查看成员阅读进度。",
            open_url=open_url,
            button_label="打开公告管理",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/admin/accounts" or norm_path.startswith("/admin/accounts/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 权限与账号管理",
            card_title=f"权限与账号管理 · {_BRAND_TITLE}",
            body_md="统一管理角色权限模板、账号数据范围与系统访问权限。",
            open_url=open_url,
            button_label="进入权限中心",
            template="blue",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/account":
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 个人中心",
            card_title=f"个人中心 · {_BRAND_TITLE}",
            body_md="查看当前账号角色、数据范围与已开通业务系统。",
            open_url=open_url,
            button_label="打开个人中心",
            template="blue",
            icon_image_key=icon_image_key,
        )

    # 6) 门店与用户分群核心子模块
    if norm_path == "/segments/entities" or norm_path.startswith("/segments/entities/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 门店名录（门店与用户分群）",
            card_title="门店名录 · 门店与用户分群",
            body_md="查看在网门店名录、区域分布与门店综合档案。",
            open_url=open_url,
            button_label="打开门店名录",
            template="purple",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/segments/cohorts" or norm_path.startswith("/segments/cohorts/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 用户分群（门店与用户分群）",
            card_title="用户分群 · 门店与用户分群",
            body_md="管理售后服务用户分群与门店分组标签。",
            open_url=open_url,
            button_label="打开用户分群",
            template="purple",
            icon_image_key=icon_image_key,
        )
    if norm_path == "/segments/mappings" or norm_path.startswith("/segments/mappings/"):
        return _make_preview_payload(
            inline_title=f"{_BRAND_TITLE} · 门店关联（门店与用户分群）",
            card_title="门店关联 · 门店与用户分群",
            body_md="维护标准门店名称与各渠道客户群归属关系。",
            open_url=open_url,
            button_label="打开门店关联",
            template="purple",
            icon_image_key=icon_image_key,
        )

    # 7) 其余 9 大子系统前缀通用识别
    for pfx, meta in _PREFIX_SYSTEM_META.items():
        if norm_path == pfx or norm_path.startswith(pfx + "/"):
            return _make_preview_payload(
                inline_title=f"{_BRAND_TITLE} · {meta['name']}",
                card_title=f"{meta['name']} · {_BRAND_TITLE}",
                body_md=f"**所属系统**：{meta['name']}\n{meta['desc']}",
                open_url=open_url,
                button_label=f"打开{meta['name']}",
                template=meta.get("template", "blue"),
                icon_image_key=icon_image_key,
            )

    # 8) 默认回退
    return _make_preview_payload(
        inline_title=_BRAND_TITLE,
        card_title=_BRAND_TITLE,
        body_md="点击下方按钮前往兰芯智能保客工作台。",
        open_url=open_url,
        button_label="立即打开",
        template="blue",
        icon_image_key=icon_image_key,
    )


# ------------------------------------------------------------------ 飞书机器人底部 3 栏自定义菜单
_DEFAULT_MCP_DOC_URL = "http://127.0.0.1:9014/docs"


def _mcp_doc_url() -> str:
    return (os.getenv("LANXIN_MCP_DOC_URL") or "").strip() or _DEFAULT_MCP_DOC_URL


BOT_MENU_SPEC: list[dict[str, Any]] = [
    {
        "key": "menu_home",
        "name": "工作台首页",
        "url": f"{DEFAULT_PUBLIC_BASE_URL}/",
        "sub_menus": [
            {"key": "home_portal", "name": "工作台首页", "url": f"{DEFAULT_PUBLIC_BASE_URL}/", "desc": "兰芯智能保客统一门户"},
            {"key": "home_announcements", "name": "公告中心", "url": f"{DEFAULT_PUBLIC_BASE_URL}/announcements", "desc": "查看最新运营公告与通知"},
            {"key": "home_access_requests", "name": "权限申请", "url": f"{DEFAULT_PUBLIC_BASE_URL}/access-requests", "desc": "申请开通业务系统只读访问权限"},
            {"key": "home_admin_accounts", "name": "权限与账号管理", "url": f"{DEFAULT_PUBLIC_BASE_URL}/admin/accounts", "desc": "管理员维护角色模板与账号权限"},
        ],
    },
    {
        "key": "menu_business",
        "name": "业务应用",
        "sub_menus": [
            {"key": "app_cleaner", "name": "企业微信管理", "url": f"{DEFAULT_PUBLIC_BASE_URL}/timeout/", "desc": "门店客户群超时回复核查与跟进"},
            {"key": "app_report", "name": "区域报表", "url": f"{DEFAULT_PUBLIC_BASE_URL}/report/", "desc": "全国与各区域售后指标总览与豁免审批"},
            {"key": "app_nss", "name": "NSS 问卷提醒", "url": f"{DEFAULT_PUBLIC_BASE_URL}/nss/", "desc": "交付 90 天售后问卷回访提醒"},
            {"key": "app_accident", "name": "事故车提醒", "url": f"{DEFAULT_PUBLIC_BASE_URL}/accident/", "desc": "事故维修超期跟进与飞书提醒"},
            {"key": "app_vip", "name": "VIP 保养提醒", "url": f"{DEFAULT_PUBLIC_BASE_URL}/vip/", "desc": "VIP 客户保养跟进与飞书提醒"},
        ],
    },
    {
        "key": "menu_platform",
        "name": "核心中台",
        "sub_menus": [
            {"key": "mid_dms", "name": "DMS 数据同步", "url": f"{DEFAULT_PUBLIC_BASE_URL}/dms/", "desc": "售后业务数据同步与区域日报推送"},
            {"key": "mid_contacts", "name": "兰芯联络人", "url": f"{DEFAULT_PUBLIC_BASE_URL}/contacts/", "desc": "特约店、服务督导与售后负责人通讯录"},
            {"key": "mid_segments", "name": "门店与用户分群", "url": f"{DEFAULT_PUBLIC_BASE_URL}/segments/entities", "desc": "在网门店名录、门店关联与用户分群"},
            {"key": "mid_lanclaw", "name": "LanClaw通知", "url": f"{DEFAULT_PUBLIC_BASE_URL}/lanclaw/", "desc": "全系统飞书消息与待办统一调度统计"},
            {"key": "mid_mcp", "name": "兰芯保客 MCP", "url": _mcp_doc_url(), "desc": "AI 智能体标准化接入指南（OAuth 2.0 个人同权鉴权）"},
        ],
    },
]

_MENU_COL_MAP: dict[str, dict[str, Any]] = {col["key"]: col for col in BOT_MENU_SPEC}
_MENU_ITEM_MAP: dict[str, dict[str, Any]] = {
    item["key"]: item
    for col in BOT_MENU_SPEC
    for item in (col.get("sub_menus") or [])
}


def _resolve_menu_url(item: dict[str, Any]) -> str:
    if item.get("key") == "mid_mcp":
        return _mcp_doc_url()
    return str(item.get("url") or "")


def build_bot_menu_card(event_key: str) -> dict[str, Any]:
    """根据机器人菜单 `event_key` 构建带 `multi_url` 按钮的导航卡片。"""
    key = str(event_key or "").strip()
    if key in _MENU_ITEM_MAP:
        item = _MENU_ITEM_MAP[key]
        return build_feishu_card(
            f"{_BRAND_TITLE} · {item['name']}",
            f"**{item['name']}**\n{item.get('desc') or '点击下方按钮直接进入系统。'}",
            template="blue",
            footer=_BRAND_TITLE,
            buttons=[
                {"label": f"打开{item['name']}", "url": _resolve_menu_url(item), "type": "primary"},
                {"label": "前往工作台首页", "url": f"{DEFAULT_PUBLIC_BASE_URL}/", "type": "default"},
            ],
        )
    if key in _MENU_COL_MAP:
        col = _MENU_COL_MAP[key]
        subs = col.get("sub_menus") or []
        btns = [
            {"label": it["name"], "url": _resolve_menu_url(it), "type": ("primary" if idx == 0 else "default")}
            for idx, it in enumerate(subs)
        ]
        lines = [f"- **{it['name']}**：{it['desc']}" for it in subs]
        return build_feishu_card(
            f"{_BRAND_TITLE} · {col['name']}",
            "\n".join(lines) or "点击下方按钮进入对应功能模块。",
            template="blue",
            footer=_BRAND_TITLE,
            buttons=btns,
        )
    # 未知 event_key 兜底：总入口快捷导航卡片
    return build_feishu_card(
        f"{_BRAND_TITLE} · 快捷导航",
        "点击下方按钮直达工作台首页或常用核心系统：",
        template="blue",
        footer=_BRAND_TITLE,
        buttons=[
            {"label": "工作台首页", "url": f"{DEFAULT_PUBLIC_BASE_URL}/", "type": "primary"},
            {"label": "区域报表", "url": f"{DEFAULT_PUBLIC_BASE_URL}/report/", "type": "default"},
            {"label": "兰芯联络人", "url": f"{DEFAULT_PUBLIC_BASE_URL}/contacts/", "type": "default"},
            {"label": "门店与用户分群", "url": f"{DEFAULT_PUBLIC_BASE_URL}/segments/entities", "type": "default"},
            {"label": "企业微信管理", "url": f"{DEFAULT_PUBLIC_BASE_URL}/timeout/", "type": "default"},
            {"label": "公告中心", "url": f"{DEFAULT_PUBLIC_BASE_URL}/announcements", "type": "default"},
        ],
    )


def handle_bot_menu_event(
    event_key: str,
    open_id: str,
    *,
    provider: FeishuProvider | None = None,
) -> dict[str, Any]:
    """处理飞书 `application.bot.menu_v6` 回调，立即给点击员工发送对应导航卡片。"""
    key = str(event_key or "").strip()
    oid = str(open_id or "").strip()
    card = build_bot_menu_card(key)
    if not oid:
        return {"ok": False, "event_key": key, "error": "missing_open_id", "card": card}
    prov = provider or FeishuProvider()
    if not prov.is_configured:
        logger.warning("handle_bot_menu_event skipped: provider not configured")
        return {"ok": False, "event_key": key, "error": "provider_not_configured", "card": card}
    try:
        res = prov.send_im_message(
            oid,
            receive_id_type="open_id",
            msg_type="interactive",
            content_obj=card,
        )
        return {
            "ok": True,
            "event_key": key,
            "open_id": oid,
            "message_id": str((res or {}).get("message_id") or ""),
            "card": card,
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("handle_bot_menu_event send failed: %s", exc)
        return {"ok": False, "event_key": key, "open_id": oid, "error": str(exc), "card": card}


# ------------------------------------------------------------------ HTTP 回调统一入口
def _get_header_ci(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
        low = name.lower()
        for k, v in headers.items():
            if str(k).lower() == low:
                return str(v or "").strip()
    return ""


def process_http_callback(
    raw_body: bytes | str,
    headers: Any = None,
    *,
    conn: sqlite3.Connection | None = None,
    provider: FeishuProvider | None = None,
    verification_token: str | None = None,
    encrypt_key: str | None = None,
    hub_db_path: str = "",
) -> tuple[int, dict[str, Any]]:
    """统一处理飞书 HTTP 事件与回调（`url_verification` / `url.preview.get` / `application.bot.menu_v6`）。"""
    eff_vtok = config.feishu_verification_token() if verification_token is None else str(verification_token).strip()
    eff_ekey = config.feishu_encrypt_key() if encrypt_key is None else str(encrypt_key).strip()

    body_bytes = raw_body if isinstance(raw_body, (bytes, bytearray)) else str(raw_body or "").encode("utf-8")
    try:
        outer = json.loads(body_bytes.decode("utf-8") or "{}")
    except ValueError:
        return 400, {"ok": False, "error": "invalid_json"}
    if not isinstance(outer, dict):
        return 400, {"ok": False, "error": "invalid_payload"}

    # 1) 验签与 AES-256-CBC 解密
    sig = _get_header_ci(headers, "X-Lark-Signature")
    ts = _get_header_ci(headers, "X-Lark-Request-Timestamp")
    nonce = _get_header_ci(headers, "X-Lark-Request-Nonce")

    if "encrypt" in outer:
        if not eff_ekey:
            return 403, {"ok": False, "error": "encrypt_key_not_configured"}
        if sig:
            if not verify_lark_signature(ts, nonce, eff_ekey, body_bytes, sig):
                return 403, {"ok": False, "error": "invalid_signature"}
        try:
            data = decrypt_event_payload(str(outer.get("encrypt") or ""), eff_ekey)
        except FeishuCallbackAuthError as exc:
            return 403, {"ok": False, "error": "decrypt_failed", "message": str(exc)}
    else:
        if eff_ekey:
            # 配置了 Encrypt Key 时拒绝未加密明文请求，防止绕过验签
            return 403, {"ok": False, "error": "encryption_required"}
        data = outer

    # 2) Verification Token 校验（如已配置）
    header_obj = data.get("header") if isinstance(data.get("header"), dict) else {}
    incoming_token = str(header_obj.get("token") or data.get("token") or "").strip()
    if eff_vtok:
        if not incoming_token or not hmac.compare_digest(incoming_token, eff_vtok):
            return 403, {"ok": False, "error": "invalid_verification_token"}
    elif not eff_ekey:
        logger.warning("Feishu callback processed without LANCLAW_FEISHU_ENCRYPT_KEY or VERIFICATION_TOKEN")

    # 3) URL Verification 握手
    if str(data.get("type") or "").strip() == "url_verification":
        return 200, {"challenge": str(data.get("challenge") or "")}

    # 4) 分发具体事件 / 回调
    event_type = str(header_obj.get("event_type") or data.get("type") or "").strip()
    event = data.get("event") if isinstance(data.get("event"), dict) else data

    if event_type == "url.preview.get":
        ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
        target_url = str(ctx.get("url") or event.get("url") or "").strip()
        icon_key = ""
        if provider is not None:
            try:
                icon_key = provider.ensure_brand_icon_key(conn)
            except Exception:  # noqa: BLE001
                icon_key = ""
        return 200, build_url_preview(target_url, hub_db_path=hub_db_path, icon_image_key=icon_key)

    if event_type == "application.bot.menu_v6":
        event_key = str(event.get("event_key") or "").strip()
        op = event.get("operator") if isinstance(event.get("operator"), dict) else {}
        op_id = op.get("operator_id") if isinstance(op.get("operator_id"), dict) else {}
        open_id = str(op_id.get("open_id") or event.get("open_id") or "").strip()
        res = handle_bot_menu_event(event_key, open_id, provider=provider)
        return 200, {"ok": True, "handled": True, "sent": bool(res.get("ok"))}

    return 200, {"ok": True, "ignored": event_type or "unknown"}
