"""兰芯联络人每日同步与督导提醒任务（CLI: `python -m lanxin_contacts.sync_job`）。

核心职责：
1. Step A — 每日同步飞书多维表格「开业门店清单 · 有售后视图」
   （默认 app_token=KRj0bzGA3aOkcgskRAbcSMX1nad, table_id=tbl_demo_stores_sync, view_id=vewW8YCXOD，
   可选联动同多维表格中的「督导表」tbl_demo_contacts_sync 补全标准售后大区与督导联系方式）：
   - 新增在视图中出现的新门店并解析 LanClaw `open_id`；
   - 更新在网门店的基础字段（店名、区域、经 `geo.normalize_pcd` 标准化的省市区），
     仅按源表/督导表补填缺失的督导或售后负责人，绝不清空人工维护的有效联系人；
   - 恢复重新出现在视图中的已退网门店；
   - 退网已不在视图中的在网门店（附安全阀：源视图返回少于 50 家时中止退网，防止接口异常误清库）；
   - 补全所有在网门店缺失的 LanClaw `open_id` 并原子导出 `store_directory.json`。
2. Step B — 每日全量巡检与 LanClaw 交互卡片提醒：
   - 巡检全部在网门店的基础信息（区域、标准省市区）、督导信息（姓名、11 位手机号、飞书 ID 解析状态）、
     售后业务负责人信息（是否配置、姓名、11 位手机号、飞书 ID 解析状态）；
   - 按督导分组，向每位存在缺失或飞书 ID「解析失败」的督导发送 LanClaw 交互卡片（含直达编辑链接）；
   - 只要任一门店仍有缺失或解析失败，每日重复提醒；全部补全且解析成功后自动停止提醒；
   - 督导本身缺失或飞书 ID 解析失败的门店归入管理员兜底告警队列（发送至配置的管理员接收人并写入审计日志）。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable

from . import config, db, export, feishu, ops

try:
    from . import geo as _geo
except Exception:  # noqa: BLE001
    _geo = None

try:
    from lanxin_auth import feishu_todo as _feishu_todo
except Exception:  # noqa: BLE001
    _feishu_todo = None


def _load_feishu_todo_module() -> Any:
    global _feishu_todo
    if _feishu_todo is not None:
        return _feishu_todo
    try:
        from lanxin_auth import feishu_todo as mod
        _feishu_todo = mod
        return mod
    except Exception:  # noqa: BLE001
        return None

DEFAULT_SOURCE_APP_TOKEN = "KRj0bzGA3aOkcgskRAbcSMX1nad"
DEFAULT_SOURCE_TABLE_ID = "tbl_demo_stores_sync"
DEFAULT_SOURCE_VIEW_ID = "vewW8YCXOD"
DEFAULT_SUPERVISOR_TABLE_ID = "tbl_demo_contacts_sync"
DEFAULT_PUBLIC_BASE_URL = "https://portal.example.invalid/contacts"
DEFAULT_MIN_RETIRE_STORES = 50

RETIRE_REASON = "每日同步：已不在售后清单视图中"
RESTORE_REASON = "每日同步：重新出现在售后清单视图中"
SYNC_ACTOR = "bitable-sync"
REMIND_ACTOR = "lanclaw-remind"

_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_MANAGER_NAME_RE = re.compile(r"^门店售后业务负责人([1-4])?$")
_MANAGER_PHONE_RE = re.compile(r"^售后业务负责人手机号([1-4])?$")

_CHANNEL_REGION_ALIASES = {
    "东区": "华东区",
    "中区": "华中区",
    "南区": "华南区",
    "北区": "华北区",
    "黑吉辽": "华北区",
    "东北": "华北区",
    "东北区": "华北区",
}

_STANDARD_REGIONS_SET = frozenset(config.STANDARD_REGIONS)

CardSender = Callable[[str, dict[str, Any]], dict[str, Any]]


def get_source_config(
    *,
    app_token: str | None = None,
    table_id: str | None = None,
    view_id: str | None = None,
    supervisor_table_id: str | None = None,
) -> dict[str, str]:
    tok = (app_token if app_token is not None else os.getenv("CONTACTS_SOURCE_APP_TOKEN", "")).strip()
    if not tok:
        tok = DEFAULT_SOURCE_APP_TOKEN
    tbl = (table_id if table_id is not None else os.getenv("CONTACTS_SOURCE_TABLE_ID", "")).strip()
    if not tbl:
        tbl = DEFAULT_SOURCE_TABLE_ID
    vw = (view_id if view_id is not None else os.getenv("CONTACTS_SOURCE_VIEW_ID", "")).strip()
    if not vw:
        vw = DEFAULT_SOURCE_VIEW_ID

    if supervisor_table_id is not None:
        sup_tbl = supervisor_table_id.strip()
    else:
        env_sup = os.getenv("CONTACTS_SOURCE_SUPERVISOR_TABLE_ID")
        if env_sup is not None:
            sup_tbl = env_sup.strip()
        elif tok == DEFAULT_SOURCE_APP_TOKEN and tbl == DEFAULT_SOURCE_TABLE_ID:
            sup_tbl = DEFAULT_SUPERVISOR_TABLE_ID
        else:
            sup_tbl = ""
    if sup_tbl.lower() in ("none", "off", "false", "0"):
        sup_tbl = ""

    return {
        "app_token": tok,
        "table_id": tbl,
        "view_id": vw,
        "supervisor_table_id": sup_tbl,
    }


def get_public_base_url(override: str | None = None) -> str:
    if override is not None:
        raw = override.strip()
        return (raw or DEFAULT_PUBLIC_BASE_URL).rstrip("/")
    raw = os.getenv("CONTACTS_PUBLIC_BASE_URL", "").strip()
    if raw:
        return raw.rstrip("/")
    lanxin_base = os.getenv("LANXIN_PUBLIC_BASE_URL", "").strip().rstrip("/")
    if lanxin_base:
        return f"{lanxin_base}/contacts"
    return DEFAULT_PUBLIC_BASE_URL.rstrip("/")


def get_min_retire_stores(override: int | None = None) -> int:
    if override is not None:
        return max(0, int(override))
    raw = os.getenv("CONTACTS_SYNC_MIN_STORES", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_MIN_RETIRE_STORES


def _split_csv_env(raw: str) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[\s,;，；]+", raw.strip()):
        val = part.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def extract_bitable_text(value: Any) -> str:
    """兼容提取飞书 Bitable GET 标量字符串、records/search 富文本数组与人员字段文本。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return ops.clean_text(value)
    if isinstance(value, str):
        return ops.clean_text(value)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                piece = item.get("text")
                if piece is None:
                    piece = item.get("name") or item.get("en_name") or item.get("value")
                if piece is not None:
                    parts.append(str(piece))
            elif item is not None:
                parts.append(str(item))
        return ops.clean_text("".join(parts))
    if isinstance(value, dict):
        if "value" in value:
            return extract_bitable_text(value["value"])
        piece = value.get("text") or value.get("name") or value.get("en_name") or ""
        return ops.clean_text(piece)
    return ops.clean_text(value)


def extract_bitable_people_or_text(value: Any) -> str:
    """兼容提取飞书 Bitable 人员列表（多人以顿号连接）或富文本/标量字符串。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, list):
        if value and any(isinstance(x, dict) and ("name" in x or "en_name" in x) for x in value):
            names: list[str] = []
            for item in value:
                if isinstance(item, dict):
                    nm = ops.clean_text(item.get("name") or item.get("en_name") or item.get("text"))
                    if nm and nm not in names:
                        names.append(nm)
                elif isinstance(item, str) and item.strip():
                    nm = ops.clean_text(item)
                    if nm and nm not in names:
                        names.append(nm)
            return "、".join(names)
    return extract_bitable_text(value)


_BEIJING_TZ = timezone(timedelta(hours=8))
_DATE_YMD_RE = re.compile(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?:\s+.*)?$")


def extract_bitable_date(value: Any) -> str:
    """兼容提取飞书 Bitable 日期字段（type=5 毫秒时间戳 / 秒时间戳 / YYYY-MM-DD 等字符串）为北京时间 `YYYY-MM-DD`。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, dict) and "value" in value:
        return extract_bitable_date(value["value"])
    if isinstance(value, list):
        if not value:
            return ""
        if len(value) == 1:
            return extract_bitable_date(value[0])
        return extract_bitable_date(extract_bitable_text(value))
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return ""
        ts_sec = num / 1000.0 if abs(num) >= 1e11 else num
        try:
            return datetime.fromtimestamp(ts_sec, tz=_BEIJING_TZ).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    text = extract_bitable_text(value)
    if not text:
        return ""
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        try:
            num = float(text)
            if num >= 1e8:
                ts_sec = num / 1000.0 if abs(num) >= 1e11 else num
                return datetime.fromtimestamp(ts_sec, tz=_BEIJING_TZ).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            pass
    m = _DATE_YMD_RE.match(text)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return text


def extract_bitable_user(value: Any, *, keep_open_id: bool = False) -> tuple[str, str]:
    """提取飞书 Bitable 人员字段或文本姓名，返回 `(name, open_id)`。"""
    if value is None:
        return "", ""
    if isinstance(value, str):
        return ops.clean_text(value), ""
    if isinstance(value, dict):
        if "value" in value and isinstance(value["value"], (list, dict, str)):
            return extract_bitable_user(value["value"], keep_open_id=keep_open_id)
        name = ops.clean_text(value.get("name") or value.get("en_name") or value.get("text"))
        oid = ops.clean_text(value.get("id") or value.get("open_id")) if keep_open_id else ""
        return name, oid
    if isinstance(value, list):
        # 优先按人员对象解析；若为 search API 富文本数组 [{"type": "text", "text": "张三"}]，则拼成纯文本姓名
        if value and all(isinstance(x, dict) and "text" in x and "name" not in x and "id" not in x for x in value):
            return extract_bitable_text(value), ""
        for item in value:
            if isinstance(item, dict):
                name = ops.clean_text(item.get("name") or item.get("en_name") or item.get("text"))
                oid = ops.clean_text(item.get("id") or item.get("open_id")) if keep_open_id else ""
                if name or oid:
                    return name, oid
            elif isinstance(item, str) and item.strip():
                return ops.clean_text(item), ""
    return "", ""


def normalize_source_region(value: Any) -> str:
    """规范化区域名称：支持华中1区/华中2区→华中区，以及源表渠道简写（东区/中区/南区/北区/黑吉辽）。"""
    raw = extract_bitable_text(value)
    if not raw:
        return ""
    norm = ops.normalize_region(raw)
    return _CHANNEL_REGION_ALIASES.get(norm, norm)


def normalize_pcd_safe(
    province: Any,
    city: Any,
    district: Any,
    *,
    allow_partial: bool = False,
) -> tuple[str, str, str, bool, list[str]]:
    """安全调用 `geo.normalize_pcd`，返回 `(province, city, district, matched, warnings)`。"""
    p = extract_bitable_text(province)
    c = extract_bitable_text(city)
    d = extract_bitable_text(district)
    if _geo is not None and hasattr(_geo, "normalize_pcd"):
        res = _geo.normalize_pcd(p, c, d, allow_partial=allow_partial)
        return (
            ops.clean_text(res.province),
            ops.clean_text(res.city),
            ops.clean_text(res.district),
            bool(res.matched),
            list(getattr(res, "warnings", None) or []),
        )
    if allow_partial:
        return p, c, d, bool(p and c), []
    return p, c, d, bool(p and c and d), []


def is_valid_pcd_safe(province: Any, city: Any, district: Any) -> bool:
    p = ops.clean_text(province)
    c = ops.clean_text(city)
    d = ops.clean_text(district)
    if not (p and c and d):
        return False
    if _geo is not None and hasattr(_geo, "is_valid_pcd"):
        return bool(_geo.is_valid_pcd(p, c, d))
    return True


def _is_valid_phone(phone: str) -> bool:
    return bool(_PHONE_RE.match(phone or ""))


def build_supervisor_lookup(
    rows: list[dict[str, Any]],
    *,
    keep_open_ids: bool = False,
) -> dict[tuple[str, str], dict[str, Any]]:
    """解析源多维表格中的「督导表」，构建 `(省, 市) -> {region, supervisor}` 查表字典。"""
    lookup: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else raw
        raw_p = extract_bitable_text(fields.get("省") or fields.get("省份"))
        raw_c = extract_bitable_text(fields.get("市") or fields.get("城市"))
        if not raw_p or not raw_c:
            continue
        reg = normalize_source_region(fields.get("售后大区") or fields.get("区域"))
        sup_name, sup_oid = extract_bitable_user(fields.get("督导"), keep_open_id=keep_open_ids)
        sup_phone = ops.normalize_phone(extract_bitable_text(fields.get("督导手机号")), strict=False)
        entry = {
            "region": reg,
            "supervisor": {
                "name": sup_name,
                "phone": sup_phone,
                "open_id": sup_oid if _is_valid_phone(sup_phone) or sup_oid else "",
            },
        }
        lookup[(raw_p, raw_c)] = entry
        np, nc, _, matched, _ = normalize_pcd_safe(raw_p, raw_c, "", allow_partial=True)
        if matched and np and nc:
            lookup[(np, nc)] = entry
    return lookup


def parse_source_record(
    raw_item: dict[str, Any],
    *,
    supervisor_lookup: dict[tuple[str, str], dict[str, Any]] | None = None,
    keep_open_ids: bool = False,
) -> dict[str, Any] | None:
    """解析单条源多维表格记录，同时兼容「开业门店清单」和「参与考核特约店清单」两种字段结构。"""
    if not isinstance(raw_item, dict):
        return None
    fields = raw_item.get("fields") if isinstance(raw_item.get("fields"), dict) else raw_item
    code = ops.normalize_code(extract_bitable_text(fields.get("门店编码") or fields.get("店代码")))
    if not code:
        return None

    name = extract_bitable_text(fields.get("门店名称") or fields.get("店名称")) or code
    raw_p = extract_bitable_text(fields.get("省份") or fields.get("门店省"))
    raw_c = extract_bitable_text(fields.get("城市") or fields.get("门店市"))
    raw_d = extract_bitable_text(fields.get("区") or fields.get("门店区"))

    has_raw_pcd = bool(raw_p or raw_c or raw_d)
    if has_raw_pcd:
        norm_p, norm_c, norm_d, pcd_matched, pcd_warnings = normalize_pcd_safe(raw_p, raw_c, raw_d)
    else:
        norm_p, norm_c, norm_d, pcd_matched, pcd_warnings = "", "", "", False, []

    # 查找「督导表」中对应 (省, 市) 的标准售后大区与督导联系方式
    lookup_entry: dict[str, Any] | None = None
    if supervisor_lookup:
        if norm_p and norm_c:
            lookup_entry = supervisor_lookup.get((norm_p, norm_c))
        if lookup_entry is None and raw_p and raw_c:
            lookup_entry = supervisor_lookup.get((raw_p, raw_c))
        if lookup_entry is None and (raw_p or norm_p) and (raw_c or norm_c):
            lp, lc, _, lm, _ = normalize_pcd_safe(norm_p or raw_p, norm_c or raw_c, "", allow_partial=True)
            if lm and lp and lc:
                lookup_entry = supervisor_lookup.get((lp, lc))

    # 区域优先级：显式标准字段「区域/售后大区」 > 督导表「售后大区」 > 「售后区域」标准化回退
    explicit_region_raw = fields.get("区域") if "区域" in fields else fields.get("售后大区")
    explicit_region = normalize_source_region(explicit_region_raw)
    lookup_region = str((lookup_entry or {}).get("region") or "")
    channel_region = normalize_source_region(fields.get("售后区域"))

    if explicit_region:
        region = explicit_region
        region_authoritative = True
    elif lookup_region:
        region = lookup_region
        region_authoritative = True
    else:
        region = channel_region
        region_authoritative = region in _STANDARD_REGIONS_SET

    # 督导优先级：源记录自带完整「督导+督导手机号」 > 督导表(含姓名/手机/LanClaw ID) > 源记录「督导/服务督导」姓名
    rec_sup_field = fields.get("督导") if "督导" in fields else fields.get("服务督导")
    rec_sup_name, rec_sup_oid = extract_bitable_user(rec_sup_field, keep_open_id=keep_open_ids)
    rec_sup_phone = ops.normalize_phone(
        extract_bitable_text(fields.get("督导手机号") or fields.get("服务督导手机号")),
        strict=False,
    )

    lookup_sup = dict((lookup_entry or {}).get("supervisor") or {})
    if rec_sup_name and _is_valid_phone(rec_sup_phone):
        sup = {"name": rec_sup_name, "phone": rec_sup_phone, "open_id": rec_sup_oid}
    elif lookup_sup.get("name") or lookup_sup.get("phone"):
        sup = {
            "name": str(lookup_sup.get("name") or rec_sup_name),
            "phone": str(lookup_sup.get("phone") or rec_sup_phone),
            "open_id": str(lookup_sup.get("open_id") or ""),
        }
    else:
        sup = {"name": rec_sup_name, "phone": rec_sup_phone, "open_id": rec_sup_oid}

    # 售后业务负责人 1..4（仅在源表包含对应列时提取；「开业门店清单」默认无此列）
    users: dict[tuple[int, bool], tuple[str, str]] = {}
    phones: dict[tuple[int, bool], str] = {}
    for raw_k, val in fields.items():
        k = re.sub(r"\s+", "", str(raw_k or ""))
        m = _MANAGER_NAME_RE.match(k)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            u_name, u_oid = extract_bitable_user(val, keep_open_id=keep_open_ids)
            if (u_name or u_oid) and slot_key not in users:
                users[slot_key] = (u_name, u_oid)
            continue
        m = _MANAGER_PHONE_RE.match(k)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            p = ops.normalize_phone(extract_bitable_text(val), strict=False)
            if p and slot_key not in phones:
                phones[slot_key] = p

    managers: list[dict[str, str]] = []
    for slot in range(1, 5):
        numbered = (slot, True)
        use = numbered if (slot != 1 or numbered in users or numbered in phones) else (1, False)
        u_name, u_oid = users.get(use, ("", ""))
        phone = phones.get(use, "")
        if u_name or u_oid or phone:
            managers.append({"name": u_name, "phone": phone, "open_id": u_oid})

    # 提取多维表格 11 项门店扩展档案字段
    full_name = extract_bitable_text(fields.get("门店全称"))
    raw_legacy_code = extract_bitable_text(fields.get("原代码"))
    legacy_code = ops.normalize_code(raw_legacy_code) if raw_legacy_code else ""
    legacy_name = extract_bitable_text(fields.get("原门店名称"))
    store_type = extract_bitable_text(fields.get("门店类型"))
    store_func = extract_bitable_text(fields.get("门店功能"))
    address = extract_bitable_text(fields.get("门店地址"))
    email = extract_bitable_text(fields.get("门店邮箱"))
    joined_at = extract_bitable_date(fields.get("入网时间"))
    tech_support = extract_bitable_people_or_text(fields.get("技术支援"))
    tech_director = extract_bitable_people_or_text(fields.get("技术大区"))
    tech_region = extract_bitable_text(fields.get("技术援助区域"))

    return {
        "code": code,
        "name": name,
        "full_name": full_name,
        "legacy_code": legacy_code,
        "legacy_name": legacy_name,
        "store_type": store_type,
        "store_func": store_func,
        "region": region,
        "region_authoritative": region_authoritative,
        "province": norm_p,
        "city": norm_c,
        "district": norm_d,
        "address": address,
        "email": email,
        "joined_at": joined_at,
        "tech_support": tech_support,
        "tech_director": tech_director,
        "tech_region": tech_region,
        "raw_province": raw_p,
        "raw_city": raw_c,
        "raw_district": raw_d,
        "has_raw_pcd": has_raw_pcd,
        "pcd_matched": pcd_matched,
        "pcd_warnings": pcd_warnings,
        "supervisor": sup,
        "service_managers": managers,
    }


def _merge_supervisor(
    current: dict[str, Any],
    incoming: dict[str, Any],
) -> dict[str, str]:
    """智能合并督导信息：保留库中已完整维护的督导，仅补填缺失项，绝不清空有效联系人。"""
    cur_name = ops.clean_text(current.get("name"))
    cur_phone = ops.normalize_phone(current.get("phone"), strict=False)
    cur_oid = ops.clean_text(current.get("open_id"))

    src_name = ops.clean_text(incoming.get("name"))
    src_phone = ops.normalize_phone(incoming.get("phone"), strict=False)
    src_oid = ops.clean_text(incoming.get("open_id"))

    cur_has_valid_phone = _is_valid_phone(cur_phone)
    src_has_valid_phone = _is_valid_phone(src_phone)

    if cur_name and cur_has_valid_phone:
        oid = cur_oid
        if not oid and src_oid and src_phone == cur_phone:
            oid = src_oid
        return {"name": cur_name, "phone": cur_phone, "open_id": oid}

    if not cur_name and not cur_has_valid_phone:
        if src_name or src_phone or src_oid:
            return {"name": src_name, "phone": src_phone or cur_phone, "open_id": src_oid}
        return {"name": cur_name, "phone": cur_phone, "open_id": cur_oid}

    # 仅缺姓名或仅缺合法手机号时，尽量由源表补全
    if cur_has_valid_phone and not cur_name:
        if src_name and (not src_phone or src_phone == cur_phone):
            oid = cur_oid or (src_oid if src_phone == cur_phone else "")
            return {"name": src_name, "phone": cur_phone, "open_id": oid}
        return {"name": cur_name, "phone": cur_phone, "open_id": cur_oid}

    # cur_name 存在但缺少合法手机号
    if cur_name and not cur_has_valid_phone:
        if src_has_valid_phone and (not src_name or src_name == cur_name):
            return {"name": cur_name, "phone": src_phone, "open_id": cur_oid or src_oid}
        if src_name and src_has_valid_phone:
            return {"name": src_name, "phone": src_phone, "open_id": src_oid}
        return {"name": cur_name, "phone": cur_phone, "open_id": cur_oid}

    return {"name": cur_name, "phone": cur_phone, "open_id": cur_oid}


def _merge_service_managers(
    current: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """智能合并售后业务负责人：绝不清空或覆盖已有人工维护记录，仅在空缺或单人缺项时补填。"""
    cur_list = [
        {
            "name": ops.clean_text(m.get("name")),
            "phone": ops.normalize_phone(m.get("phone"), strict=False),
            "open_id": ops.clean_text(m.get("open_id")),
        }
        for m in (current or [])
        if isinstance(m, dict) and (m.get("name") or m.get("phone") or m.get("open_id"))
    ]
    src_list = [
        {
            "name": ops.clean_text(m.get("name")),
            "phone": ops.normalize_phone(m.get("phone"), strict=False),
            "open_id": ops.clean_text(m.get("open_id")),
        }
        for m in (incoming or [])
        if isinstance(m, dict) and (m.get("name") or m.get("phone") or m.get("open_id"))
    ]

    if not cur_list:
        return src_list[:4]
    if not src_list:
        return cur_list[:4]

    # 已有负责人：逐项检查是否有缺姓名/缺手机/缺 open_id 可从源表按姓名或手机号补齐
    src_by_phone = {m["phone"]: m for m in src_list if _is_valid_phone(m["phone"])}
    src_by_name = {m["name"]: m for m in src_list if m["name"]}
    merged: list[dict[str, str]] = []
    for item in cur_list[:4]:
        out = dict(item)
        match = None
        if _is_valid_phone(out["phone"]) and out["phone"] in src_by_phone:
            match = src_by_phone[out["phone"]]
        elif out["name"] and out["name"] in src_by_name:
            match = src_by_name[out["name"]]
        if match:
            if not out["name"] and match["name"]:
                out["name"] = match["name"]
            if not _is_valid_phone(out["phone"]) and _is_valid_phone(match["phone"]):
                out["phone"] = match["phone"]
            if not out["open_id"] and match["open_id"] and out["phone"] == match["phone"]:
                out["open_id"] = match["open_id"]
        merged.append(out)
    return merged


def _insert_store_sync_raw(
    conn: sqlite3.Connection,
    rec: dict[str, Any],
    *,
    actor: str,
    resolve_feishu: bool,
    resolver: feishu.PhoneResolver | None,
) -> tuple[dict[str, Any], list[str]]:
    """当源表门店缺少区域或省市区未通过地理校验时直接落库，供后续 Step B 触发督导补全提醒。"""
    sup, mgrs, warnings = ops._prepare_contacts(
        conn,
        rec["supervisor"],
        rec["service_managers"],
        strict_phone=False,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
    )
    now = config.now_beijing()
    code = rec["code"]
    with conn:
        max_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM stores").fetchone()[0]
        conn.execute(
            "INSERT INTO stores("
            "  code, name, region, province, city, district, status, "
            "  retired_at, retired_reason, retired_by, note, seq, "
            "  created_at, updated_at, created_by, updated_by, "
            "  full_name, legacy_code, legacy_name, store_type, store_func, "
            "  address, email, joined_at, tech_support, tech_director, tech_region"
            ") VALUES (?, ?, ?, ?, ?, ?, 'active', '', '', '', '', ?, ?, ?, ?, ?, "
            "  ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                code,
                rec["name"],
                rec["region"],
                rec["province"],
                rec["city"],
                rec["district"],
                int(max_seq) + 1,
                now,
                now,
                actor,
                actor,
                rec.get("full_name", ""),
                rec.get("legacy_code", ""),
                rec.get("legacy_name", ""),
                rec.get("store_type", ""),
                rec.get("store_func", ""),
                rec.get("address", ""),
                rec.get("email", ""),
                rec.get("joined_at", ""),
                rec.get("tech_support", ""),
                rec.get("tech_director", ""),
                rec.get("tech_region", ""),
            ),
        )
        ops._write_contacts(conn, code, sup, mgrs, now)
        after = ops.get_store(conn, code)
        assert after is not None
        ops._record_audit(
            conn,
            actor=actor,
            actor_role="system",
            action="create_store",
            store_code=code,
            store_name=rec["name"],
            summary=(
                f"每日同步新增门店 {code} {rec['name']}"
                f"（{rec['region'] or '缺区域'}，督导：{sup['name'] or '未填'}，售后负责人：{len(mgrs)} 人）"
            ),
            diff={"after": ops._audit_snapshot(after), "pcd_warnings": rec.get("pcd_warnings") or []},
            ts=now,
        )
    return after, warnings


def _update_store_sync_raw(
    conn: sqlite3.Connection,
    before: dict[str, Any],
    *,
    name: str,
    region: str,
    province: str,
    city: str,
    district: str,
    ext_fields: dict[str, str] | None = None,
    supervisor: dict[str, str],
    service_managers: list[dict[str, str]],
    actor: str,
    resolve_feishu: bool,
    resolver: feishu.PhoneResolver | None,
) -> tuple[dict[str, Any], list[str]]:
    """当待更新门店仍存在缺区域或未匹配省市区时直接更新，避免阻断同步与提醒链路。"""
    code = before["code"]
    same_phone_oids: dict[str, str] = {}
    if before["supervisor"].get("phone") and before["supervisor"].get("open_id"):
        same_phone_oids[before["supervisor"]["phone"]] = before["supervisor"]["open_id"]
    for m in before["service_managers"]:
        if m.get("phone") and m.get("open_id"):
            same_phone_oids[m["phone"]] = m["open_id"]

    sup, mgrs, warnings = ops._prepare_contacts(
        conn,
        supervisor,
        service_managers,
        strict_phone=False,
        resolve_feishu=resolve_feishu,
        resolver=resolver,
        existing_store_contacts=same_phone_oids,
    )
    now = config.now_beijing()
    ext = {f: str((ext_fields or {}).get(f, before.get(f, "")) or "") for f in ops.STORE_EXT_FIELDS}
    with conn:
        conn.execute(
            "UPDATE stores SET name=?, region=?, province=?, city=?, district=?, "
            "full_name=?, legacy_code=?, legacy_name=?, store_type=?, store_func=?, "
            "address=?, email=?, joined_at=?, tech_support=?, tech_director=?, tech_region=?, "
            "updated_at=?, updated_by=? WHERE code=?",
            (
                name,
                region,
                province,
                city,
                district,
                ext["full_name"],
                ext["legacy_code"],
                ext["legacy_name"],
                ext["store_type"],
                ext["store_func"],
                ext["address"],
                ext["email"],
                ext["joined_at"],
                ext["tech_support"],
                ext["tech_director"],
                ext["tech_region"],
                now,
                actor,
                code,
            ),
        )
        ops._write_contacts(conn, code, sup, mgrs, now)
        after = ops.get_store(conn, code)
        assert after is not None
        diff = ops._diff_snapshots(ops._audit_snapshot(before), ops._audit_snapshot(after))
        changed = "、".join(diff.keys()) if diff else "联系人 open_id 刷新"
        ops._record_audit(
            conn,
            actor=actor,
            actor_role="system",
            action="update_store",
            store_code=code,
            store_name=name,
            summary=f"每日同步更新门店 {code} {name}：{changed}",
            diff=diff,
            ts=now,
        )
    return after, warnings


def _clone_db_in_memory(conn: sqlite3.Connection) -> sqlite3.Connection:
    """将源 SQLite 库完整备份到内存库，用于 --dry-run 零落盘仿真。"""
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    conn.backup(mem)
    mem.execute("PRAGMA foreign_keys = ON")
    return mem


def _contacts_changed(
    before_sup: dict[str, Any],
    after_sup: dict[str, str],
    before_mgrs: list[dict[str, Any]],
    after_mgrs: list[dict[str, str]],
) -> bool:
    if (
        ops.clean_text(before_sup.get("name")) != after_sup["name"]
        or ops.normalize_phone(before_sup.get("phone"), strict=False) != after_sup["phone"]
        or ops.clean_text(before_sup.get("open_id")) != after_sup["open_id"]
    ):
        return True
    b_norm = [
        (
            ops.clean_text(m.get("name")),
            ops.normalize_phone(m.get("phone"), strict=False),
            ops.clean_text(m.get("open_id")),
        )
        for m in before_mgrs
    ]
    a_norm = [(m["name"], m["phone"], m["open_id"]) for m in after_mgrs]
    return b_norm != a_norm


def _load_managed_region_supervisors(conn: sqlite3.Connection) -> dict[str, dict[str, str]]:
    """读取督导主表（supervisors + supervisor_regions）按区域索引的托管督导配置。"""
    try:
        rows = conn.execute(
            "SELECT sr.region, s.name, s.phone, s.open_id "
            "FROM supervisor_regions sr JOIN supervisors s ON s.id = sr.supervisor_id"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out: dict[str, dict[str, str]] = {}
    for r in rows:
        reg = ops.normalize_region(r["region"])
        if reg:
            out[reg] = {
                "name": ops.clean_text(r["name"]),
                "phone": ops.normalize_phone(r["phone"], strict=False),
                "open_id": ops.clean_text(r["open_id"]),
            }
    return out


def _pick_preferred_supervisor(
    managed_sup: dict[str, str] | None,
    bitable_sup: dict[str, Any],
) -> dict[str, str]:
    """优先使用托管督导主表的区域负责人，未配置时再回退到源多维表格/伴随督导表。"""
    if not managed_sup or not (managed_sup.get("name") or managed_sup.get("phone")):
        return {
            "name": ops.clean_text(bitable_sup.get("name")),
            "phone": ops.normalize_phone(bitable_sup.get("phone"), strict=False),
            "open_id": ops.clean_text(bitable_sup.get("open_id")),
        }
    out = {
        "name": ops.clean_text(managed_sup.get("name")),
        "phone": ops.normalize_phone(managed_sup.get("phone"), strict=False),
        "open_id": ops.clean_text(managed_sup.get("open_id")),
    }
    bt_name = ops.clean_text(bitable_sup.get("name"))
    bt_phone = ops.normalize_phone(bitable_sup.get("phone"), strict=False)
    bt_oid = ops.clean_text(bitable_sup.get("open_id"))
    if bt_name and out["name"] and bt_name.casefold() == out["name"].casefold():
        if not _is_valid_phone(out["phone"]) and _is_valid_phone(bt_phone):
            out["phone"] = bt_phone
        if not out["open_id"] and bt_oid and out["phone"] == bt_phone:
            out["open_id"] = bt_oid
    return out


def sync_from_bitable(
    conn: sqlite3.Connection,
    *,
    bitable_client: feishu.FeishuClient | None = None,
    source_records: list[dict[str, Any]] | None = None,
    supervisor_rows: list[dict[str, Any]] | None = None,
    app_token: str | None = None,
    table_id: str | None = None,
    view_id: str | None = None,
    supervisor_table_id: str | None = None,
    min_retire_stores: int | None = None,
    resolve_feishu: bool = True,
    resolver: feishu.PhoneResolver | None = None,
    export_out: str | Path | None = None,
    do_export: bool = True,
    dry_run: bool = False,
    keep_bitable_open_ids: bool | None = None,
    actor: str = SYNC_ACTOR,
    _work_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """执行 Step A：从权威飞书多维表格同步在网售后门店清单至 lanxin-contacts。"""
    src_cfg = get_source_config(
        app_token=app_token,
        table_id=table_id,
        view_id=view_id,
        supervisor_table_id=supervisor_table_id,
    )
    min_retire = get_min_retire_stores(min_retire_stores)
    warnings: list[str] = []

    if keep_bitable_open_ids is None:
        keep_bitable_open_ids = not feishu.using_separate_source_app()

    # 1. 拉取源多维表格记录与可选「督导表」
    if source_records is None:
        client = bitable_client or feishu.BitableClient()
        if not client.is_configured:
            raise RuntimeError("未配置飞书多维表格凭据（APP_ID/APP_SECRET 或 CONTACTS_SOURCE_FEISHU_APP_ID/SECRET）")
        raw_records = client.list_bitable_records(
            src_cfg["app_token"],
            src_cfg["table_id"],
            view_id=src_cfg["view_id"],
        )
        if supervisor_rows is None and src_cfg["supervisor_table_id"]:
            try:
                supervisor_rows = client.list_bitable_records(
                    src_cfg["app_token"],
                    src_cfg["supervisor_table_id"],
                )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"读取伴随督导表({src_cfg['supervisor_table_id']})失败，已降级仅使用主表字段：{exc}")
                supervisor_rows = []
    else:
        raw_records = list(source_records)

    sup_lookup = build_supervisor_lookup(supervisor_rows or [], keep_open_ids=keep_bitable_open_ids)

    parsed_map: dict[str, dict[str, Any]] = {}
    duplicate_codes: list[str] = []
    for raw in raw_records:
        rec = parse_source_record(
            raw,
            supervisor_lookup=sup_lookup,
            keep_open_ids=keep_bitable_open_ids,
        )
        if rec is None:
            continue
        code = rec["code"]
        if code in parsed_map:
            duplicate_codes.append(code)
            continue
        parsed_map[code] = rec

    if duplicate_codes:
        warnings.append(f"源表存在重复店代码（已保留首次出现）：{', '.join(sorted(set(duplicate_codes)))}")

    if not parsed_map:
        raise RuntimeError(
            f"同步中止：源多维表格({src_cfg['app_token']}/{src_cfg['table_id']}/{src_cfg['view_id']})返回 0 条有效门店记录"
        )

    # 2. 选择执行连接：dry_run 时在内存副本上执行完整逻辑，不触碰磁盘库与导出文件
    owns_work_conn = False
    if _work_conn is not None:
        target_conn = _work_conn
    elif dry_run:
        target_conn = _clone_db_in_memory(conn)
        owns_work_conn = True
    else:
        target_conn = conn

    added: list[str] = []
    updated: list[dict[str, Any]] = []
    restored: list[str] = []
    retired: list[str] = []
    unchanged: list[str] = []
    retire_guard_triggered = False
    retire_skipped_codes: list[str] = []

    try:
        all_existing = {s["code"]: s for s in ops.list_stores(target_conn, status="all")}
        managed_sup_by_region = _load_managed_region_supervisors(target_conn)

        for code, rec in parsed_map.items():
            existing = all_existing.get(code)
            if existing is None:
                # 新门店：优先按区域匹配托管督导，其次回退源多维表格/伴随督导表
                preferred_sup = _pick_preferred_supervisor(
                    managed_sup_by_region.get(rec["region"]),
                    rec["supervisor"],
                )
                rec_to_insert = {**rec, "supervisor": preferred_sup}
                can_use_ops = bool(rec["region"]) and (not rec["has_raw_pcd"] or rec["pcd_matched"])
                new_ext_kwargs = {f: str(rec.get(f, "") or "") for f in ops.STORE_EXT_FIELDS}
                if can_use_ops:
                    try:
                        _, w = ops.create_store(
                            target_conn,
                            code=code,
                            name=rec["name"],
                            region=rec["region"],
                            province=rec["province"],
                            city=rec["city"],
                            district=rec["district"],
                            supervisor=preferred_sup,
                            service_managers=rec["service_managers"],
                            actor=actor,
                            actor_role="system",
                            strict_phone=False,
                            resolve_feishu=resolve_feishu,
                            resolver=resolver,
                            **new_ext_kwargs,
                        )
                    except ops.ValidationError:
                        _, w = _insert_store_sync_raw(
                            target_conn,
                            rec_to_insert,
                            actor=actor,
                            resolve_feishu=resolve_feishu,
                            resolver=resolver,
                        )
                else:
                    _, w = _insert_store_sync_raw(
                        target_conn,
                        rec_to_insert,
                        actor=actor,
                        resolve_feishu=resolve_feishu,
                        resolver=resolver,
                    )
                warnings.extend(w)
                added.append(code)
                continue

            # 已存在门店：若原为已退网，先恢复在网
            if existing["status"] == "retired":
                existing = ops.restore_store(
                    target_conn,
                    code,
                    reason=RESTORE_REASON,
                    actor=actor,
                    actor_role="system",
                )
                restored.append(code)

            # 合并基础字段
            new_name = rec["name"] or existing["name"]
            if rec["region"] and (
                rec["region_authoritative"]
                or not existing["region"]
                or existing["region"] not in _STANDARD_REGIONS_SET
            ):
                new_region = rec["region"]
            else:
                new_region = existing["region"]

            cur_pcd_valid = is_valid_pcd_safe(existing["province"], existing["city"], existing["district"])
            if rec["has_raw_pcd"]:
                if rec["pcd_matched"]:
                    new_p, new_c, new_d = rec["province"], rec["city"], rec["district"]
                elif cur_pcd_valid:
                    # 源表地址异常但库中已有合法标准省市区：保留人工修正值，避免退化
                    new_p, new_c, new_d = existing["province"], existing["city"], existing["district"]
                    warnings.append(
                        f"门店 {code} 源表省市区未通过标准匹配（{rec['raw_province']}/{rec['raw_city']}/{rec['raw_district']}），已保留库中合法省市区"
                    )
                else:
                    new_p, new_c, new_d = rec["province"], rec["city"], rec["district"]
            else:
                new_p, new_c, new_d = existing["province"], existing["city"], existing["district"]

            incoming_sup = _pick_preferred_supervisor(
                managed_sup_by_region.get(new_region),
                rec["supervisor"],
            )
            merged_sup = _merge_supervisor(existing["supervisor"], incoming_sup)
            merged_mgrs = _merge_service_managers(existing["service_managers"], rec["service_managers"])

            # 扩展字段合并策略：源表非空以源表更新，源表为空保留本地人工已补填的非空值
            merged_ext: dict[str, str] = {}
            ext_changed_fields: list[str] = []
            for f in ops.STORE_EXT_FIELDS:
                src_val = str(rec.get(f, "") or "").strip()
                cur_val = str(existing.get(f, "") or "").strip()
                new_val = src_val if src_val else cur_val
                merged_ext[f] = new_val
                if new_val != cur_val:
                    ext_changed_fields.append(f)

            basic_changed = (
                new_name != existing["name"]
                or new_region != existing["region"]
                or new_p != existing["province"]
                or new_c != existing["city"]
                or new_d != existing["district"]
            )
            contacts_changed = _contacts_changed(
                existing["supervisor"],
                merged_sup,
                existing["service_managers"],
                merged_mgrs,
            )

            if basic_changed or ext_changed_fields or contacts_changed:
                changed_fields: list[str] = []
                if new_name != existing["name"]:
                    changed_fields.append("name")
                if new_region != existing["region"]:
                    changed_fields.append("region")
                if (new_p, new_c, new_d) != (existing["province"], existing["city"], existing["district"]):
                    changed_fields.append("pcd")
                changed_fields.extend(ext_changed_fields)
                if contacts_changed:
                    changed_fields.append("contacts")

                new_pcd_all_empty = not (new_p or new_c or new_d)
                can_use_ops = bool(new_region) and (new_pcd_all_empty or is_valid_pcd_safe(new_p, new_c, new_d))
                if can_use_ops:
                    try:
                        _, w = ops.update_store(
                            target_conn,
                            code,
                            name=new_name,
                            region=new_region,
                            province=new_p,
                            city=new_c,
                            district=new_d,
                            note=existing["note"],
                            supervisor=merged_sup,
                            service_managers=merged_mgrs,
                            actor=actor,
                            actor_role="system",
                            strict_phone=False,
                            resolve_feishu=resolve_feishu,
                            resolver=resolver,
                            **merged_ext,
                        )
                    except ops.ValidationError:
                        _, w = _update_store_sync_raw(
                            target_conn,
                            existing,
                            name=new_name,
                            region=new_region,
                            province=new_p,
                            city=new_c,
                            district=new_d,
                            ext_fields=merged_ext,
                            supervisor=merged_sup,
                            service_managers=merged_mgrs,
                            actor=actor,
                            resolve_feishu=resolve_feishu,
                            resolver=resolver,
                        )
                else:
                    _, w = _update_store_sync_raw(
                        target_conn,
                        existing,
                        name=new_name,
                        region=new_region,
                        province=new_p,
                        city=new_c,
                        district=new_d,
                        ext_fields=merged_ext,
                        supervisor=merged_sup,
                        service_managers=merged_mgrs,
                        actor=actor,
                        resolve_feishu=resolve_feishu,
                        resolver=resolver,
                    )
                warnings.extend(w)
                updated.append({"code": code, "fields": changed_fields})
            else:
                unchanged.append(code)

        # 3. 退网检测（带最小门店数安全阀）
        active_codes_after_merge = {
            s["code"] for s in ops.list_stores(target_conn, status="active")
        }
        missing_from_source = sorted(active_codes_after_merge - set(parsed_map.keys()))
        if missing_from_source:
            if len(parsed_map) < min_retire:
                retire_guard_triggered = True
                retire_skipped_codes = missing_from_source
                guard_msg = (
                    f"退网安全阀触发：源视图仅返回 {len(parsed_map)} 家门店（低于阈值 {min_retire}），"
                    f"已中止退网 {len(missing_from_source)} 家在网门店"
                )
                warnings.append(guard_msg)
                if not dry_run:
                    with target_conn:
                        ops._record_audit(
                            target_conn,
                            actor=actor,
                            actor_role="system",
                            action="sync_retire_guard",
                            store_code="",
                            store_name="",
                            summary=guard_msg,
                            diff={
                                "source_count": len(parsed_map),
                                "min_retire_stores": min_retire,
                                "skipped_codes": missing_from_source,
                            },
                        )
            else:
                for code in missing_from_source:
                    ops.retire_store(
                        target_conn,
                        code,
                        reason=RETIRE_REASON,
                        actor=actor,
                        actor_role="system",
                    )
                    retired.append(code)

        # 4. 为全部在网门店补全缺失的 LanClaw open_id
        open_id_resolve: dict[str, Any] = {"checked": 0, "resolved": 0, "remaining": 0, "skipped": False}
        if resolve_feishu and (resolver is not None or feishu.feishu_enabled()):
            try:
                open_id_resolve = ops.resolve_missing_open_ids(
                    target_conn,
                    actor=actor,
                    actor_role="system",
                    resolver=resolver,
                )
                open_id_resolve["skipped"] = False
                if int(open_id_resolve.get("remaining") or 0) > 0:
                    open_id_resolve["message"] = (
                        f"检查 {open_id_resolve['checked']} 条，成功补全 {open_id_resolve['resolved']} 条，"
                        f"解析失败 {open_id_resolve['remaining']} 条"
                    )
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"批量补全飞书 ID 异常：{exc}")
                open_id_resolve = {"checked": 0, "resolved": 0, "remaining": 0, "skipped": True, "error": str(exc)}
        else:
            open_id_resolve["skipped"] = True

        # 5. 原子导出 store_directory.json（dry_run 下不写盘）
        exported = False
        export_version = None
        if do_export and not dry_run:
            payload = export.export_directory(target_conn, export_out)
            exported = True
            export_version = payload.get("version")

        now = config.now_beijing()
        summary = {
            "dry_run": dry_run,
            "synced_at": now,
            "source": src_cfg,
            "source_count": len(parsed_map),
            "supervisor_lookup_entries": len(sup_lookup),
            "added_count": len(added),
            "added_codes": added,
            "updated_count": len(updated),
            "updated_stores": updated,
            "restored_count": len(restored),
            "restored_codes": restored,
            "retired_count": len(retired),
            "retired_codes": retired,
            "unchanged_count": len(unchanged),
            "retire_guard_triggered": retire_guard_triggered,
            "retire_skipped_codes": retire_skipped_codes,
            "min_retire_stores": min_retire,
            "open_id_resolve": open_id_resolve,
            "exported": exported,
            "export_version": export_version,
            "warnings": warnings,
        }

        if not dry_run:
            summary_text = (
                f"每日同步完成：源表 {len(parsed_map)} 家，"
                f"新增 {len(added)}、更新 {len(updated)}、恢复 {len(restored)}、退网 {len(retired)}"
            )
            if retire_guard_triggered:
                summary_text += f"（退网安全阀触发，跳过 {len(retire_skipped_codes)} 家）"
            if int(open_id_resolve.get("remaining") or 0) > 0:
                summary_text += f"，飞书 ID 解析失败 {open_id_resolve['remaining']} 条"
            with target_conn:
                db.set_meta(target_conn, "last_sync_at", now)
                db.set_meta(target_conn, "last_sync_summary_json", json.dumps(summary, ensure_ascii=False))
                ops._record_audit(
                    target_conn,
                    actor=actor,
                    actor_role="system",
                    action="daily_sync",
                    store_code="",
                    store_name="",
                    summary=summary_text,
                    diff={
                        "source_count": len(parsed_map),
                        "added": added,
                        "updated": [u["code"] for u in updated],
                        "restored": restored,
                        "retired": retired,
                        "retire_guard_triggered": retire_guard_triggered,
                        "open_id_resolve": open_id_resolve,
                    },
                    ts=now,
                )

        return summary
    finally:
        if owns_work_conn:
            target_conn.close()


def audit_store_completeness(store: dict[str, Any]) -> list[dict[str, str]]:
    """巡检单个在网门店的缺失项与飞书 ID 解析失败项。返回空列表表示信息完整且全部解析成功。"""
    issues: list[dict[str, str]] = []

    # 1. 基础信息：区域 & 省市区
    region = ops.clean_text(store.get("region"))
    if not region:
        issues.append({"code": "missing_region", "category": "basic", "label": "缺少区域"})

    province = ops.clean_text(store.get("province"))
    city = ops.clean_text(store.get("city"))
    district = ops.clean_text(store.get("district"))
    missing_pcd_parts = [
        label
        for label, val in (("省", province), ("市", city), ("区", district))
        if not val
    ]
    if missing_pcd_parts:
        if len(missing_pcd_parts) == 3:
            pcd_label = "缺少省市区"
        else:
            pcd_label = f"缺少门店{'/'.join(missing_pcd_parts)}"
        issues.append({"code": "missing_pcd", "category": "basic", "label": pcd_label})
    else:
        _, _, _, matched, pcd_warns = normalize_pcd_safe(province, city, district)
        if not matched:
            detail = f"：{pcd_warns[0]}" if pcd_warns else ""
            issues.append({
                "code": "unmatched_pcd",
                "category": "basic",
                "label": f"省市区无法匹配标准行政区划（{province}/{city}/{district}{detail}）",
            })

    # 2. 督导信息
    sup = store.get("supervisor") or {}
    sup_name = ops.clean_text(sup.get("name"))
    sup_raw_phone = ops.clean_text(sup.get("phone"))
    sup_phone = ops.normalize_phone(sup_raw_phone, strict=False)
    sup_oid = ops.clean_text(sup.get("open_id"))

    if not sup_name:
        issues.append({"code": "missing_supervisor_name", "category": "supervisor", "label": "缺少督导姓名"})
    if not sup_raw_phone:
        issues.append({"code": "missing_supervisor_phone", "category": "supervisor", "label": "缺少督导手机号"})
    elif not _is_valid_phone(sup_phone):
        issues.append({
            "code": "invalid_supervisor_phone",
            "category": "supervisor",
            "label": f"督导手机号格式有误（{sup_raw_phone}）",
        })
    elif not sup_oid:
        who = f"{sup_name} {sup_phone}".strip() if sup_name else sup_phone
        issues.append({
            "code": "unresolved_supervisor_open_id",
            "category": "supervisor",
            "label": f"督导飞书 ID 解析失败（{who}）",
        })

    # 3. 门店售后业务负责人信息
    managers = store.get("service_managers") or []
    if not managers:
        issues.append({
            "code": "missing_service_manager",
            "category": "service_manager",
            "label": "缺少门店售后业务负责人",
        })
    else:
        multi = len(managers) > 1
        for idx, mgr in enumerate(managers, start=1):
            slot = int(mgr.get("slot") or idx)
            m_name = ops.clean_text(mgr.get("name"))
            m_raw_phone = ops.clean_text(mgr.get("phone"))
            m_phone = ops.normalize_phone(m_raw_phone, strict=False)
            m_oid = ops.clean_text(mgr.get("open_id"))
            prefix = f"售后负责人{slot}" if multi else "售后负责人"

            if not m_name:
                issues.append({
                    "code": "missing_manager_name",
                    "category": "service_manager",
                    "label": f"缺少{prefix}姓名",
                })
            if not m_raw_phone:
                issues.append({
                    "code": "missing_manager_phone",
                    "category": "service_manager",
                    "label": f"缺少{prefix}手机号",
                })
            elif not _is_valid_phone(m_phone):
                issues.append({
                    "code": "invalid_manager_phone",
                    "category": "service_manager",
                    "label": f"{prefix}手机号格式有误（{m_raw_phone}）",
                })
            elif not m_oid:
                who = f"{m_name} {m_phone}".strip() if m_name else m_phone
                issues.append({
                    "code": "unresolved_manager_open_id",
                    "category": "service_manager",
                    "label": f"{prefix}飞书 ID 解析失败（{who}）",
                })

    return issues


def build_completeness_report(
    conn: sqlite3.Connection,
    *,
    public_base_url: str | None = None,
) -> dict[str, Any]:
    """扫描全部在网门店，按负责督导（已解析 open_id）与管理员兜底列表分组汇总。"""
    base_url = get_public_base_url(public_base_url)
    active_stores = ops.list_stores(conn, status="active")

    by_supervisor: dict[str, dict[str, Any]] = {}
    admin_fallback: list[dict[str, Any]] = []
    incomplete_count = 0

    for store in active_stores:
        issues = audit_store_completeness(store)
        if not issues:
            continue
        incomplete_count += 1
        code = store["code"]
        edit_url = f"{base_url}/stores/{code}/edit"
        sup = store.get("supervisor") or {}
        sup_oid = ops.clean_text(sup.get("open_id"))
        sup_phone = ops.normalize_phone(sup.get("phone"), strict=False)
        sup_name = ops.clean_text(sup.get("name"))

        resolved_managers: list[dict[str, str]] = []
        seen_mgr_oids: set[str] = set()
        for mgr in store.get("service_managers") or []:
            m_oid = ops.clean_text(mgr.get("open_id"))
            if m_oid and m_oid not in seen_mgr_oids:
                seen_mgr_oids.add(m_oid)
                resolved_managers.append({
                    "name": ops.clean_text(mgr.get("name")),
                    "phone": ops.normalize_phone(mgr.get("phone"), strict=False),
                    "open_id": m_oid,
                })

        item = {
            "code": code,
            "name": store["name"],
            "region": store["region"],
            "province": store["province"],
            "city": store["city"],
            "district": store["district"],
            "edit_url": edit_url,
            "issues": issues,
            "issue_labels": [i["label"] for i in issues],
            "resolved_managers": resolved_managers,
        }

        if sup_oid:
            grp = by_supervisor.get(sup_oid)
            if grp is None:
                grp = {
                    "open_id": sup_oid,
                    "name": sup_name,
                    "phone": sup_phone,
                    "stores": [],
                }
                by_supervisor[sup_oid] = grp
            if not grp["name"] and sup_name:
                grp["name"] = sup_name
            if not grp["phone"] and sup_phone:
                grp["phone"] = sup_phone
            grp["stores"].append(item)
        else:
            admin_fallback.append({
                **item,
                "supervisor_name": sup_name,
                "supervisor_phone": sup_phone,
                "supervisor_group_key": sup_phone or sup_name or "未分配督导",
            })

    supervisor_groups = sorted(
        by_supervisor.values(),
        key=lambda g: (-len(g["stores"]), g["name"], g["open_id"]),
    )
    for grp in supervisor_groups:
        grp["stores"].sort(key=lambda s: s["code"])
    admin_fallback.sort(key=lambda s: s["code"])

    return {
        "checked_at": config.now_beijing(),
        "public_base_url": base_url,
        "active_store_count": len(active_stores),
        "complete_store_count": len(active_stores) - incomplete_count,
        "incomplete_store_count": incomplete_count,
        "supervisor_group_count": len(supervisor_groups),
        "supervisor_groups": supervisor_groups,
        "admin_fallback_count": len(admin_fallback),
        "admin_fallback_stores": admin_fallback,
    }


def _card_button(label: str, url: str, *, btn_type: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": btn_type,
        "url": url,
        "multi_url": {
            "url": url,
            "pc_url": url,
            "android_url": url,
            "ios_url": url,
        },
    }


def _supervisor_card_buttons(
    stores: list[dict[str, Any]],
    *,
    base_url: str,
) -> list[dict[str, str]]:
    if len(stores) == 1:
        st = stores[0]
        code = str(st.get("code") or "").strip()
        edit_url = str(st.get("edit_url") or f"{base_url}/")
        btns = [
            {"label": f"立即补全 {code}" if code else "前往补全门店信息", "url": edit_url, "type": "primary"},
        ]
        if code:
            btns.append({"label": "查看门店联络人", "url": f"{base_url}/stores/{code}", "type": "default"})
        btns.append({"label": "打开兰芯联络人", "url": f"{base_url}/", "type": "default"})
        return btns
    return [
        {"label": "查看门店联络人", "url": f"{base_url}/", "type": "primary"},
    ]


def _admin_fallback_buttons(
    stores: list[dict[str, Any]],
    *,
    base_url: str,
) -> list[dict[str, str]]:
    if len(stores) == 1:
        st = stores[0]
        code = str(st.get("code") or "").strip()
        edit_url = str(st.get("edit_url") or f"{base_url}/")
        btns = [
            {"label": f"立即补全 {code}" if code else "前往补全门店信息", "url": edit_url, "type": "primary"},
        ]
        if code:
            btns.append({"label": "查看门店联络人", "url": f"{base_url}/stores/{code}", "type": "default"})
        btns.append({"label": "打开兰芯联络人", "url": f"{base_url}/", "type": "default"})
        return btns
    return [
        {"label": "查看门店联络人", "url": f"{base_url}/", "type": "primary"},
    ]


def build_supervisor_reminder_card(
    group: dict[str, Any],
    *,
    public_base_url: str | None = None,
    checked_at: str | None = None,
    max_inline_stores: int = 25,
) -> dict[str, Any]:
    """构建发给服务督导的 LanClaw 飞书交互卡片。"""
    base_url = get_public_base_url(public_base_url)
    ts = checked_at or config.now_beijing()
    day = ts[:10]
    sup_name = group.get("name") or "督导"
    stores = group.get("stores") or []
    total = len(stores)

    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"**{sup_name}**，你好！\n"
                f"截至 **{day}**，你负责的区域共有 **{total} 家**在网门店存在信息缺失或飞书 ID 解析失败。"
                "请点击下方链接及时补全，全部补全并解析成功后将自动停止每日提醒。"
            ),
        },
        {"tag": "hr"},
    ]

    shown = stores[:max_inline_stores]
    lines: list[str] = []
    for idx, st in enumerate(shown, start=1):
        reg_tag = st.get("region") or "缺区域"
        issues_str = "；".join(st.get("issue_labels") or [])
        lines.append(
            f"**{idx}. {st['name']}**（`{st['code']}` · {reg_tag}）\n"
            f"- 需处理：{issues_str}\n"
            f"- 快捷入口：[点击补全该门店信息 →]({st['edit_url']})"
        )
    if total > max_inline_stores:
        lines.append(f"\n*其余 {total - max_inline_stores} 家门店请打开兰芯联络人系统查看处理。*")

    elements.append({"tag": "markdown", "content": "\n\n".join(lines)})
    elements.append({"tag": "hr"})

    card_buttons = _supervisor_card_buttons(stores, base_url=base_url)
    actions = [_card_button(b["label"], b["url"], btn_type=b["type"]) for b in card_buttons]

    elements.append({"tag": "action", "actions": actions})
    elements.append({
        "tag": "note",
        "elements": [
            {
                "tag": "plain_text",
                "content": f"巡检时间：{ts} · 每日自动提醒直至补全 · LanClaw",
            }
        ],
    })

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"【兰芯联络人】门店信息待补全提醒（{total}家）",
            },
            "template": "orange",
        },
        "elements": elements,
    }


def build_admin_fallback_card(
    stores: list[dict[str, Any]],
    *,
    public_base_url: str | None = None,
    checked_at: str | None = None,
    max_inline_stores: int = 25,
) -> dict[str, Any]:
    """构建管理员兜底告警卡片（针对督导缺失或督导飞书 ID 解析失败而无法直达督导的门店）。"""
    base_url = get_public_base_url(public_base_url)
    ts = checked_at or config.now_beijing()
    day = ts[:10]
    total = len(stores)

    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": (
                f"**管理员兜底告警（{day}）**\n"
                f"以下 **{total} 家**在网门店因缺少督导或督导飞书 ID **解析失败**，无法向督导本人发送提醒，请协助核对补全："
            ),
        },
        {"tag": "hr"},
    ]

    lines: list[str] = []
    for idx, st in enumerate(stores[:max_inline_stores], start=1):
        reg_tag = st.get("region") or "缺区域"
        sup_info = st.get("supervisor_name") or "未填"
        if st.get("supervisor_phone"):
            sup_info = f"{sup_info}（{st['supervisor_phone']}）"
        issues_str = "；".join(st.get("issue_labels") or [])
        lines.append(
            f"**{idx}. {st['name']}**（`{st['code']}` · {reg_tag} · 当前督导：{sup_info}）\n"
            f"- 需处理：{issues_str}\n"
            f"- 快捷入口：[点击补全该门店信息 →]({st['edit_url']})"
        )
    if total > max_inline_stores:
        lines.append(f"\n*其余 {total - max_inline_stores} 家请进入系统处理。*")

    elements.append({"tag": "markdown", "content": "\n\n".join(lines)})
    elements.append({"tag": "hr"})
    admin_buttons = _admin_fallback_buttons(stores, base_url=base_url)
    elements.append({
        "tag": "action",
        "actions": [_card_button(b["label"], b["url"], btn_type=b["type"]) for b in admin_buttons],
    })
    elements.append({
        "tag": "note",
        "elements": [
            {
                "tag": "plain_text",
                "content": f"巡检时间：{ts} · 管理员兜底提醒 · LanClaw",
            }
        ],
    })

    return {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {
            "title": {
                "tag": "plain_text",
                "content": f"【兰芯联络人】督导无法触达兜底告警（{total}家）",
            },
            "template": "red",
        },
        "elements": elements,
    }


def _resolve_admin_open_ids(
    *,
    admin_open_ids: list[str] | None = None,
    admin_phones: list[str] | None = None,
    resolver: feishu.PhoneResolver | None = None,
) -> tuple[list[str], list[str]]:
    """解析管理员兜底接收人 open_id 列表，返回 `(open_ids, warnings)`。"""
    warnings: list[str] = []
    oids: list[str] = []
    seen: set[str] = set()

    raw_oids = (
        list(admin_open_ids)
        if admin_open_ids is not None
        else _split_csv_env(os.getenv("CONTACTS_ADMIN_REMIND_OPEN_IDS", ""))
    )
    for oid in raw_oids:
        clean = ops.clean_text(oid)
        if clean and clean not in seen:
            seen.add(clean)
            oids.append(clean)

    raw_phones = (
        list(admin_phones)
        if admin_phones is not None
        else _split_csv_env(os.getenv("CONTACTS_ADMIN_REMIND_PHONES", ""))
    )
    clean_phones = [
        ops.normalize_phone(p, strict=False)
        for p in raw_phones
        if _is_valid_phone(ops.normalize_phone(p, strict=False))
    ]
    if clean_phones:
        fn = resolver or (feishu.resolve_phones_batch if feishu.feishu_enabled() else None)
        if fn is None:
            warnings.append("已配置管理员兜底手机号但未配置 LanClaw 凭据，无法解析管理员飞书 ID")
        else:
            try:
                resolved = fn(clean_phones) or {}
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"管理员兜底手机号飞书 ID 解析失败：{exc}")
                resolved = {}
            for p in clean_phones:
                oid = ops.clean_text(resolved.get(p))
                if oid and oid not in seen:
                    seen.add(oid)
                    oids.append(oid)
                elif not oid:
                    warnings.append(f"管理员兜底手机号飞书 ID 解析失败：{p}")

    return oids, warnings


def _build_todo_description(
    store: dict[str, Any],
    *,
    is_admin_fallback: bool = False,
) -> str:
    reg_tag = store.get("region") or "缺区域"
    lines = [
        f"门店：{store['name']}（{store['code']}）",
        f"区域：{reg_tag}",
    ]
    if is_admin_fallback:
        sup_info = store.get("supervisor_name") or "未填"
        if store.get("supervisor_phone"):
            sup_info = f"{sup_info}（{store['supervisor_phone']}）"
        lines.append(f"当前督导：{sup_info}（无法直达督导本人，已转管理员兜底）")
    lines.append("待处理项：")
    for lbl in store.get("issue_labels") or []:
        lines.append(f"- {lbl}")
    lines.append(f"快捷编辑：{store['edit_url']}")
    lines.append("全部补全且飞书 ID 解析成功后，下次巡检将自动关闭本待办。")
    return "\n".join(lines)


def _normalize_todo_config_local(
    conn: sqlite3.Connection,
    override: dict[str, Any] | None = None,
) -> dict[str, bool]:
    base = ops.get_todo_settings(conn)
    if override is None:
        return base
    todo_mod = _load_feishu_todo_module()
    if todo_mod is not None and hasattr(todo_mod, "normalize_todo_config"):
        return todo_mod.normalize_todo_config(
            override,
            default_supervisor=base["todo_for_supervisor"],
            default_store=base["todo_for_store"],
        )
    return {
        "todo_for_supervisor": ops._parse_meta_bool(
            override.get("todo_for_supervisor"),
            base["todo_for_supervisor"],
        ),
        "todo_for_store": ops._parse_meta_bool(
            override.get("todo_for_store"),
            base["todo_for_store"],
        ),
    }


def _reconcile_feishu_todos(
    conn: sqlite3.Connection,
    *,
    report: dict[str, Any],
    resolved_admins: list[str],
    todo_client: Any | None = None,
    todo_config: dict[str, bool] | None = None,
    dry_run: bool = False,
    persist_conn: sqlite3.Connection | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """对账并同步飞书 Todo（按 todo_for_supervisor / todo_for_store 配置创建、防重更新与自动完成）。"""
    checked_at = report["checked_at"]
    day = checked_at[:10]
    due_at = f"{day} 18:00:00"
    warnings: list[str] = []
    todo_cfg = _normalize_todo_config_local(conn, todo_config)

    # 1. 构建当前应处于未完成状态的 Todo 目标集合（按 (store_code, recipient_open_id, recipient_role) 唯一）
    desired: dict[tuple[str, str, str], dict[str, Any]] = {}
    all_incomplete_stores: dict[str, dict[str, Any]] = {}

    for grp in report["supervisor_groups"]:
        sup_oid = ops.clean_text(grp.get("open_id"))
        for st in grp.get("stores") or []:
            code = st["code"]
            all_incomplete_stores[code] = st
            if todo_cfg["todo_for_supervisor"] and sup_oid:
                desired[(code, sup_oid, "supervisor")] = {
                    "store_code": code,
                    "recipient_open_id": sup_oid,
                    "recipient_role": "supervisor",
                    "summary": f"补全门店联系人：{code} {st['name']}",
                    "description": _build_todo_description(st, is_admin_fallback=False),
                    "due_at": due_at,
                    "origin_name": "兰芯联络人",
                    "origin_url": st["edit_url"],
                    "origin_title": "前往补全门店信息",
                    "system": "lanxin-contacts",
                    "base_dedup_key": f"incomplete:{code}:{sup_oid}",
                }

    for st in report["admin_fallback_stores"]:
        code = st["code"]
        all_incomplete_stores[code] = st
        if todo_cfg["todo_for_supervisor"] and resolved_admins:
            for admin_oid in resolved_admins:
                desired[(code, admin_oid, "admin")] = {
                    "store_code": code,
                    "recipient_open_id": admin_oid,
                    "recipient_role": "admin",
                    "summary": f"【兜底】补全门店督导/联系人：{code} {st['name']}",
                    "description": _build_todo_description(st, is_admin_fallback=True),
                    "due_at": due_at,
                    "origin_name": "兰芯联络人",
                    "origin_url": st["edit_url"],
                    "origin_title": "前往补全门店信息",
                    "system": "lanxin-contacts",
                    "base_dedup_key": f"admin-incomplete:{code}:{admin_oid}",
                }

    if todo_cfg["todo_for_store"]:
        for code, st in sorted(all_incomplete_stores.items()):
            for mgr in st.get("resolved_managers") or []:
                m_oid = ops.clean_text(mgr.get("open_id"))
                if not m_oid or (code, m_oid, "supervisor") in desired:
                    continue
                desired[(code, m_oid, "store")] = {
                    "store_code": code,
                    "recipient_open_id": m_oid,
                    "recipient_role": "store",
                    "summary": f"补全本店联系人信息：{code} {st['name']}",
                    "description": _build_todo_description(st, is_admin_fallback=False),
                    "due_at": due_at,
                    "origin_name": "兰芯联络人",
                    "origin_url": st["edit_url"],
                    "origin_title": "前往补全门店信息",
                    "system": "lanxin-contacts",
                    "base_dedup_key": f"store-incomplete:{code}:{m_oid}",
                }

    # 2. 读取库中已有 Todo 跟踪记录
    existing_rows = db.list_feishu_todos(conn)
    by_key = {
        (str(r["store_code"]), str(r["recipient_open_id"]), str(r["recipient_role"])): r
        for r in existing_rows
    }
    open_rows = [r for r in existing_rows if str(r["status"]) == "open"]

    stale_open_rows = [
        r
        for r in open_rows
        if (str(r["store_code"]), str(r["recipient_open_id"]), str(r["recipient_role"])) not in desired
    ]

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "status": "ok",
        "todo_config": dict(todo_cfg),
        "desired_count": len(desired),
        "created_count": 0,
        "updated_count": 0,
        "completed_count": 0,
        "failed_count": 0,
        "skipped_count": 0,
        "planned_create_count": 0,
        "planned_update_count": 0,
        "planned_complete_count": 0,
        "permission_denied": False,
        "missing_scopes": [],
        "items": [],
    }

    # 没有任何待创建/更新也没有待自动完成的 Todo -> 直接返回
    if not desired and not stale_open_rows:
        summary["status"] = "noop"
        return summary, warnings

    # 3. 预演模式（--dry-run）：零网络调用、零写库，输出完整计划
    if dry_run:
        summary["status"] = "dry_run"
        for key, spec in sorted(desired.items()):
            existing = by_key.get(key)
            if existing and str(existing["status"]) == "open" and str(existing["task_guid"]):
                summary["planned_update_count"] += 1
                summary["items"].append({
                    "action": "dry_run_update",
                    "store_code": spec["store_code"],
                    "recipient_open_id": spec["recipient_open_id"],
                    "recipient_role": spec["recipient_role"],
                    "task_guid": str(existing["task_guid"]),
                    "summary": spec["summary"],
                })
            else:
                summary["planned_create_count"] += 1
                summary["items"].append({
                    "action": "dry_run_create",
                    "store_code": spec["store_code"],
                    "recipient_open_id": spec["recipient_open_id"],
                    "recipient_role": spec["recipient_role"],
                    "task_guid": "",
                    "summary": spec["summary"],
                })
        for row in stale_open_rows:
            summary["planned_complete_count"] += 1
            summary["items"].append({
                "action": "dry_run_complete",
                "store_code": str(row["store_code"]),
                "recipient_open_id": str(row["recipient_open_id"]),
                "recipient_role": str(row["recipient_role"]),
                "task_guid": str(row["task_guid"]),
                "summary": str(row["summary"]),
            })
        return summary, warnings

    # 4. 构造或使用注入的 FeishuTodoClient
    client = todo_client
    if client is None:
        todo_mod = _load_feishu_todo_module()
        if todo_mod is None:
            summary["status"] = "module_unavailable"
            summary["skipped_count"] = len(desired) + len(stale_open_rows)
            warnings.append("未找到 lanxin_auth.feishu_todo 模块，已跳过飞书待办同步（不影响卡片提醒）")
            return summary, warnings
        app_id, app_secret = config.feishu_credentials()
        if app_id and app_secret:
            client = todo_mod.FeishuTodoClient(app_id, app_secret, dry_run=False, system="contacts")
        else:
            client = todo_mod.from_env("CONTACTS_", dry_run=False, system="contacts")
            if client is None:
                summary["status"] = "unconfigured"
                summary["skipped_count"] = len(desired) + len(stale_open_rows)
                return summary, warnings

    if getattr(client, "enabled", True) is False:
        summary["status"] = "disabled"
        summary["skipped_count"] = len(desired) + len(stale_open_rows)
        return summary, warnings

    audit_conn = persist_conn or conn
    permission_denied = False
    disabled_hit = False
    missing_scopes: set[str] = set()

    # 5. Upsert 所有当前待补全门店 Todo（新建或重复日原地更新）
    desired_items = sorted(desired.items())
    for idx, (key, spec) in enumerate(desired_items):
        if permission_denied or disabled_hit:
            summary["skipped_count"] += len(desired_items) - idx
            break
        existing = by_key.get(key)
        if existing and str(existing["status"]) == "open" and str(existing["task_guid"]):
            existing_guid = str(existing["task_guid"])
            reopen_count = int(existing.get("reopen_count") or 0)
        elif existing:
            existing_guid = ""
            reopen_count = int(existing.get("reopen_count") or 0) + 1
        else:
            existing_guid = ""
            reopen_count = 0

        dedup_key = (
            spec["base_dedup_key"]
            if reopen_count == 0
            else f"{spec['base_dedup_key']}:r{reopen_count}"
        )

        try:
            res = client.upsert_todo(
                existing_guid,
                summary=spec["summary"],
                assignee_open_ids=[spec["recipient_open_id"]],
                description=spec["description"],
                due_at=spec["due_at"],
                origin_name=spec["origin_name"],
                origin_url=spec["origin_url"],
                origin_title=spec["origin_title"],
                system=spec["system"],
                dedup_key=dedup_key,
            )
        except Exception as exc:  # noqa: BLE001
            summary["failed_count"] += 1
            warnings.append(f"飞书待办同步异常({spec['store_code']}): {exc}")
            summary["items"].append({
                "action": "error",
                "store_code": spec["store_code"],
                "recipient_open_id": spec["recipient_open_id"],
                "recipient_role": spec["recipient_role"],
                "task_guid": existing_guid,
                "error": str(exc),
            })
            continue

        if getattr(res, "permission_missing", False) or getattr(res, "action", "") == "permission_denied":
            permission_denied = True
            summary["permission_denied"] = True
            summary["status"] = "permission_denied"
            for sc in getattr(res, "missing_scopes", None) or []:
                missing_scopes.add(str(sc))
            summary["failed_count"] += 1
            err_msg = str(getattr(res, "error", "") or "缺少飞书任务权限（99991672）")
            warnings.append(f"飞书待办权限未开通（非阻塞，卡片提醒不受影响）：{err_msg}")
            summary["items"].append({
                "action": "permission_denied",
                "store_code": spec["store_code"],
                "recipient_open_id": spec["recipient_open_id"],
                "recipient_role": spec["recipient_role"],
                "task_guid": existing_guid,
                "error": err_msg,
            })
            continue

        if getattr(res, "action", "") == "disabled":
            disabled_hit = True
            summary["status"] = "disabled"
            summary["skipped_count"] += 1
            continue

        if getattr(res, "ok", False) and str(getattr(res, "task_guid", "") or ""):
            guid = str(res.task_guid)
            url = str(getattr(res, "url", "") or "")
            action = str(getattr(res, "action", "") or ("updated" if existing_guid else "created"))
            with audit_conn:
                db.upsert_feishu_todo_row(
                    audit_conn,
                    store_code=spec["store_code"],
                    recipient_open_id=spec["recipient_open_id"],
                    recipient_role=spec["recipient_role"],
                    task_guid=guid,
                    task_url=url,
                    summary=spec["summary"],
                    reopen_count=reopen_count,
                    now=checked_at,
                )
            if action == "updated":
                summary["updated_count"] += 1
            else:
                summary["created_count"] += 1
            summary["items"].append({
                "action": action,
                "store_code": spec["store_code"],
                "recipient_open_id": spec["recipient_open_id"],
                "recipient_role": spec["recipient_role"],
                "task_guid": guid,
                "url": url,
            })
        else:
            summary["failed_count"] += 1
            err_msg = str(getattr(res, "error", "") or "飞书待办返回失败")
            warnings.append(f"飞书待办同步失败({spec['store_code']}): {err_msg}")
            summary["items"].append({
                "action": str(getattr(res, "action", "") or "error"),
                "store_code": spec["store_code"],
                "recipient_open_id": spec["recipient_open_id"],
                "recipient_role": spec["recipient_role"],
                "task_guid": existing_guid,
                "error": err_msg,
            })

    # 6. 自动完成已补全、已退网或督导已变更的旧 Todo
    if permission_denied or disabled_hit:
        summary["skipped_count"] += len(stale_open_rows)
    else:
        for idx, row in enumerate(stale_open_rows):
            if permission_denied or disabled_hit:
                summary["skipped_count"] += len(stale_open_rows) - idx
                break
            guid = str(row["task_guid"])
            s_code = str(row["store_code"])
            r_oid = str(row["recipient_open_id"])
            r_role = str(row["recipient_role"])
            try:
                res = client.complete_todo(guid)
            except Exception as exc:  # noqa: BLE001
                summary["failed_count"] += 1
                warnings.append(f"飞书待办自动完成异常({s_code}): {exc}")
                continue

            if getattr(res, "permission_missing", False) or getattr(res, "action", "") == "permission_denied":
                permission_denied = True
                summary["permission_denied"] = True
                summary["status"] = "permission_denied"
                for sc in getattr(res, "missing_scopes", None) or []:
                    missing_scopes.add(str(sc))
                summary["failed_count"] += 1
                err_msg = str(getattr(res, "error", "") or "缺少飞书任务权限（99991672）")
                warnings.append(f"飞书待办权限未开通（自动完成已降级跳过）：{err_msg}")
                continue

            if getattr(res, "action", "") == "disabled":
                disabled_hit = True
                summary["status"] = "disabled"
                summary["skipped_count"] += 1
                continue

            if getattr(res, "ok", False):
                with audit_conn:
                    db.mark_feishu_todo_completed(
                        audit_conn,
                        store_code=s_code,
                        recipient_open_id=r_oid,
                        recipient_role=r_role,
                        now=checked_at,
                    )
                summary["completed_count"] += 1
                summary["items"].append({
                    "action": "completed",
                    "store_code": s_code,
                    "recipient_open_id": r_oid,
                    "recipient_role": r_role,
                    "task_guid": guid,
                })
            else:
                summary["failed_count"] += 1
                err_msg = str(getattr(res, "error", "") or "自动完成失败")
                warnings.append(f"飞书待办自动完成失败({s_code}): {err_msg}")

    summary["missing_scopes"] = sorted(missing_scopes)
    if summary["status"] == "ok" and summary["failed_count"] > 0:
        summary["status"] = "partial_error"
    return summary, warnings


def run_reminders(
    conn: sqlite3.Connection,
    *,
    public_base_url: str | None = None,
    card_sender: CardSender | None = None,
    im_client: feishu.FeishuClient | None = None,
    todo_client: Any | None = None,
    todo_config: dict[str, bool] | None = None,
    resolver: feishu.PhoneResolver | None = None,
    admin_open_ids: list[str] | None = None,
    admin_phones: list[str] | None = None,
    dry_run: bool = False,
    actor: str = REMIND_ACTOR,
    persist_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """执行 Step B：全量巡检并通过 LanClaw 给督导（及兜底管理员）发送交互卡片并同步飞书待办。"""
    report = build_completeness_report(conn, public_base_url=public_base_url)
    checked_at = report["checked_at"]
    warnings: list[str] = []

    hc_store = None
    patrol_rule = None
    patrol_configured = False
    _hc_ctx = None
    try:
        from lanxin_auth.lanclaw import NotifyConfigStore as _HcNotifyStore, lanclaw_context as _hc_ctx_fn

        _hc_ctx = _hc_ctx_fn
        _rf = config.notify_rules_path()
        if _rf.is_file():
            hc_store = _HcNotifyStore("contacts", _rf)
            patrol_configured = hc_store.has_trigger_configured("contact_incomplete_patrol")
            patrol_rule = hc_store.primary_rule_for_trigger("contact_incomplete_patrol")
    except Exception:  # noqa: BLE001
        hc_store = None
        patrol_rule = None

    patrol_roles = set((patrol_rule or {}).get("recipient_roles") or ["supervisor", "store", "admin"])
    if patrol_configured and patrol_rule is None:
        do_notify = False
        do_todo = False
    else:
        delivery_mode = (patrol_rule.get("delivery_mode") if patrol_rule else None) or "both"
        do_notify = delivery_mode in ("notify", "both")
        do_todo = delivery_mode in ("todo", "both")
    do_sup_notify = do_notify and ("supervisor" in patrol_roles)
    do_admin_notify = do_notify and ("admin" in patrol_roles)

    sender: CardSender | None = card_sender
    if sender is None and not dry_run and do_notify:
        client = im_client or feishu.FeishuClient()
        if client.is_configured:
            sender = client.send_interactive_card

    supervisor_results: list[dict[str, Any]] = []
    sent_count = 0
    failed_count = 0

    for grp in report["supervisor_groups"]:
        card = build_supervisor_reminder_card(
            grp,
            public_base_url=report["public_base_url"],
            checked_at=checked_at,
        )
        entry: dict[str, Any] = {
            "open_id": grp["open_id"],
            "name": grp["name"],
            "store_count": len(grp["stores"]),
            "store_codes": [s["code"] for s in grp["stores"]],
            "status": "dry_run" if dry_run else ("skipped_by_rule" if not do_sup_notify else "pending"),
            "message_id": "",
            "error": "",
        }
        if dry_run:
            entry["card"] = card
        elif not do_sup_notify:
            pass
        elif sender is None:
            entry["status"] = "failed"
            entry["error"] = "未配置 LanClaw 飞书凭据，无法发送提醒卡片"
            failed_count += 1
            warnings.append(f"发送督导提醒失败({grp['name']}): {entry['error']}")
        else:
            try:
                first_store = grp["stores"][0] if grp["stores"] else {}
                sup_action_url = (
                    str(first_store.get("edit_url") or "")
                    if len(grp["stores"]) == 1
                    else f"{report['public_base_url']}/"
                )
                sup_action_label = "前往补全门店信息" if len(grp["stores"]) == 1 else "查看门店联络人"
                sup_buttons = _supervisor_card_buttons(
                    grp["stores"],
                    base_url=report["public_base_url"],
                )
                if _hc_ctx is not None:
                    with _hc_ctx(
                        rule_id=str((patrol_rule or {}).get("id") or "contacts_incomplete_patrol"),
                        event_type="contact_incomplete_patrol",
                        action_url=sup_action_url,
                        action_label=sup_action_label,
                        buttons=sup_buttons,
                        scene=str((patrol_rule or {}).get("name") or "门店联络人信息缺漏每日巡检提醒"),
                        recipient_name=str(grp.get("name") or ""),
                        recipient_role="supervisor",
                        region=str(first_store.get("region") or ""),
                        store_code=str(first_store.get("code") or ""),
                        store_name=str(first_store.get("name") or ""),
                        biz_key=f"patrol:{checked_at[:10]}:{grp['open_id']}",
                    ):
                        resp = sender(grp["open_id"], card) or {}
                else:
                    resp = sender(grp["open_id"], card) or {}
                entry["status"] = "sent"
                entry["message_id"] = str(resp.get("message_id") or "")
                sent_count += 1
            except Exception as exc:  # noqa: BLE001
                entry["status"] = "failed"
                entry["error"] = str(exc)
                failed_count += 1
                warnings.append(f"发送督导提醒失败({grp['name']}): {exc}")
        supervisor_results.append(entry)

    # 管理员兜底告警
    admin_results: list[dict[str, Any]] = []
    admin_sent_count = 0
    admin_failed_count = 0
    admin_card: dict[str, Any] | None = None
    resolved_admins: list[str] = []

    if report["admin_fallback_stores"]:
        admin_card = build_admin_fallback_card(
            report["admin_fallback_stores"],
            public_base_url=report["public_base_url"],
            checked_at=checked_at,
        )
        resolved_admins, admin_warns = _resolve_admin_open_ids(
            admin_open_ids=admin_open_ids,
            admin_phones=admin_phones,
            resolver=resolver,
        )
        warnings.extend(admin_warns)
        if not resolved_admins:
            warnings.append(
                f"存在 {report['admin_fallback_count']} 家门店缺少督导或督导飞书 ID 解析失败，"
                "但未配置 CONTACTS_ADMIN_REMIND_OPEN_IDS / CONTACTS_ADMIN_REMIND_PHONES，仅记录日志"
            )
        for oid in resolved_admins:
            a_entry: dict[str, Any] = {
                "open_id": oid,
                "store_count": report["admin_fallback_count"],
                "store_codes": [s["code"] for s in report["admin_fallback_stores"]],
                "status": "dry_run" if dry_run else ("skipped_by_rule" if not do_admin_notify else "pending"),
                "message_id": "",
                "error": "",
            }
            if dry_run:
                a_entry["card"] = admin_card
            elif not do_admin_notify:
                pass
            elif sender is None:
                a_entry["status"] = "failed"
                a_entry["error"] = "未配置 LanClaw 飞书凭据，无法发送管理员兜底告警"
                admin_failed_count += 1
                warnings.append(f"发送管理员兜底告警失败({oid}): {a_entry['error']}")
            else:
                try:
                    admin_buttons = _admin_fallback_buttons(
                        report["admin_fallback_stores"],
                        base_url=report["public_base_url"],
                    )
                    admin_action_url = admin_buttons[0]["url"] if admin_buttons else f"{report['public_base_url']}/"
                    admin_action_label = admin_buttons[0]["label"] if admin_buttons else "查看门店联络人"
                    if _hc_ctx is not None:
                        with _hc_ctx(
                            rule_id=str((patrol_rule or {}).get("id") or "contacts_incomplete_patrol"),
                            event_type="contact_incomplete_patrol",
                            action_url=admin_action_url,
                            action_label=admin_action_label,
                            buttons=admin_buttons,
                            scene=str((patrol_rule or {}).get("name") or "门店联络人信息缺漏每日巡检提醒"),
                            recipient_name="系统管理员",
                            recipient_role="admin",
                            biz_key=f"patrol-admin:{checked_at[:10]}:{oid}",
                        ):
                            resp = sender(oid, admin_card) or {}
                    else:
                        resp = sender(oid, admin_card) or {}
                    a_entry["status"] = "sent"
                    a_entry["message_id"] = str(resp.get("message_id") or "")
                    admin_sent_count += 1
                except Exception as exc:  # noqa: BLE001
                    a_entry["status"] = "failed"
                    a_entry["error"] = str(exc)
                    admin_failed_count += 1
                    warnings.append(f"发送管理员兜底告警失败({oid}): {exc}")
            admin_results.append(a_entry)

    if not do_todo:
        effective_todo_cfg = {"todo_for_supervisor": False, "todo_for_store": False}
    elif todo_config is None and hc_store is not None and patrol_rule is not None:
        effective_todo_cfg = hc_store.derive_todo_flags("contact_incomplete_patrol")
    else:
        effective_todo_cfg = todo_config

    if not dry_run and hc_store is not None and patrol_rule and (patrol_rule.get("custom_recipients") or []) and report["incomplete_store_count"] > 0:
        try:
            from lanxin_auth.lanclaw import dispatch_rule_to_recipients, is_lanclaw_enabled

            if is_lanclaw_enabled():
                sample_st = (
                    (report["supervisor_groups"][0]["stores"][0] if report["supervisor_groups"] and report["supervisor_groups"][0].get("stores") else None)
                    or (report["admin_fallback_stores"][0] if report["admin_fallback_stores"] else None)
                    or {}
                )
                custom_code = str(sample_st.get("code") or "").strip()
                custom_action_url = str(sample_st.get("edit_url") or f"{report['public_base_url']}/")
                custom_action_label = "前往补全门店信息" if sample_st.get("edit_url") else "查看门店联络人"
                custom_buttons = [
                    {"label": custom_action_label, "url": custom_action_url, "type": "primary"},
                ]
                if custom_code:
                    custom_buttons.append(
                        {"label": "查看门店联络人", "url": f"{report['public_base_url']}/stores/{custom_code}", "type": "default"}
                    )
                dispatch_rule_to_recipients(
                    hc_store,
                    {**patrol_rule, "group_target": ""},
                    recipients=[],
                    client=feishu.make_lanclaw_client(default_buttons=custom_buttons),
                    context={
                        "门店编码": sample_st.get("code") or "",
                        "门店名称": sample_st.get("name") or "",
                        "区域": sample_st.get("region") or "",
                        "待补全门店数": str(report["incomplete_store_count"]),
                        "缺漏事项": "、".join(sample_st.get("issue_labels") or []) or "联络人信息待补全",
                    },
                    action_url=custom_action_url,
                    action_label=custom_action_label,
                    event_type="contact_incomplete_patrol",
                    biz_key=f"patrol-custom:{checked_at[:10]}",
                )
        except Exception:  # noqa: BLE001
            pass
    # 同步飞书 Todo（新建 / 重复日更新防重 / 已补全自动关闭；99991672 非阻塞降级）
    todo_summary, todo_warns = _reconcile_feishu_todos(
        conn,
        report=report,
        resolved_admins=resolved_admins,
        todo_client=todo_client,
        todo_config=effective_todo_cfg,
        dry_run=dry_run,
        persist_conn=persist_conn,
    )
    warnings.extend(todo_warns)

    result = {
        "dry_run": dry_run,
        "checked_at": checked_at,
        "public_base_url": report["public_base_url"],
        "active_store_count": report["active_store_count"],
        "complete_store_count": report["complete_store_count"],
        "incomplete_store_count": report["incomplete_store_count"],
        "supervisor_group_count": report["supervisor_group_count"],
        "supervisor_sent_count": sent_count,
        "supervisor_failed_count": failed_count,
        "supervisor_results": supervisor_results,
        "admin_fallback_count": report["admin_fallback_count"],
        "admin_fallback_stores": report["admin_fallback_stores"],
        "admin_sent_count": admin_sent_count,
        "admin_failed_count": admin_failed_count,
        "admin_results": admin_results,
        "todos": todo_summary,
        "warnings": warnings,
    }
    if dry_run and admin_card is not None:
        result["admin_fallback_card"] = admin_card

    if not dry_run:
        audit_conn = persist_conn or conn
        if report["incomplete_store_count"] == 0:
            summary_text = f"每日巡检完成：{report['active_store_count']} 家在网门店信息全部完整且飞书 ID 已解析，无需发送提醒"
        else:
            summary_text = (
                f"每日提醒完成：巡检 {report['active_store_count']} 家，待补全/解析失败 {report['incomplete_store_count']} 家；"
                f"通知督导 {sent_count}/{report['supervisor_group_count']} 人"
            )
            if report["admin_fallback_count"]:
                summary_text += (
                    f"，督导无法触达 {report['admin_fallback_count']} 家"
                    f"（兜底通知管理员 {admin_sent_count} 人）"
                )
            if failed_count or admin_failed_count:
                summary_text += f"，发送失败 {failed_count + admin_failed_count} 条"
        if todo_summary["created_count"] or todo_summary["updated_count"] or todo_summary["completed_count"]:
            summary_text += (
                f"；飞书待办：新建 {todo_summary['created_count']}、"
                f"更新 {todo_summary['updated_count']}、自动完成 {todo_summary['completed_count']}"
            )
        elif todo_summary.get("permission_denied"):
            summary_text += "；飞书待办权限未开通（已降级跳过）"

        # meta/audit 中精简保存（避免把完整卡片 JSON 塞进 meta）
        compact_meta = {
            k: v
            for k, v in result.items()
            if k not in ("supervisor_results", "admin_results", "admin_fallback_card", "todos")
        }
        compact_meta["todos"] = {k: v for k, v in todo_summary.items() if k != "items"}
        compact_meta["supervisor_notified"] = [
            {
                "name": r["name"],
                "open_id": r["open_id"],
                "store_codes": r["store_codes"],
                "status": r["status"],
                "error": r["error"],
            }
            for r in supervisor_results
        ]
        compact_meta["admin_fallback_codes"] = [s["code"] for s in report["admin_fallback_stores"]]
        with audit_conn:
            db.set_meta(audit_conn, "last_remind_at", checked_at)
            db.set_meta(audit_conn, "last_remind_summary_json", json.dumps(compact_meta, ensure_ascii=False))
            ops._record_audit(
                audit_conn,
                actor=actor,
                actor_role="system",
                action="daily_remind",
                store_code="",
                store_name="",
                summary=summary_text,
                diff=compact_meta,
                ts=checked_at,
            )

    return result


def run_daily_job(
    conn: sqlite3.Connection,
    *,
    do_sync: bool = True,
    do_remind: bool = True,
    dry_run: bool = False,
    bitable_client: feishu.FeishuClient | None = None,
    im_client: feishu.FeishuClient | None = None,
    todo_client: Any | None = None,
    todo_config: dict[str, bool] | None = None,
    source_records: list[dict[str, Any]] | None = None,
    supervisor_rows: list[dict[str, Any]] | None = None,
    app_token: str | None = None,
    table_id: str | None = None,
    view_id: str | None = None,
    supervisor_table_id: str | None = None,
    min_retire_stores: int | None = None,
    public_base_url: str | None = None,
    export_out: str | Path | None = None,
    resolver: feishu.PhoneResolver | None = None,
    card_sender: CardSender | None = None,
    admin_open_ids: list[str] | None = None,
    admin_phones: list[str] | None = None,
) -> dict[str, Any]:
    """统一入口：串联 Step A（同步）与 Step B（巡检提醒），dry_run 共享同一内存副本以便预览同步后提醒结果。"""
    out: dict[str, Any] = {
        "dry_run": dry_run,
        "ran_at": config.now_beijing(),
        "sync": None,
        "remind": None,
    }
    work_conn = _clone_db_in_memory(conn) if (dry_run and do_sync) else conn
    try:
        if do_sync:
            out["sync"] = sync_from_bitable(
                conn,
                bitable_client=bitable_client,
                source_records=source_records,
                supervisor_rows=supervisor_rows,
                app_token=app_token,
                table_id=table_id,
                view_id=view_id,
                supervisor_table_id=supervisor_table_id,
                min_retire_stores=min_retire_stores,
                resolver=resolver,
                export_out=export_out,
                do_export=not dry_run,
                dry_run=dry_run,
                _work_conn=work_conn,
            )
        if do_remind:
            out["remind"] = run_reminders(
                work_conn,
                public_base_url=public_base_url,
                card_sender=card_sender,
                im_client=im_client,
                todo_client=todo_client,
                todo_config=todo_config,
                resolver=resolver,
                admin_open_ids=admin_open_ids,
                admin_phones=admin_phones,
                dry_run=dry_run,
                persist_conn=conn,
            )
        return out
    finally:
        if work_conn is not conn:
            work_conn.close()


def _format_human_summary(result: dict[str, Any]) -> str:
    prefix = "[lanxin_contacts.sync_job DRY-RUN]" if result.get("dry_run") else "[lanxin_contacts.sync_job]"
    lines: list[str] = []
    sync_res = result.get("sync")
    if sync_res is not None:
        lines.append(
            f"{prefix} 同步完成：源表 {sync_res['source_count']} 家 | "
            f"新增 {sync_res['added_count']} | 更新 {sync_res['updated_count']} | "
            f"恢复 {sync_res['restored_count']} | 退网 {sync_res['retired_count']} | "
            f"无变化 {sync_res['unchanged_count']}"
        )
        if sync_res.get("retire_guard_triggered"):
            lines.append(
                f"{prefix} [WARN] 退网安全阀触发：跳过 {len(sync_res['retire_skipped_codes'])} 家退网"
            )
        oid_res = sync_res.get("open_id_resolve") or {}
        if not oid_res.get("skipped"):
            lines.append(
                f"{prefix} 飞书 ID 补全：检查 {oid_res.get('checked', 0)}，"
                f"成功 {oid_res.get('resolved', 0)}，解析失败 {oid_res.get('remaining', 0)}"
            )
        for w in sync_res.get("warnings") or []:
            lines.append(f"{prefix} [WARN] {w}")

    rem_res = result.get("remind")
    if rem_res is not None:
        lines.append(
            f"{prefix} 巡检提醒：在网 {rem_res['active_store_count']} 家，"
            f"完整 {rem_res['complete_store_count']} 家，待处理 {rem_res['incomplete_store_count']} 家 | "
            f"督导分组 {rem_res['supervisor_group_count']}（已发 {rem_res['supervisor_sent_count']}，"
            f"失败 {rem_res['supervisor_failed_count']}）| "
            f"兜底告警门店 {rem_res['admin_fallback_count']}（已发管理员 {rem_res['admin_sent_count']}）"
        )
        todo_res = rem_res.get("todos") or {}
        if todo_res:
            if rem_res.get("dry_run"):
                lines.append(
                    f"{prefix} 飞书待办预演：拟新建 {todo_res.get('planned_create_count', 0)} | "
                    f"拟更新 {todo_res.get('planned_update_count', 0)} | "
                    f"拟自动完成 {todo_res.get('planned_complete_count', 0)}"
                )
            else:
                lines.append(
                    f"{prefix} 飞书待办({todo_res.get('status', 'ok')})："
                    f"新建 {todo_res.get('created_count', 0)} | 更新 {todo_res.get('updated_count', 0)} | "
                    f"自动完成 {todo_res.get('completed_count', 0)} | 失败 {todo_res.get('failed_count', 0)}"
                )
        for sr in rem_res.get("supervisor_results") or []:
            lines.append(
                f"  - 督导 {sr['name']} ({sr['status']}): {sr['store_count']} 家 {sr['store_codes']}"
                + (f" error={sr['error']}" if sr.get("error") else "")
            )
        for st in rem_res.get("admin_fallback_stores") or []:
            lines.append(
                f"  - [兜底] {st['code']} {st['name']} (督导={st['supervisor_group_key']}): "
                + "；".join(st["issue_labels"])
            )
        for w in rem_res.get("warnings") or []:
            lines.append(f"{prefix} [WARN] {w}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="兰芯联络人：每日同步源多维表格并经 LanClaw 提醒督导补全")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认 CONTACTS_DB）")
    parser.add_argument("--export", default=None, help="store_directory.json 导出路径（默认 CONTACTS_EXPORT_PATH）")
    parser.add_argument("--dry-run", action="store_true", help="预演模式：不写库、不导出、不发送任何飞书消息")
    parser.add_argument(
        "--sync-only",
        "--skip-remind",
        dest="sync_only",
        action="store_true",
        help="仅执行多维表格同步（跳过提醒，支持 --sync-only / --skip-remind）",
    )
    parser.add_argument("--remind-only", action="store_true", help="仅执行完整性巡检与提醒（跳过同步）")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出完整结果")
    parser.add_argument("--app-token", default=None, help="覆盖源多维表格 app_token")
    parser.add_argument("--table-id", default=None, help="覆盖源多维表格 table_id")
    parser.add_argument("--view-id", default=None, help="覆盖源多维表格 view_id")
    parser.add_argument("--supervisor-table-id", default=None, help="覆盖伴随督导表 table_id（传 none 禁用）")
    parser.add_argument("--min-retire-stores", type=int, default=None, help="退网安全阀最小门店数（默认 50）")
    parser.add_argument("--public-base-url", default=None, help="覆盖提醒卡片中的系统公网根地址")
    args = parser.parse_args(argv)

    if args.sync_only and args.remind_only:
        parser.error("--sync-only 与 --remind-only 不能同时指定")

    conn = db.connect(args.db)
    try:
        result = run_daily_job(
            conn,
            do_sync=not args.remind_only,
            do_remind=not args.sync_only,
            dry_run=args.dry_run,
            app_token=args.app_token,
            table_id=args.table_id,
            view_id=args.view_id,
            supervisor_table_id=args.supervisor_table_id,
            min_retire_stores=args.min_retire_stores,
            public_base_url=args.public_base_url,
            export_out=args.export,
        )
    finally:
        conn.close()

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(_format_human_summary(result))

    # 如有发送失败（非 dry-run），返回非 0 以便定时监控感知
    rem = result.get("remind") or {}
    if not args.dry_run and (rem.get("supervisor_failed_count", 0) > 0 or rem.get("admin_failed_count", 0) > 0):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
