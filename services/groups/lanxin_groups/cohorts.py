"""统一用户分群管理模块（中台 2：门店与用户分群）。

核心能力：
1. 严格二分类实体架构（人 / 车）：
   - `person`（人）：唯一 ID `owner_id`（客户编号），基础底表 `base-person-owners`（车主档案）及预置分群
     （`builtin-person-vip`、`builtin-person-wechat`、`builtin-person-multi`、`builtin-person-fleet`）；
   - `vehicle`（车）：唯一 ID `vin`（VIN），基础底表 `base-vehicle-files`（车辆档案）、默认交付明细
     `default-delivery`（已交付车辆明细（默认），100% 兼容原 NSS 规则）及预置分群
     （`builtin-vip-owners`、`builtin-wechat-group-owners`、`builtin-series-*`）。
2. 底表条件筛选建群（`cohort_mode = 'filter'`）：支持基于人/车底表实时组合筛选条件建群并随同步自动刷新。
3. 上传数据集交叉分析（`cohort_mode = 'upload'`）：支持上传 Excel `.xlsx` 或 `.csv`，按客户编号/手机号（人）
   或 VIN（车）自动关联底表档案并输出完整实体交叉分析摘要（命中率、区域/VIP/入群/车型/自定义列分布）。
4. 对外提供标准用户分群列表、详情（含字段 schema 与交叉分析）、明细记录（含直链 `owner_url`/`vehicle_url`）与模板下载。
"""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import json
import re
import sqlite3
import unicodedata
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from . import config, db, engine, ops, owners, privacy

ENTITY_PERSON = "person"
ENTITY_VEHICLE = "vehicle"
ENTITY_STORE = "store"
VALID_ENTITY_TYPES = frozenset({ENTITY_PERSON, ENTITY_VEHICLE, ENTITY_STORE})

BASE_PERSON_ID = "base-person-owners"
BASE_VEHICLE_ID = "base-vehicle-files"
BASE_STORE_ID = "base-store-directory"

BUILTIN_PERSON_VIP_ID = "builtin-person-vip"
BUILTIN_PERSON_WECHAT_ID = "builtin-person-wechat"
BUILTIN_PERSON_MULTI_ID = "builtin-person-multi"
BUILTIN_PERSON_FLEET_ID = "builtin-person-fleet"
BUILTIN_PERSON_IDS = frozenset({
    BUILTIN_PERSON_VIP_ID,
    BUILTIN_PERSON_WECHAT_ID,
    BUILTIN_PERSON_MULTI_ID,
    BUILTIN_PERSON_FLEET_ID,
})

DEFAULT_COHORT_ID = "default-delivery"
DEFAULT_COHORT_NAME = "已交付车辆明细（默认）"
DEFAULT_COHORT_DESC = "已交付车辆与客户车辆关系数据集"
BUILTIN_VIP_ID = "builtin-vip-owners"
BUILTIN_WECHAT_ID = "builtin-wechat-group-owners"
BUILTIN_SERIES_PREFIX = "builtin-series-"
MANAGE_URL = "/segments/cohorts"

ENTITY_META: dict[str, dict[str, str]] = {
    ENTITY_PERSON: {
        "entity_type": ENTITY_PERSON,
        "entity_label": "人",
        "id_field": "owner_id",
        "id_label": "客户编号",
        "base_id": BASE_PERSON_ID,
        "base_name": "车主档案",
    },
    ENTITY_VEHICLE: {
        "entity_type": ENTITY_VEHICLE,
        "entity_label": "车",
        "id_field": "vin",
        "id_label": "VIN",
        "base_id": BASE_VEHICLE_ID,
        "base_name": "车辆档案",
    },
    ENTITY_STORE: {
        "entity_type": ENTITY_STORE,
        "entity_label": "门店",
        "id_field": "store_code",
        "id_label": "门店编码",
        "base_id": BASE_STORE_ID,
        "base_name": "门店档案",
    },
}

DELIVERY_SHEET_NAME = "预订订单数据明细"
DELIVERY_FIELD_PREFIX = "delivery:"
CUSTOM_FIELD_PREFIX = "custom:"

COHORT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
VIN_VALUE_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
VIN_HEADER_EXACT = frozenset({
    "vin",
    "vin码",
    "vin号",
    "车架号",
    "底盘号",
    "车辆识别代号",
    "车辆识别号",
    "vin_code",
    "vincode",
})
VIN_HEADER_HINT_RE = re.compile(r"(?:^vin|vin码|车架号|底盘号|车辆识别)", re.IGNORECASE)

PERSON_ID_HEADER_EXACT = frozenset({
    "客户编号",
    "客户id",
    "车主id",
    "用车人id",
    "车主编号",
    "用车人编号",
    "客户代码",
    "owner_id",
    "customer_id",
    "user_id",
    "client_id",
    "customer_code",
})
PERSON_ID_HEADER_HINT_RE = re.compile(
    r"(?:客户编号|客户\s*id|车主\s*id|用车人\s*id|车主编号|用车人编号|owner[_\s-]?id|customer[_\s-]?id)",
    re.IGNORECASE,
)
PHONE_HEADER_EXACT = frozenset({
    "手机号",
    "手机号码",
    "联系电话",
    "电话",
    "车主电话",
    "用车人电话",
    "客户电话",
    "客户手机号",
    "phone",
    "mobile",
    "tel",
    "telephone",
})
PHONE_HEADER_HINT_RE = re.compile(r"(?:手机|电话|phone|mobile|tel)", re.IGNORECASE)
NAME_HEADER_EXACT = frozenset({
    "客户姓名",
    "车主姓名",
    "用车人姓名",
    "姓名",
    "客户名称",
    "customer_name",
    "owner_name",
    "name",
})
STORE_CODE_HEADER_EXACT = frozenset({
    "门店编码",
    "店代码",
    "门店代码",
    "网点编码",
    "网点代码",
    "经销商编码",
    "经销商代码",
    "所属门店编码",
    "store_code",
    "dealer_code",
    "code",
})
STORE_CODE_HEADER_HINT_RE = re.compile(
    r"(?:门店编码|门店代码|店代码|网点编码|网点代码|经销商编码|store[_\s-]?code|dealer[_\s-]?code)",
    re.IGNORECASE,
)
STORE_NAME_HEADER_EXACT = frozenset({
    "门店名称",
    "门店简称",
    "门店全称",
    "店名",
    "网点名称",
    "经销商名称",
    "所属门店名称",
    "所属门店",
    "服务店",
    "门店",
    "store_name",
    "store",
    "dealer_name",
})
STORE_NAME_HEADER_HINT_RE = re.compile(
    r"(?:门店名称|门店简称|门店全称|网点名称|经销商名称|所属门店|store[_\s-]?name)",
    re.IGNORECASE,
)

DATE_HEADER_HINT_RE = re.compile(
    r"(?:时间|日期|到期|交车|交付|开票|结算|进厂|回访|下单|报名|预约|date|time)",
    re.IGNORECASE,
)
CODE_HEADER_HINT_RE = re.compile(r"(?:编码|代码|编号|序号|单号|订单号|工单号|vin|车牌|号|id)", re.IGNORECASE)
RECORD_KEY_HINT_RE = re.compile(
    r"(?:工单号|销售订单号|订单号|单据号|业务单号|任务编号|单号|流水号|order[_\s-]?no|bill[_\s-]?no)",
    re.IGNORECASE,
)
RELATION_HEADER_MARKERS = ("所属门店编码", "所属门店名称")
CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")

# 仅过滤银行卡/密码/密钥等高危凭据列；身份证号与手机号列保留并按统一规范强制脱敏
PII_HEADER_RE = re.compile(
    r"(?:银行卡|bank[_\s-]?card|密码|password|secret|token)",
    re.IGNORECASE,
)
ID_CARD_HEADER_RE = privacy.ID_CARD_HEADER_RE

BASE_FIELD_DEFS: tuple[dict[str, Any], ...] = (
    {"key": "series_name", "label": "车系名称", "group": "车辆档案", "type": "enum"},
    {"key": "data_type", "label": "数据类型", "group": "车辆档案", "type": "enum"},
    {"key": "model", "label": "车型名称", "group": "车辆档案", "type": "enum"},
    {"key": "aftersales_series", "label": "售后车系", "group": "车辆档案", "type": "enum"},
    {"key": "delivery_date", "label": "交付日期", "group": "车辆档案", "type": "date"},
    {"key": "plate", "label": "车牌号", "group": "车辆档案", "type": "text"},
    {"key": "vin", "label": "VIN", "group": "车辆档案", "type": "text"},
    {"key": "region", "label": "所属大区", "group": "门店与区域", "type": "enum"},
    {"key": "store_code", "label": "所属门店编码", "group": "门店与区域", "type": "enum"},
    {"key": "store_name", "label": "所属门店名称", "group": "门店与区域", "type": "text"},
    {"key": "delivery_store_code", "label": "交付门店编码", "group": "门店与区域", "type": "enum"},
    {"key": "delivery_store", "label": "交付门店名称", "group": "门店与区域", "type": "text"},
    {"key": "vip_level", "label": "VIP 等级", "group": "车主标签", "type": "enum"},
    {"key": "owner_type", "label": "车主类型", "group": "车主标签", "type": "enum"},
    {"key": "customer_type", "label": "客户性质", "group": "车主标签", "type": "enum"},
    {"key": "owner_id", "label": "客户编号", "group": "车主档案", "type": "text"},
    {"key": "customer_name", "label": "客户姓名", "group": "车主档案", "type": "text"},
)

PERSON_FIELD_DEFS: tuple[dict[str, Any], ...] = (
    {"key": "owner_id", "label": "客户编号", "group": "车主档案", "type": "text"},
    {"key": "customer_name", "label": "客户姓名", "group": "车主档案", "type": "text"},
    {"key": "phone", "label": "联系电话", "group": "车主档案", "type": "text"},
    {"key": "customer_type", "label": "客户性质", "group": "车主标签", "type": "enum"},
    {"key": "owner_type", "label": "车主类型", "group": "车主标签", "type": "enum"},
    {"key": "vip_level", "label": "VIP 等级", "group": "车主标签", "type": "enum"},
    {"key": "region", "label": "所属大区", "group": "门店与区域", "type": "enum"},
    {"key": "store_code", "label": "所属门店编码", "group": "门店与区域", "type": "enum"},
    {"key": "store_name", "label": "所属门店名称", "group": "门店与区域", "type": "text"},
    {"key": "series_name", "label": "车系名称", "group": "代表车辆", "type": "enum"},
    {"key": "aftersales_series", "label": "售后车系", "group": "代表车辆", "type": "enum"},
    {"key": "model", "label": "车型名称", "group": "代表车辆", "type": "enum"},
    {"key": "delivery_date", "label": "最近交付日期", "group": "代表车辆", "type": "date"},
    {"key": "plate", "label": "代表车牌号", "group": "代表车辆", "type": "text"},
    {"key": "vin", "label": "代表 VIN", "group": "代表车辆", "type": "text"},
)

STORE_FIELD_DEFS: tuple[dict[str, Any], ...] = (
    {"key": "store_code", "label": "门店编码", "group": "门店档案", "type": "text"},
    {"key": "store_name", "label": "门店名称", "group": "门店档案", "type": "text"},
    {"key": "full_name", "label": "门店全称", "group": "门店档案", "type": "text"},
    {"key": "store_type", "label": "门店类型", "group": "门店属性", "type": "enum"},
    {"key": "store_func", "label": "门店功能", "group": "门店属性", "type": "enum"},
    {"key": "status", "label": "营业状态", "group": "门店属性", "type": "enum"},
    {"key": "region", "label": "售后区域", "group": "区域与地理", "type": "enum"},
    {"key": "province", "label": "省份", "group": "区域与地理", "type": "enum"},
    {"key": "city", "label": "城市", "group": "区域与地理", "type": "enum"},
    {"key": "joined_at", "label": "入网时间", "group": "门店属性", "type": "date"},
    {"key": "supervisor_name", "label": "服务督导", "group": "服务团队", "type": "enum"},
    {"key": "tech_support", "label": "技术支援", "group": "服务团队", "type": "text"},
    {"key": "tech_director", "label": "技术大区", "group": "服务团队", "type": "enum"},
    {"key": "tech_region", "label": "技术援助区域", "group": "服务团队", "type": "enum"},
    {"key": "vehicle_count", "label": "归属车辆数", "group": "经营覆盖", "type": "number"},
    {"key": "owner_count", "label": "归属车主数", "group": "经营覆盖", "type": "number"},
    {"key": "vip_owner_count", "label": "VIP 车主数", "group": "经营覆盖", "type": "number"},
    {"key": "group_count", "label": "企微客户群数", "group": "经营覆盖", "type": "number"},
)

OWNER_TYPE_LABELS = {
    "personal": "个人单车",
    "multi_car": "复购多车(2-4台)",
    "fleet": "集团大客户(≥5台)",
    "test_drive": "试驾车账号",
    "unlinked": "待交车",
}

PERSON_FILTER_KEYS = (
    "region",
    "store_code",
    "customer_type",
    "owner_type",
    "vip_level",
    "in_group",
    "series",
    "role",
    "date_from",
    "date_to",
    "q",
)

VEHICLE_FILTER_KEYS = (
    "region",
    "store_code",
    "series",
    "model",
    "data_type",
    "vip_level",
    "delivered",
    "in_group",
    "date_from",
    "date_to",
    "q",
)

STORE_FILTER_KEYS = (
    "region",
    "store_type",
    "store_func",
    "province",
    "city",
    "supervisor_name",
    "tech_director",
    "tech_region",
    "status",
    "joined_from",
    "joined_to",
    "min_vehicles",
    "max_vehicles",
    "min_owners",
    "min_vip_owners",
    "min_groups",
    "q",
)


class CohortValidationError(ValueError):
    pass


class CohortNotFoundError(LookupError):
    pass


class CohortForbiddenError(PermissionError):
    pass


def _norm_region_key(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt:
        return ""
    if txt in ("华北", "华东", "华中", "华南", "西南", "西北", "东北"):
        return txt + "区"
    return txt


def _assert_records_in_regions(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
    allowed_regions: set[str] | None,
) -> None:
    if allowed_regions is None:
        return
    norm_allowed = {_norm_region_key(r) for r in allowed_regions if _norm_region_key(r)}
    if not norm_allowed:
        raise CohortForbiddenError("当前账号尚未绑定所辖售后区域，禁止维护区域分群")
    store_region_by_code = {
        str(r["code"]).strip().upper(): _norm_region_key(r["region"])
        for r in conn.execute("SELECT code, region FROM canonical_stores")
    }
    matched_in_scope = 0
    for rec in records:
        sc = str(rec.get("store_code") or rec.get("code") or "").strip().upper()
        reg = _norm_region_key(rec.get("region") or (store_region_by_code.get(sc, "") if sc else ""))
        if sc and sc in store_region_by_code and store_region_by_code[sc]:
            reg = store_region_by_code[sc]
        if reg:
            if reg not in norm_allowed:
                raise CohortForbiddenError(f"上传名单包含非本区域数据（{reg}），督导仅可维护本区域分群")
            matched_in_scope += 1
        elif sc:
            raise CohortForbiddenError(f"上传名单包含未归属本区域的门店（{sc}），督导仅可维护本区域分群")
    if matched_in_scope == 0:
        raise CohortForbiddenError("督导上传分群名单必须包含本区域门店或客户数据")


def normalize_entity_type(raw: Any, *, default: str = ENTITY_VEHICLE, strict: bool = False) -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    if val in ("person", "owner", "owners", "customer", "人"):
        return ENTITY_PERSON
    if val in ("vehicle", "vehicles", "car", "vin", "车"):
        return ENTITY_VEHICLE
    if val in ("store", "stores", "dealer", "门店"):
        return ENTITY_STORE
    if strict:
        raise CohortValidationError("实体类型仅支持 person（人）、vehicle（车）或 store（门店）")
    return default


def entity_meta(entity_type: str) -> dict[str, str]:
    et = normalize_entity_type(entity_type)
    return dict(ENTITY_META[et])


def _entity_profile_urls(owner_id: str, vin: str, *, host_header: str = "") -> tuple[str, str]:
    oid = str(owner_id or "").strip()
    clean_vin = str(vin or "").strip().upper()
    if not oid and not clean_vin:
        return "", ""
    try:
        from lanxin_auth.store_groups import owner_profile_url, vehicle_profile_url

        return (
            owner_profile_url(oid, host_header=host_header) if oid else "",
            vehicle_profile_url(clean_vin, host_header=host_header) if clean_vin else "",
        )
    except Exception:  # noqa: BLE001
        base = f"{config.public_base_url()}/segments"
        return (
            f"{base}/owners/{quote(oid, safe='')}" if oid else "",
            f"{base}/vehicles/{quote(clean_vin, safe='')}" if clean_vin else "",
        )


def is_pii_header(header: str) -> bool:
    return bool(PII_HEADER_RE.search(str(header or "").strip()))


def normalize_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()


def parse_portal_datetime(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    m = CN_DATE_RE.search(text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    head = text.split()[0][:10]
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(head, fmt).date()
        except ValueError:
            continue
    return None


def _format_cell_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:g}"
    return str(value).strip()


def _header_map(headers: list[Any]) -> dict[str, int]:
    idx: dict[str, int] = {}
    for i, raw in enumerate(headers):
        name = str(raw or "").strip()
        if name and name not in idx:
            idx[name] = i
    return idx


def _is_number_text(value: str) -> bool:
    cleaned = str(value or "").strip().replace(",", "")
    if not cleaned:
        return False
    if len(cleaned) > 1 and cleaned.startswith("0") and not cleaned.startswith("0."):
        return False
    try:
        float(cleaned)
        return True
    except ValueError:
        return False


def _infer_column_type(header: str, samples: list[str]) -> str:
    non_empty = [s for s in samples if s][:300]
    if not non_empty:
        return "date" if DATE_HEADER_HINT_RE.search(header) else "enum"
    date_hits = sum(1 for s in non_empty if parse_portal_datetime(s) is not None)
    if DATE_HEADER_HINT_RE.search(header) and date_hits >= max(1, int(len(non_empty) * 0.6)):
        return "date"
    if date_hits >= max(1, int(len(non_empty) * 0.85)):
        return "date"
    if not CODE_HEADER_HINT_RE.search(header) and not PHONE_HEADER_HINT_RE.search(header):
        num_hits = sum(1 for s in non_empty if _is_number_text(s))
        if num_hits >= max(1, int(len(non_empty) * 0.85)):
            return "number"
    return "enum"


def _detect_header_row(rows: list[list[Any]]) -> int:
    best_row = 1
    best_score = -1
    for i in range(min(5, len(rows))):
        cells = [str(c or "").strip() for c in rows[i]]
        non_empty = [c for c in cells if c]
        if not non_empty:
            continue
        unique_str = len(set(non_empty))
        has_key = any(
            c.lower() in VIN_HEADER_EXACT
            or bool(VIN_HEADER_HINT_RE.search(c))
            or c.lower() in PERSON_ID_HEADER_EXACT
            or bool(PERSON_ID_HEADER_HINT_RE.search(c))
            or c.lower() in PHONE_HEADER_EXACT
            or c.lower() in STORE_CODE_HEADER_EXACT
            or bool(STORE_CODE_HEADER_HINT_RE.search(c))
            or c.lower() in STORE_NAME_HEADER_EXACT
            or bool(STORE_NAME_HEADER_HINT_RE.search(c))
            for c in non_empty
        )
        score = unique_str + (20 if has_key else 0)
        if len(non_empty) <= 1:
            score -= 10
        if score > best_score:
            best_score = score
            best_row = i + 1
    return best_row


def _detect_vin_column(headers: list[str], data_rows: list[list[Any]], idx: dict[str, int]) -> str:
    for h in headers:
        if h.strip().lower() in VIN_HEADER_EXACT:
            return h
    for h in headers:
        if VIN_HEADER_HINT_RE.search(h):
            return h
    best_col = ""
    best_hits = 0
    for h in headers:
        ci = idx[h]
        hits = 0
        for row in data_rows[:80]:
            if ci >= len(row):
                continue
            val = str(row[ci] or "").strip().upper()
            if val and VIN_VALUE_RE.fullmatch(val):
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_col = h
    return best_col if best_hits >= 1 else ""


def _detect_person_id_column(
    headers: list[str],
    data_rows: list[list[Any]],
    idx: dict[str, int],
) -> tuple[str, str]:
    """识别人实体关联列，返回 (列名, 'owner_id'|'phone')。"""
    for h in headers:
        if h.strip().lower() in PERSON_ID_HEADER_EXACT:
            return h, "owner_id"
    for h in headers:
        if PERSON_ID_HEADER_HINT_RE.search(h):
            return h, "owner_id"
    for h in headers:
        if h.strip().lower() in PHONE_HEADER_EXACT:
            return h, "phone"
    for h in headers:
        if PHONE_HEADER_HINT_RE.search(h):
            return h, "phone"
    best_col = ""
    best_hits = 0
    for h in headers:
        ci = idx[h]
        hits = 0
        for row in data_rows[:80]:
            if ci >= len(row):
                continue
            val = _format_cell_value(row[ci])
            if val and owners.normalize_phone(val):
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_col = h
    if best_hits >= 1:
        return best_col, "phone"
    return "", "owner_id"


def _detect_store_id_column(
    headers: list[str],
    data_rows: list[list[Any]],
    idx: dict[str, int],
    *,
    resolver: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """识别门店实体关联列，返回 (列名, 'store_code'|'store_name')。"""
    for h in headers:
        if h.strip().lower() in STORE_CODE_HEADER_EXACT:
            return h, "store_code"
    for h in headers:
        if STORE_CODE_HEADER_HINT_RE.search(h):
            return h, "store_code"
    if resolver:
        active_codes = set((resolver.get("active") or {}).keys()) | set((resolver.get("map_by_code") or {}).keys())
        best_code_col = ""
        best_code_hits = 0
        for h in headers:
            ci = idx[h]
            hits = 0
            for row in data_rows[:80]:
                if ci >= len(row):
                    continue
                val = _format_cell_value(row[ci]).upper()
                if val and val in active_codes:
                    hits += 1
            if hits > best_code_hits:
                best_code_hits = hits
                best_code_col = h
        if best_code_hits >= 1:
            return best_code_col, "store_code"
    for h in headers:
        if h.strip().lower() in STORE_NAME_HEADER_EXACT:
            return h, "store_name"
    for h in headers:
        if STORE_NAME_HEADER_HINT_RE.search(h):
            return h, "store_name"
    if resolver:
        best_name_col = ""
        best_name_hits = 0
        for h in headers:
            ci = idx[h]
            hits = 0
            for row in data_rows[:80]:
                if ci >= len(row):
                    continue
                val = _format_cell_value(row[ci])
                if not val:
                    continue
                sc, _, _ = _resolve_store(resolver, store_name=val)
                if sc and sc in (resolver.get("active") or {}):
                    hits += 1
            if hits > best_name_hits:
                best_name_hits = hits
                best_name_col = h
        if best_name_hits >= 1:
            return best_name_col, "store_name"
    return "", "store_code"


def _pick_default_date_column(date_columns: list[str]) -> str:
    if not date_columns:
        return ""
    for kw in ("交付时间", "交付日期", "到期日期", "到期时间", "结算时间", "结算日期", "进厂时间", "开票日期"):
        for col in date_columns:
            if kw in col:
                return col
    return date_columns[0]


def _pick_record_key_column(columns: list[str], id_column: str) -> str:
    for col in columns:
        if col != id_column and RECORD_KEY_HINT_RE.search(col):
            return col
    return ""


def _generate_cohort_id(name: str) -> str:
    ascii_slug = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    ascii_slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_slug).strip("-").lower()[:28]
    suffix = uuid.uuid4().hex[:6]
    return f"cohort-{ascii_slug}-{suffix}" if ascii_slug else f"cohort-{suffix}"


def _series_cohort_id(series_name: str) -> str:
    raw = str(series_name or "").strip()
    ascii_part = re.sub(r"[^a-zA-Z0-9]+", "-", raw).strip("-").lower()[:20]
    if ascii_part and ascii_part == raw.lower().replace(" ", "-"):
        return f"{BUILTIN_SERIES_PREFIX}{ascii_part}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    return f"{BUILTIN_SERIES_PREFIX}{ascii_part}-{digest}" if ascii_part else f"{BUILTIN_SERIES_PREFIX}{digest}"


def _read_tabular_file(path: Path, *, sheet_name: str | None = None) -> tuple[list[str], str, list[list[Any]]]:
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".csv":
        raw = p.read_bytes()[:4096]
        encoding = "utf-8-sig"
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                raw.decode(enc)
                encoding = enc
                break
            except UnicodeDecodeError:
                continue
        with open(p, "r", encoding=encoding, errors="replace", newline="") as fh:
            rows = [list(r) for r in csv.reader(fh)]
        return ["CSV"], "CSV", rows

    wb = load_workbook(p, data_only=True)
    try:
        sheet_names = [str(ws.title) for ws in wb.worksheets]
        if not sheet_names:
            raise CohortValidationError("Excel 文件中没有工作表")
        chosen = None
        if sheet_name:
            for ws in wb.worksheets:
                if str(ws.title) == sheet_name:
                    chosen = ws
                    break
        if chosen is None:
            for ws in wb.worksheets:
                peek = list(ws.iter_rows(min_row=1, max_row=3, values_only=True))
                if any(any(str(c or "").strip() for c in r) for r in peek):
                    chosen = ws
                    break
            chosen = chosen or wb.active
        rows = [list(r) for r in chosen.iter_rows(values_only=True)]
        return sheet_names, str(chosen.title), rows
    finally:
        wb.close()


def parse_relation_xlsx(path: Path) -> tuple[dict[str, dict[str, str]], int]:
    """解析上传的「客户车辆关系（DMS 导出）」工作簿。"""
    wb = load_workbook(Path(path), data_only=True)
    try:
        ws = None
        for s in wb.worksheets:
            if str(s.title).startswith("客户车辆关系"):
                ws = s
                break
        ws = ws or wb.active
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    finally:
        wb.close()
    if not rows:
        raise CohortValidationError("客户车辆关系表为空")
    idx = _header_map(rows[0])
    if "VIN码" in idx or "交付时间" in idx:
        raise CohortValidationError("客户车辆关系表与名单表可能放反，请检查两份文件位置")
    missing = [h for h in ("VIN", "所属门店编码", "所属门店名称") if h not in idx]
    if missing:
        raise CohortValidationError("客户车辆关系表缺少必要列：" + "、".join(missing))

    def cell(r: list[Any], header: str) -> str:
        pos = idx.get(header)
        if pos is None or pos >= len(r):
            return ""
        return str(r[pos] or "").strip()

    records: dict[str, dict[str, str]] = {}
    duplicates = 0
    for r in rows[1:]:
        if not r or not any(str(c or "").strip() for c in r):
            continue
        vin = cell(r, "VIN").upper()
        if not vin:
            continue
        if vin in records:
            duplicates += 1
            continue
        records[vin] = {
            "vin": vin,
            "store_code": cell(r, "所属门店编码").upper(),
            "store_name": cell(r, "所属门店名称"),
            "delivery_store_code": cell(r, "交付门店编码").upper(),
            "delivery_store": cell(r, "交付门店名称"),
            "plate": owners.normalize_plate(cell(r, "车牌号")) or cell(r, "车牌号"),
            "series_name": cell(r, "车系名称") or cell(r, "售后车系"),
            "aftersales_series": cell(r, "售后车系"),
            "model": cell(r, "车型名称") or cell(r, "销售车型"),
            "data_type": cell(r, "数据类型"),
            "vip_level": cell(r, "VIP等级").upper(),
            "vip_attr": cell(r, "VIP属性"),
        }
    return records, duplicates


# -------------------- 门店解析与人/车底表索引加载 --------------------


def _load_store_resolver(conn: sqlite3.Connection) -> dict[str, Any]:
    active: dict[str, dict[str, str]] = {}
    by_name: dict[str, str] = {}
    by_norm: dict[str, str] = {}
    map_by_code: dict[str, str] = {}
    for r in conn.execute(
        "SELECT code, name, full_name, legacy_code, legacy_name, region FROM canonical_stores WHERE status='active'"
    ):
        code = str(r["code"]).strip().upper()
        name = str(r["name"]).strip()
        region = str(r["region"] or "").strip()
        active[code] = {"code": code, "name": name, "region": region}
        for nm_col in ("name", "full_name", "legacy_name"):
            nm = str(r[nm_col] or "").strip()
            if nm:
                by_name.setdefault(nm, code)
                by_norm.setdefault(engine.normalize_store_name(nm), code)
        lc = str(r["legacy_code"] or "").strip().upper()
        if lc and lc != code:
            map_by_code.setdefault(lc, code)

    map_by_name: dict[str, str] = {}
    for r in conn.execute(
        "SELECT raw_name, raw_code, target_code FROM store_mappings WHERE status='mapped' AND target_code IS NOT NULL"
    ):
        tc = str(r["target_code"] or "").strip().upper()
        if tc not in active:
            continue
        rc = str(r["raw_code"] or "").strip().upper()
        rn = str(r["raw_name"] or "").strip()
        if rc and rc not in map_by_code:
            map_by_code[rc] = tc
        if rn:
            map_by_name[rn] = tc
            map_by_name[engine.normalize_store_name(rn)] = tc

    return {
        "active": active,
        "by_name": by_name,
        "by_norm": by_norm,
        "map_by_code": map_by_code,
        "map_by_name": map_by_name,
    }


def _resolve_store(
    resolver: dict[str, Any],
    *,
    store_code: str = "",
    store_name: str = "",
    fallback_target_code: str = "",
) -> tuple[str, str, str]:
    active = resolver["active"]
    sc = str(store_code or "").strip().upper()
    sn = str(store_name or "").strip()
    ft = str(fallback_target_code or "").strip().upper()

    for cand in (sc, resolver["map_by_code"].get(sc, ""), ft):
        if cand and cand in active:
            st = active[cand]
            return st["code"], privacy.mask_sensitive_text(st["name"]), st["region"]
    if sn:
        norm = engine.normalize_store_name(sn)
        cand = (
            resolver["by_name"].get(sn)
            or resolver["by_norm"].get(norm)
            or resolver["map_by_name"].get(sn)
            or resolver["map_by_name"].get(norm)
        )
        if cand and cand in active:
            st = active[cand]
            return st["code"], privacy.mask_sensitive_text(st["name"]), st["region"]
    return sc, privacy.mask_sensitive_text(sn), ""


def _load_rep_vehicles_by_owner(
    conn: sqlite3.Connection,
    owner_ids: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """批量加载每位车主的最新代表车辆（优先非试驾客户车，按交付日期倒序）。"""
    out: dict[str, dict[str, str]] = {}
    if owner_ids is not None:
        uniq = sorted({str(o).strip() for o in owner_ids if str(o or "").strip()})
        if not uniq:
            return out
        for i in range(0, len(uniq), 400):
            chunk = uniq[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"""
                SELECT ov.owner_id, ov.is_non_customer, v.vin, v.plate, v.series,
                       v.aftersales_series, v.model, v.data_type, v.delivery_date,
                       v.delivery_store_code, v.delivery_store_name
                FROM owner_vehicles ov
                JOIN vehicle_attribution v ON v.vin = ov.vin
                WHERE ov.owner_id IN ({ph})
                ORDER BY ov.is_non_customer ASC, v.delivery_date DESC, v.vin ASC
                """,
                chunk,
            ):
                oid = str(r["owner_id"])
                if oid not in out:
                    ser = str(r["series"] or "")
                    out[oid] = {
                        "vin": str(r["vin"] or "").upper(),
                        "plate": str(r["plate"] or ""),
                        "series_name": ser,
                        "aftersales_series": str(r["aftersales_series"] or "") or ser,
                        "model": str(r["model"] or ""),
                        "data_type": str(r["data_type"] or ""),
                        "delivery_date": str(r["delivery_date"] or ""),
                        "delivery_store_code": str(r["delivery_store_code"] or "").upper(),
                        "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store_name"] or "")),
                    }
        # 兜底：若历史库无 owner_vehicles，则直查 vehicle_attribution
        missing = [o for o in uniq if o not in out]
        for i in range(0, len(missing), 200):
            chunk = missing[i:i + 200]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"""
                SELECT owner_id, user_id, vin, plate, series, aftersales_series, model,
                       data_type, delivery_date, delivery_store_code, delivery_store_name
                FROM vehicle_attribution
                WHERE owner_id IN ({ph}) OR user_id IN ({ph})
                ORDER BY CASE WHEN data_type IN ('试驾车', '质检') THEN 1 ELSE 0 END ASC, delivery_date DESC, vin ASC
                """,
                [*chunk, *chunk],
            ):
                ser = str(r["series"] or "")
                item = {
                    "vin": str(r["vin"] or "").upper(),
                    "plate": str(r["plate"] or ""),
                    "series_name": ser,
                    "aftersales_series": str(r["aftersales_series"] or "") or ser,
                    "model": str(r["model"] or ""),
                    "data_type": str(r["data_type"] or ""),
                    "delivery_date": str(r["delivery_date"] or ""),
                    "delivery_store_code": str(r["delivery_store_code"] or "").upper(),
                    "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store_name"] or "")),
                }
                for cand in (str(r["owner_id"] or ""), str(r["user_id"] or "")):
                    if cand and cand not in out:
                        out[cand] = item
        return out

    for r in conn.execute(
        """
        SELECT ov.owner_id, ov.is_non_customer, v.vin, v.plate, v.series,
               v.aftersales_series, v.model, v.data_type, v.delivery_date,
               v.delivery_store_code, v.delivery_store_name
        FROM owner_vehicles ov
        JOIN vehicle_attribution v ON v.vin = ov.vin
        ORDER BY ov.is_non_customer ASC, v.delivery_date DESC, v.vin ASC
        """
    ):
        oid = str(r["owner_id"])
        if oid not in out:
            ser = str(r["series"] or "")
            out[oid] = {
                "vin": str(r["vin"] or "").upper(),
                "plate": str(r["plate"] or ""),
                "series_name": ser,
                "aftersales_series": str(r["aftersales_series"] or "") or ser,
                "model": str(r["model"] or ""),
                "data_type": str(r["data_type"] or ""),
                "delivery_date": str(r["delivery_date"] or ""),
                "delivery_store_code": str(r["delivery_store_code"] or "").upper(),
                "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store_name"] or "")),
            }
    if not out:
        for r in conn.execute(
            """
            SELECT owner_id, user_id, vin, plate, series, aftersales_series, model,
                   data_type, delivery_date, delivery_store_code, delivery_store_name
            FROM vehicle_attribution
            ORDER BY CASE WHEN data_type IN ('试驾车', '质检') THEN 1 ELSE 0 END ASC, delivery_date DESC, vin ASC
            """
        ):
            ser = str(r["series"] or "")
            item = {
                "vin": str(r["vin"] or "").upper(),
                "plate": str(r["plate"] or ""),
                "series_name": ser,
                "aftersales_series": str(r["aftersales_series"] or "") or ser,
                "model": str(r["model"] or ""),
                "data_type": str(r["data_type"] or ""),
                "delivery_date": str(r["delivery_date"] or ""),
                "delivery_store_code": str(r["delivery_store_code"] or "").upper(),
                "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store_name"] or "")),
            }
            for cand in (str(r["owner_id"] or ""), str(r["user_id"] or "")):
                if cand and cand not in out:
                    out[cand] = item
    return out


def _load_db_owners(conn: sqlite3.Connection) -> dict[str, Any]:
    """加载人底表（owner_profiles）索引，支持按 owner_id 与手机号精确匹配。"""
    resolver = _load_store_resolver(conn)
    rep_veh = _load_rep_vehicles_by_owner(conn)
    by_id: dict[str, dict[str, Any]] = {}
    by_phone: dict[str, str] = {}
    by_phone_hash: dict[str, str] = {}

    for r in conn.execute(
        """
        SELECT owner_id, customer_name, name_masked, phone, phone_hash,
               customer_type, owner_type, vip_level, vip_attr, series_json,
               primary_store_code, primary_store_name, primary_region,
               vehicle_count, latest_delivery_date, linked_group_count
        FROM owner_profiles
        """
    ):
        oid = str(r["owner_id"] or "").strip()
        if not oid:
            continue
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(r["primary_store_code"] or ""),
            store_name=str(r["primary_store_name"] or ""),
        )
        reg = reg or str(r["primary_region"] or "")
        rv = rep_veh.get(oid) or {}
        try:
            series_list = json.loads(r["series_json"] or "[]")
        except ValueError:
            series_list = []
        ser = rv.get("series_name") or (str(series_list[0]) if series_list else "")
        as_ser = rv.get("aftersales_series") or ser
        phone = str(r["phone"] or "").strip()
        phash = str(r["phone_hash"] or "").strip()
        cname = str(r["customer_name"] or r["name_masked"] or "").strip()
        item = {
            "owner_id": oid,
            "customer_name": cname,
            "phone": phone,
            "customer_type": str(r["customer_type"] or "个人"),
            "owner_type": str(r["owner_type"] or ""),
            "vip_level": str(r["vip_level"] or ""),
            "vip_attr": str(r["vip_attr"] or ""),
            "store_code": sc,
            "store_name": sn,
            "region": reg,
            "vehicle_count": int(r["vehicle_count"] or 0),
            "in_group": int(r["linked_group_count"] or 0) > 0,
            "delivery_date": rv.get("delivery_date") or str(r["latest_delivery_date"] or ""),
            "vin": rv.get("vin", ""),
            "plate": rv.get("plate", ""),
            "series_name": ser,
            "aftersales_series": as_ser,
            "model": rv.get("model", ""),
            "data_type": rv.get("data_type", ""),
            "delivery_store_code": rv.get("delivery_store_code", ""),
            "delivery_store": rv.get("delivery_store", ""),
        }
        by_id[oid] = item
        norm_p = owners.normalize_phone(phone)
        if norm_p and norm_p not in by_phone:
            by_phone[norm_p] = oid
        if phash and phash not in by_phone_hash:
            by_phone_hash[phash] = oid

    return {
        "by_id": by_id,
        "by_phone": by_phone,
        "by_phone_hash": by_phone_hash,
    }


def _load_db_relations(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    resolver = _load_store_resolver(conn)
    owner_meta: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        """
        SELECT owner_id, customer_name, name_masked, phone, customer_type,
               owner_type, vip_level, vip_attr, linked_group_count
        FROM owner_profiles
        """
    ):
        owner_meta[str(r["owner_id"])] = {
            "customer_name": str(r["customer_name"] or r["name_masked"] or "").strip(),
            "phone": str(r["phone"] or "").strip(),
            "customer_type": str(r["customer_type"] or ""),
            "owner_type": str(r["owner_type"] or ""),
            "vip_level": str(r["vip_level"] or ""),
            "vip_attr": str(r["vip_attr"] or ""),
            "in_group": int(r["linked_group_count"] or 0) > 0,
        }

    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        """
        SELECT vin, plate, owner_id, user_id, owner_name, user_name,
               owner_phone, user_phone, aftersales_series, series, model,
               own_store_code, own_store_name, delivery_store_code, delivery_store_name,
               data_type, vip_level, vip_attr, delivery_date, target_code
        FROM vehicle_attribution
        """
    ):
        vin = str(r["vin"] or "").strip().upper()
        if not vin:
            continue
        oid = str(r["owner_id"] or "").strip()
        uid = str(r["user_id"] or "").strip()
        primary_oid = oid or uid
        om = owner_meta.get(primary_oid) or owner_meta.get(uid) or owner_meta.get(oid) or {}
        in_group = bool(
            (owner_meta.get(oid) or {}).get("in_group")
            or (owner_meta.get(uid) or {}).get("in_group")
        )
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(r["own_store_code"] or ""),
            store_name=str(r["own_store_name"] or ""),
            fallback_target_code=str(r["target_code"] or ""),
        )
        dsc, dsn, _ = _resolve_store(
            resolver,
            store_code=str(r["delivery_store_code"] or ""),
            store_name=str(r["delivery_store_name"] or ""),
        )
        ser = str(r["series"] or "")
        as_ser = str(r["aftersales_series"] or "") or ser
        cname = str(om.get("customer_name") or r["owner_name"] or r["user_name"] or "").strip()
        phone = str(om.get("phone") or r["owner_phone"] or r["user_phone"] or "").strip()
        out[vin] = {
            "vin": vin,
            "plate": str(r["plate"] or ""),
            "owner_id": primary_oid,
            "customer_name": cname,
            "phone": phone,
            "customer_type": str(om.get("customer_type") or ""),
            "series_name": ser,
            "aftersales_series": as_ser,
            "model": str(r["model"] or ""),
            "data_type": str(r["data_type"] or ""),
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "delivery_store_code": dsc,
            "delivery_store": privacy.mask_sensitive_text(dsn),
            "region": reg,
            "vip_level": str(r["vip_level"] or om.get("vip_level") or ""),
            "vip_attr": str(r["vip_attr"] or om.get("vip_attr") or ""),
            "delivery_date": str(r["delivery_date"] or ""),
            "owner_type": str(om.get("owner_type") or ""),
            "in_group": in_group,
        }
    return out


# -------------------- 实体交叉分析引擎 --------------------


def _counter_to_list(cnt: Counter[str], *, limit: int = 12, label_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for k, v in cnt.most_common(limit):
        if not k or v <= 0:
            continue
        item: dict[str, Any] = {"name": k, "count": int(v)}
        if label_map is not None:
            item["label"] = label_map.get(k, k)
        out.append(item)
    return out


def _summarize_custom_columns(
    records: list[dict[str, Any]],
    *,
    columns: list[str] | None = None,
    id_column: str = "",
    max_columns: int = 6,
    max_values: int = 6,
) -> list[dict[str, Any]]:
    col_counters: dict[str, Counter[str]] = {}
    col_non_empty: Counter[str] = Counter()
    col_order: list[str] = []
    seen_cols: set[str] = set()
    if columns:
        for c in columns:
            cs = str(c or "").strip()
            if cs and cs not in seen_cols and not is_pii_header(cs):
                seen_cols.add(cs)
                col_order.append(cs)
    for rec in records:
        cf = rec.get("custom_fields") or {}
        if not isinstance(cf, dict):
            continue
        for k, v in cf.items():
            ks = str(k or "").strip()
            if not ks or is_pii_header(ks):
                continue
            if ks not in seen_cols:
                seen_cols.add(ks)
                col_order.append(ks)
            vs = normalize_text(v)
            if vs:
                col_counters.setdefault(ks, Counter())[vs] += 1
                col_non_empty[ks] += 1

    id_col_low = str(id_column or "").strip().lower()
    out: list[dict[str, Any]] = []
    for col in col_order:
        low = col.lower()
        if (
            low == id_col_low
            or low in VIN_HEADER_EXACT
            or low in PERSON_ID_HEADER_EXACT
            or low in PHONE_HEADER_EXACT
            or low in NAME_HEADER_EXACT
            or low in STORE_CODE_HEADER_EXACT
            or low in STORE_NAME_HEADER_EXACT
            or bool(VIN_HEADER_HINT_RE.search(col))
            or bool(PERSON_ID_HEADER_HINT_RE.search(col))
            or bool(PHONE_HEADER_HINT_RE.search(col))
            or bool(STORE_CODE_HEADER_HINT_RE.search(col))
            or bool(STORE_NAME_HEADER_HINT_RE.search(col))
            or bool(ID_CARD_HEADER_RE.search(col))
            or bool(RECORD_KEY_HINT_RE.search(col))
        ):
            continue
        cnt = col_counters.get(col)
        if not cnt:
            continue
        non_empty = int(col_non_empty.get(col) or 0)
        distinct = len(cnt)
        # 跳过高基数流水/地址类列
        if non_empty >= 10 and distinct >= max(10, int(non_empty * 0.9)):
            continue
        out.append({
            "column": col,
            "distinct_count": distinct,
            "non_empty_count": non_empty,
            "top_values": [{"value": val, "count": int(c)} for val, c in cnt.most_common(max_values)],
        })
        if len(out) >= max_columns:
            break
    return out


def compute_cross_analysis(
    entity_type: str,
    records: list[dict[str, Any]],
    *,
    uploaded_total: int | None = None,
    matched_count: int | None = None,
    unmatched_count: int | None = None,
    columns: list[str] | None = None,
    id_column: str = "",
) -> dict[str, Any]:
    et = normalize_entity_type(entity_type)
    total = int(uploaded_total if uploaded_total is not None else len(records))
    if matched_count is None:
        matched = sum(1 for r in records if r.get("_base_matched", True))
    else:
        matched = int(matched_count)
    unmatched = int(unmatched_count if unmatched_count is not None else max(0, total - matched))
    match_rate = round(matched * 100.0 / total, 1) if total > 0 else 0.0

    region_cnt: Counter[str] = Counter()
    vip_cnt: Counter[str] = Counter()
    owner_type_cnt: Counter[str] = Counter()
    ctype_cnt: Counter[str] = Counter()
    series_cnt: Counter[str] = Counter()
    dtype_cnt: Counter[str] = Counter()
    store_type_cnt: Counter[str] = Counter()
    store_func_cnt: Counter[str] = Counter()
    in_group_count = 0
    linked_vehicles_total = 0
    linked_owner_ids: set[str] = set()
    total_vehicles = 0
    total_owners = 0
    total_vip_owners = 0
    total_groups = 0
    feishu_ready_count = 0

    for r in records:
        if r.get("_base_matched") is False:
            continue
        reg = str(r.get("region") or "").strip()
        if reg:
            region_cnt[reg] += 1
        if et == ENTITY_STORE:
            st_type = str(r.get("store_type") or "").strip() or "未标注"
            store_type_cnt[st_type] += 1
            st_func = str(r.get("store_func") or "").strip()
            if st_func:
                store_func_cnt[st_func] += 1
            total_vehicles += int(r.get("vehicle_count") or 0)
            total_owners += int(r.get("owner_count") or 0)
            total_vip_owners += int(r.get("vip_owner_count") or 0)
            gc = int(r.get("group_count") or 0)
            total_groups += gc
            if gc > 0:
                in_group_count += 1
            if r.get("feishu_ready"):
                feishu_ready_count += 1
            continue
        vip = str(r.get("vip_level") or "").strip().upper()
        if vip:
            vip_cnt[f"VIP {vip}"] += 1
        if r.get("in_group"):
            in_group_count += 1
        if et == ENTITY_PERSON:
            ot = str(r.get("owner_type") or "").strip()
            if ot:
                owner_type_cnt[ot] += 1
            ct = str(r.get("customer_type") or "").strip()
            if ct:
                ctype_cnt[ct] += 1
            vc = int(r.get("vehicle_count") or (1 if r.get("vin") else 0))
            linked_vehicles_total += vc
        else:
            ser = str(r.get("aftersales_series") or r.get("series_name") or r.get("series") or "").strip()
            if ser:
                series_cnt[ser] += 1
            dt = str(r.get("data_type") or "").strip()
            if dt:
                dtype_cnt[dt] += 1
            oid = str(r.get("owner_id") or "").strip()
            if oid:
                linked_owner_ids.add(oid)

    denom = matched if matched > 0 else total
    in_group_rate = round(in_group_count * 100.0 / denom, 1) if denom > 0 else 0.0
    ca: dict[str, Any] = {
        "entity_type": et,
        "entity_label": ENTITY_META[et]["entity_label"],
        "uploaded_total": total,
        "matched_count": matched,
        "unmatched_count": unmatched,
        "match_rate": match_rate,
        "by_region": _counter_to_list(region_cnt, limit=8),
        "by_vip": _counter_to_list(vip_cnt, limit=6),
        "in_group_count": in_group_count,
        "in_group_rate": in_group_rate,
        "custom_columns": _summarize_custom_columns(records, columns=columns, id_column=id_column),
    }
    if et == ENTITY_PERSON:
        ca["by_owner_type"] = _counter_to_list(owner_type_cnt, limit=6, label_map=OWNER_TYPE_LABELS)
        ca["by_customer_type"] = _counter_to_list(ctype_cnt, limit=4)
        ca["linked_vehicles_total"] = linked_vehicles_total
    elif et == ENTITY_STORE:
        ca["by_store_type"] = _counter_to_list(store_type_cnt, limit=6)
        ca["by_store_func"] = _counter_to_list(store_func_cnt, limit=8)
        ca["total_vehicles"] = total_vehicles
        ca["total_owners"] = total_owners
        ca["total_vip_owners"] = total_vip_owners
        ca["total_groups"] = total_groups
        ca["feishu_ready_count"] = feishu_ready_count
    else:
        ca["by_series"] = _counter_to_list(series_cnt, limit=8)
        ca["by_data_type"] = _counter_to_list(dtype_cnt, limit=6)
        ca["linked_owners_count"] = len(linked_owner_ids)
    return ca


def _person_sql_cross_analysis(conn: sqlite3.Connection, where: str, params: list[Any]) -> dict[str, Any]:
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt,
               SUM(CASE WHEN linked_group_count > 0 THEN 1 ELSE 0 END) AS in_grp,
               SUM(COALESCE(vehicle_count, 0)) AS veh_sum
        FROM owner_profiles
        WHERE {where}
        """,
        params,
    ).fetchone()
    total = int(row["cnt"] or 0)
    in_grp = int(row["in_grp"] or 0)
    veh_sum = int(row["veh_sum"] or 0)
    by_region = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT primary_region, COUNT(*) FROM owner_profiles WHERE {where} AND primary_region != '' GROUP BY primary_region ORDER BY 2 DESC LIMIT 8",
            params,
        )
    ]
    by_vip = [
        {"name": f"VIP {r[0]}", "count": int(r[1])}
        for r in conn.execute(
            f"SELECT vip_level, COUNT(*) FROM owner_profiles WHERE {where} AND vip_level != '' GROUP BY vip_level ORDER BY CASE vip_level WHEN 'S' THEN 1 WHEN 'A' THEN 2 WHEN 'B' THEN 3 ELSE 9 END",
            params,
        )
    ]
    by_owner_type = [
        {"name": str(r[0]), "label": OWNER_TYPE_LABELS.get(str(r[0]), str(r[0])), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT owner_type, COUNT(*) FROM owner_profiles WHERE {where} AND owner_type != '' GROUP BY owner_type ORDER BY 2 DESC LIMIT 6",
            params,
        )
    ]
    by_customer_type = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT COALESCE(NULLIF(customer_type, ''), '个人') AS ct, COUNT(*) FROM owner_profiles WHERE {where} GROUP BY ct ORDER BY 2 DESC LIMIT 4",
            params,
        )
    ]
    return {
        "entity_type": ENTITY_PERSON,
        "entity_label": "人",
        "uploaded_total": total,
        "matched_count": total,
        "unmatched_count": 0,
        "match_rate": 100.0 if total > 0 else 0.0,
        "by_region": by_region,
        "by_vip": by_vip,
        "in_group_count": in_grp,
        "in_group_rate": round(in_grp * 100.0 / total, 1) if total > 0 else 0.0,
        "by_owner_type": by_owner_type,
        "by_customer_type": by_customer_type,
        "linked_vehicles_total": veh_sum,
        "custom_columns": [],
    }


def _vehicle_sql_cross_analysis(conn: sqlite3.Connection, where: str, params: list[Any]) -> dict[str, Any]:
    from_sql = """
        FROM vehicle_attribution v
        LEFT JOIN canonical_stores s ON s.code = v.target_code
        LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
        LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
    """
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS cnt,
               SUM(CASE WHEN COALESCE(op_o.linked_group_count, 0) > 0 OR COALESCE(op_u.linked_group_count, 0) > 0 THEN 1 ELSE 0 END) AS in_grp,
               COUNT(DISTINCT NULLIF(COALESCE(NULLIF(v.owner_id, ''), v.user_id), '')) AS owner_cnt
        {from_sql}
        WHERE {where}
        """,
        params,
    ).fetchone()
    total = int(row["cnt"] or 0)
    in_grp = int(row["in_grp"] or 0)
    owner_cnt = int(row["owner_cnt"] or 0)
    by_region = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT s.region, COUNT(*) {from_sql} WHERE {where} AND ifnull(s.region, '') != '' GROUP BY s.region ORDER BY 2 DESC LIMIT 8",
            params,
        )
    ]
    by_vip = [
        {"name": f"VIP {r[0]}", "count": int(r[1])}
        for r in conn.execute(
            f"SELECT v.vip_level, COUNT(*) {from_sql} WHERE {where} AND v.vip_level != '' GROUP BY v.vip_level ORDER BY CASE v.vip_level WHEN 'S' THEN 1 WHEN 'A' THEN 2 WHEN 'B' THEN 3 ELSE 9 END",
            params,
        )
    ]
    by_series = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT COALESCE(NULLIF(v.aftersales_series, ''), v.series) AS ser, COUNT(*) {from_sql} WHERE {where} AND COALESCE(NULLIF(v.aftersales_series, ''), v.series) != '' GROUP BY ser ORDER BY 2 DESC LIMIT 8",
            params,
        )
    ]
    by_data_type = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            f"SELECT COALESCE(NULLIF(v.data_type, ''), '未标注') AS dt, COUNT(*) {from_sql} WHERE {where} GROUP BY dt ORDER BY 2 DESC LIMIT 6",
            params,
        )
    ]
    return {
        "entity_type": ENTITY_VEHICLE,
        "entity_label": "车",
        "uploaded_total": total,
        "matched_count": total,
        "unmatched_count": 0,
        "match_rate": 100.0 if total > 0 else 0.0,
        "by_region": by_region,
        "by_vip": by_vip,
        "in_group_count": in_grp,
        "in_group_rate": round(in_grp * 100.0 / total, 1) if total > 0 else 0.0,
        "by_series": by_series,
        "by_data_type": by_data_type,
        "linked_owners_count": owner_cnt,
        "custom_columns": [],
    }


def _stored_sql_quick_cross_analysis(conn: sqlite3.Connection, cohort_id: str, entity_type: str, stats: dict[str, Any]) -> dict[str, Any]:
    """当历史已落库分群 stats_json 尚未缓存 cross_analysis 时，使用单次聚合 SQL 快速生成摘要。"""
    existing = stats.get("cross_analysis")
    if isinstance(existing, dict) and existing.get("entity_type") == entity_type:
        return existing
    et = normalize_entity_type(entity_type)
    total = int(conn.execute("SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id = ?", (cohort_id,)).fetchone()[0])
    by_region = [
        {"name": str(r[0]), "count": int(r[1])}
        for r in conn.execute(
            "SELECT region, COUNT(*) FROM user_cohort_records WHERE cohort_id = ? AND region != '' GROUP BY region ORDER BY 2 DESC LIMIT 8",
            (cohort_id,),
        )
    ]
    matched = int(stats.get("matched_relations") or total)
    uploaded_total = int(stats.get("total_rows") or total)
    if uploaded_total < matched:
        uploaded_total = max(total, matched)
    unmatched = max(0, uploaded_total - matched)
    ca: dict[str, Any] = {
        "entity_type": et,
        "entity_label": ENTITY_META[et]["entity_label"],
        "uploaded_total": uploaded_total,
        "matched_count": matched,
        "unmatched_count": unmatched,
        "match_rate": round(matched * 100.0 / uploaded_total, 1) if uploaded_total > 0 else 0.0,
        "by_region": by_region,
        "by_vip": [],
        "in_group_count": 0,
        "in_group_rate": 0.0,
        "custom_columns": [],
    }
    if et == ENTITY_PERSON:
        ca["by_owner_type"] = []
        ca["by_customer_type"] = []
        ca["linked_vehicles_total"] = 0
    else:
        ca["by_series"] = [
            {"name": str(r[0]), "count": int(r[1])}
            for r in conn.execute(
                "SELECT COALESCE(NULLIF(aftersales_series, ''), series_name) AS ser, COUNT(*) FROM user_cohort_records WHERE cohort_id = ? AND COALESCE(NULLIF(aftersales_series, ''), series_name) != '' GROUP BY ser ORDER BY 2 DESC LIMIT 8",
                (cohort_id,),
            )
        ]
        ca["by_data_type"] = [
            {"name": str(r[0]), "count": int(r[1])}
            for r in conn.execute(
                "SELECT COALESCE(NULLIF(data_type, ''), '未标注') AS dt, COUNT(*) FROM user_cohort_records WHERE cohort_id = ? GROUP BY dt ORDER BY 2 DESC LIMIT 6",
                (cohort_id,),
            )
        ]
        ca["linked_owners_count"] = int(
            conn.execute(
                "SELECT COUNT(DISTINCT owner_id) FROM user_cohort_records WHERE cohort_id = ? AND owner_id != ''",
                (cohort_id,),
            ).fetchone()[0]
        )
    return ca


# -------------------- 底表动态筛选（cohort_mode = 'filter'） --------------------


def normalize_filter_rules(entity_type: str, raw_filters: dict[str, Any] | None) -> dict[str, str]:
    et = normalize_entity_type(entity_type, strict=True)
    if et == ENTITY_PERSON:
        allowed = PERSON_FILTER_KEYS
    elif et == ENTITY_STORE:
        allowed = STORE_FILTER_KEYS
    else:
        allowed = VEHICLE_FILTER_KEYS
    src = raw_filters if isinstance(raw_filters, dict) else {}
    out: dict[str, str] = {}
    for k in allowed:
        raw = src.get(k)
        if raw is None:
            continue
        val = str(raw).strip()
        if not val:
            continue
        if k in ("in_group", "delivered"):
            low = val.lower()
            if low in ("all", "any"):
                continue
            if low in ("1", "true", "yes", "on"):
                val = "1"
            elif low in ("0", "false", "no"):
                val = "0"
            else:
                continue
        elif k in ("date_from", "date_to", "joined_from", "joined_to"):
            pd = parse_portal_datetime(val)
            if pd is None:
                continue
            val = pd.isoformat()
        elif k == "status" and et == ENTITY_STORE:
            low = val.lower()
            if low not in ("active", "retired", "all"):
                continue
            val = low
        elif k in ("min_vehicles", "max_vehicles", "min_owners", "min_vip_owners", "min_groups"):
            try:
                iv = int(val)
                if iv < 0:
                    continue
                val = str(iv)
            except ValueError:
                continue
        out[k] = val
    return out


def _format_store_cohort_record(
    st: dict[str, Any],
    *,
    cohort_id: str,
    custom_fields: dict[str, str] | None = None,
    host_header: str = "",
    base_matched: bool = True,
) -> dict[str, Any]:
    code = str(st.get("code") or st.get("store_code") or "").strip().upper()
    name = privacy.mask_sensitive_text(str(st.get("name") or st.get("store_name") or "").strip())
    store_url = ops.store_profile_url(code, system="groups", host_header=host_header) if code else ""
    cross_links = ops.build_store_cross_links(code, current_system="groups", host_header=host_header) if code else []
    rec: dict[str, Any] = {
        "entity_type": ENTITY_STORE,
        "record_key": str(st.get("record_key") or code or name),
        "cohort_id": cohort_id,
        "dataset_id": cohort_id,
        "code": code,
        "store_code": code,
        "name": name,
        "store_name": name,
        "store": name,
        "full_name": privacy.mask_sensitive_text(str(st.get("full_name") or "").strip()),
        "legacy_code": str(st.get("legacy_code") or "").strip().upper(),
        "legacy_name": privacy.mask_sensitive_text(str(st.get("legacy_name") or "").strip()),
        "status": str(st.get("status") or ("active" if base_matched else "")).strip(),
        "region": str(st.get("region") or "").strip(),
        "province": str(st.get("province") or "").strip(),
        "city": str(st.get("city") or "").strip(),
        "district": str(st.get("district") or "").strip(),
        "address": privacy.mask_sensitive_text(str(st.get("address") or "").strip()),
        "email": privacy.mask_sensitive_text(str(st.get("email") or "").strip()),
        "store_type": str(st.get("store_type") or "").strip(),
        "store_func": str(st.get("store_func") or "").strip(),
        "joined_at": str(st.get("joined_at") or "").strip(),
        "delivery_date": str(st.get("joined_at") or "").strip(),
        "supervisor_name": privacy.mask_sensitive_text(str(st.get("supervisor_name") or "").strip()),
        "service_managers": list(st.get("service_managers") or []),
        "service_manager_names": list(st.get("service_managers") or []),
        "feishu_ready": bool(st.get("feishu_ready")),
        "tech_support": privacy.mask_sensitive_text(str(st.get("tech_support") or "").strip()),
        "tech_director": privacy.mask_sensitive_text(str(st.get("tech_director") or "").strip()),
        "tech_region": str(st.get("tech_region") or "").strip(),
        "note": privacy.mask_sensitive_text(str(st.get("note") or "").strip()),
        "retired_at": str(st.get("retired_at") or "").strip(),
        "retired_reason": privacy.mask_sensitive_text(str(st.get("retired_reason") or "").strip()),
        "vehicle_count": int(st.get("vehicle_count") or 0),
        "delivered_vehicle_count": int(st.get("delivered_vehicle_count") or 0),
        "owner_count": int(st.get("owner_count") or 0),
        "vip_owner_count": int(st.get("vip_owner_count") or 0),
        "group_count": int(st.get("group_count") or 0),
        "robot_group_count": int(st.get("robot_group_count") or 0),
        "aliases": list(st.get("aliases") or []),
        "segments": list(st.get("segments") or []),
        "custom_fields": dict(custom_fields or {}),
        "store_url": store_url,
        "cross_links": cross_links,
        "_base_matched": base_matched,
    }
    return rec


def _query_store_records(
    conn: sqlite3.Connection,
    filters: dict[str, str] | None = None,
    *,
    cohort_id: str,
    store_codes_allow: set[str] | None = None,
    limit: int = 0,
    offset: int = 0,
    host_header: str = "",
) -> list[dict[str, Any]]:
    f = filters or {}
    status_val = f.get("status", "active") or "active"
    raw_stores = ops.list_stores(
        conn,
        region=f.get("region", ""),
        store_type=f.get("store_type", ""),
        store_func=f.get("store_func", ""),
        supervisor_name=f.get("supervisor_name", ""),
        tech_region=f.get("tech_region", ""),
        province=f.get("province", ""),
        city=f.get("city", ""),
        q=f.get("q", ""),
        status=status_val,
    )
    out: list[dict[str, Any]] = []
    td_filter = str(f.get("tech_director") or "").strip()
    jf = str(f.get("joined_from") or "").strip()
    jt = str(f.get("joined_to") or "").strip()
    min_v = int(f["min_vehicles"]) if f.get("min_vehicles") else None
    max_v = int(f["max_vehicles"]) if f.get("max_vehicles") else None
    min_o = int(f["min_owners"]) if f.get("min_owners") else None
    min_vip = int(f["min_vip_owners"]) if f.get("min_vip_owners") else None
    min_g = int(f["min_groups"]) if f.get("min_groups") else None

    for st in raw_stores:
        code = str(st["code"]).upper()
        if store_codes_allow is not None and code not in store_codes_allow:
            continue
        if td_filter and str(st.get("tech_director") or "").strip() != td_filter:
            continue
        ja = str(st.get("joined_at") or "").strip()[:10]
        if jf and (not ja or ja < jf):
            continue
        if jt and (not ja or ja > jt):
            continue
        vc = int(st.get("vehicle_count") or 0)
        oc = int(st.get("owner_count") or 0)
        voc = int(st.get("vip_owner_count") or 0)
        gc = int(st.get("group_count") or 0)
        if min_v is not None and vc < min_v:
            continue
        if max_v is not None and vc > max_v:
            continue
        if min_o is not None and oc < min_o:
            continue
        if min_vip is not None and voc < min_vip:
            continue
        if min_g is not None and gc < min_g:
            continue
        out.append(_format_store_cohort_record(st, cohort_id=cohort_id, host_header=host_header, base_matched=True))

    if limit > 0:
        return out[max(0, int(offset)): max(0, int(offset)) + int(limit)]
    return out[max(0, int(offset)):] if offset > 0 else out


def resolve_store_cohort_codes(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    cohort_row: dict[str, Any] | None = None,
) -> list[str]:
    """解析任意门店实体分群当前命中的标准门店编码列表（供 segments 导出与全平台下拉框消费）。"""
    cid = str(cohort_id or "").strip()
    if cid == BASE_STORE_ID:
        return [str(r["code"]) for r in conn.execute("SELECT code FROM canonical_stores WHERE status='active' ORDER BY region, seq, code")]
    is_sys_seg = conn.execute(
        "SELECT 1 FROM segments WHERE slug = ? AND is_system = 1",
        (cid,),
    ).fetchone()
    if is_sys_seg is not None:
        return [
            str(r["store_code"])
            for r in conn.execute(
                """
                SELECT ss.store_code FROM segment_stores ss
                JOIN canonical_stores s ON s.code = ss.store_code
                WHERE ss.segment_slug = ? AND s.status = 'active'
                ORDER BY s.region, s.seq, s.code
                """,
                (cid,),
            )
        ]
    row = cohort_row
    if row is None:
        r = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
        row = dict(r) if r is not None else None
    if row is None:
        return [
            str(r["store_code"])
            for r in conn.execute(
                """
                SELECT ss.store_code FROM segment_stores ss
                JOIN canonical_stores s ON s.code = ss.store_code
                WHERE ss.segment_slug = ? AND s.status = 'active'
                ORDER BY s.region, s.seq, s.code
                """,
                (cid,),
            )
        ]
    mode = str(row.get("cohort_mode") or "upload").strip()
    if mode == "filter":
        try:
            fr = normalize_filter_rules(ENTITY_STORE, json.loads(row.get("filter_rules_json") or "{}"))
        except (ValueError, CohortValidationError):
            fr = {}
        recs = _query_store_records(conn, fr, cohort_id=cid)
        return [r["store_code"] for r in recs if r.get("store_code")]
    if mode == "manual":
        seg_codes = [
            str(r["store_code"])
            for r in conn.execute(
                """
                SELECT ss.store_code FROM segment_stores ss
                JOIN canonical_stores s ON s.code = ss.store_code
                WHERE ss.segment_slug = ? AND s.status = 'active'
                ORDER BY s.region, s.seq, s.code
                """,
                (cid,),
            )
        ]
        if seg_codes:
            return seg_codes
    return [
        str(r["store_code"])
        for r in conn.execute(
            "SELECT DISTINCT store_code FROM user_cohort_records WHERE cohort_id = ? AND store_code != '' ORDER BY store_code",
            (cid,),
        )
    ]


def _person_filter_where_sql(filters: dict[str, str]) -> tuple[str, list[Any]]:
    where, params = ops._owner_filter_where(
        owner_type=filters.get("owner_type", ""),
        customer_type=filters.get("customer_type", ""),
        role=filters.get("role", ""),
        vip_level=filters.get("vip_level", ""),
        region=filters.get("region", ""),
        store_code=filters.get("store_code", ""),
        series=filters.get("series", ""),
        in_group=filters.get("in_group", "all") or "all",
        q=filters.get("q", ""),
    )
    clauses = [where]
    if filters.get("date_from"):
        clauses.append("latest_delivery_date != '' AND latest_delivery_date >= ?")
        params.append(filters["date_from"])
    if filters.get("date_to"):
        clauses.append("latest_delivery_date != '' AND latest_delivery_date <= ?")
        params.append(filters["date_to"])
    return " AND ".join(clauses), params


def _vehicle_filter_where_sql(filters: dict[str, str]) -> tuple[str, list[Any]]:
    return ops._vehicle_filter_where(
        region=filters.get("region", ""),
        store_code=filters.get("store_code", ""),
        series=filters.get("series", ""),
        model=filters.get("model", ""),
        data_type=filters.get("data_type", ""),
        vip_level=filters.get("vip_level", ""),
        delivered=filters.get("delivered", ""),
        in_group=filters.get("in_group", "all") or "all",
        date_from=filters.get("date_from", ""),
        date_to=filters.get("date_to", ""),
        q=filters.get("q", ""),
    )


def _query_person_records_sql(
    conn: sqlite3.Connection,
    where: str,
    params: list[Any],
    *,
    cohort_id: str,
    limit: int = 0,
    offset: int = 0,
    host_header: str = "",
) -> list[dict[str, Any]]:
    resolver = _load_store_resolver(conn)
    sql = f"""
        SELECT owner_id, customer_name, name_masked, phone,
               customer_type, owner_type, vip_level, vip_attr, series_json,
               primary_store_code, primary_store_name, primary_region,
               vehicle_count, latest_delivery_date, linked_group_count
        FROM owner_profiles
        WHERE {where}
        ORDER BY latest_delivery_date DESC, vehicle_count DESC, owner_id ASC
    """
    q_params = list(params)
    if limit > 0:
        sql += " LIMIT ? OFFSET ?"
        q_params.extend([int(limit), max(0, int(offset))])
    rows = conn.execute(sql, q_params).fetchall()
    oids = [str(r["owner_id"]) for r in rows]
    rep_veh = _load_rep_vehicles_by_owner(conn, oids if limit > 0 else None)

    out: list[dict[str, Any]] = []
    for r in rows:
        oid = str(r["owner_id"] or "").strip()
        rv = rep_veh.get(oid) or {}
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(r["primary_store_code"] or ""),
            store_name=str(r["primary_store_name"] or ""),
        )
        reg = reg or str(r["primary_region"] or "")
        try:
            series_list = json.loads(r["series_json"] or "[]")
        except ValueError:
            series_list = []
        ser = rv.get("series_name") or (str(series_list[0]) if series_list else "")
        as_ser = rv.get("aftersales_series") or ser
        vin = rv.get("vin", "")
        dt = rv.get("data_type", "")
        owner_url, vehicle_url = _entity_profile_urls(oid, vin, host_header=host_header)
        out.append({
            "entity_type": ENTITY_PERSON,
            "record_key": oid,
            "cohort_id": cohort_id,
            "dataset_id": cohort_id,
            "owner_id": oid,
            "customer_name": privacy.mask_sensitive_text(str(r["customer_name"] or r["name_masked"] or "").strip()),
            "phone": privacy.mask_phone(r["phone"] or ""),
            "vin": vin,
            "plate": rv.get("plate", ""),
            "delivery_date": rv.get("delivery_date") or str(r["latest_delivery_date"] or ""),
            "series": ser,
            "series_name": ser,
            "aftersales_series": as_ser,
            "model": rv.get("model", ""),
            "data_type": dt,
            "vehicle_type": dt,
            "is_test_drive": dt in owners.NON_CUSTOMER_DATA_TYPES,
            "vip_level": str(r["vip_level"] or ""),
            "vip_attr": privacy.mask_sensitive_text(str(r["vip_attr"] or "")),
            "owner_type": str(r["owner_type"] or ""),
            "customer_type": str(r["customer_type"] or "个人"),
            "vehicle_count": int(r["vehicle_count"] or 0),
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "store": privacy.mask_sensitive_text(sn),
            "delivery_store_code": rv.get("delivery_store_code", ""),
            "delivery_store": privacy.mask_sensitive_text(rv.get("delivery_store", "")),
            "region": reg,
            "in_group": int(r["linked_group_count"] or 0) > 0,
            "custom_fields": {},
            "owner_url": owner_url,
            "vehicle_url": vehicle_url,
        })
    return out


def _query_vehicle_records_sql(
    conn: sqlite3.Connection,
    where: str,
    params: list[Any],
    *,
    cohort_id: str,
    limit: int = 0,
    offset: int = 0,
    host_header: str = "",
) -> list[dict[str, Any]]:
    resolver = _load_store_resolver(conn)
    deliv_dates = {
        str(r["vin"]): str(r["delivery_date"] or "")
        for r in conn.execute(
            "SELECT vin, delivery_date FROM user_cohort_records WHERE cohort_id = ? AND delivery_date != ''",
            (DEFAULT_COHORT_ID,),
        )
    }
    sql = f"""
        SELECT v.vin, v.plate, v.owner_id, v.user_id, v.owner_name, v.user_name,
               v.owner_phone, v.user_phone, v.aftersales_series, v.series, v.model,
               v.own_store_code, v.own_store_name, v.delivery_store_code, v.delivery_store_name,
               v.data_type, v.vip_level, v.vip_attr, v.delivery_date, v.target_code,
               ifnull(op_o.customer_name, '') AS op_o_name,
               ifnull(op_o.phone, '') AS op_o_phone,
               ifnull(op_o.customer_type, '') AS op_o_ctype,
               ifnull(op_o.owner_type, '') AS op_o_otype,
               ifnull(op_o.vip_level, '') AS op_o_vip,
               ifnull(op_o.vip_attr, '') AS op_o_vip_attr,
               ifnull(op_o.linked_group_count, 0) AS op_o_grp,
               ifnull(op_u.customer_name, '') AS op_u_name,
               ifnull(op_u.phone, '') AS op_u_phone,
               ifnull(op_u.customer_type, '') AS op_u_ctype,
               ifnull(op_u.owner_type, '') AS op_u_otype,
               ifnull(op_u.vip_level, '') AS op_u_vip,
               ifnull(op_u.vip_attr, '') AS op_u_vip_attr,
               ifnull(op_u.linked_group_count, 0) AS op_u_grp
        FROM vehicle_attribution v
        LEFT JOIN canonical_stores s ON s.code = v.target_code
        LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
        LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
        WHERE {where}
        ORDER BY v.delivery_date DESC, v.vin ASC
    """
    q_params = list(params)
    if limit > 0:
        sql += " LIMIT ? OFFSET ?"
        q_params.extend([int(limit), max(0, int(offset))])

    out: list[dict[str, Any]] = []
    for r in conn.execute(sql, q_params):
        vin = str(r["vin"] or "").strip().upper()
        oid = str(r["owner_id"] or "").strip()
        uid = str(r["user_id"] or "").strip()
        primary_oid = oid or uid
        cname = str(r["op_o_name"] or r["owner_name"] or r["op_u_name"] or r["user_name"] or "").strip()
        phone = str(r["op_o_phone"] or r["owner_phone"] or r["op_u_phone"] or r["user_phone"] or "").strip()
        ctype = str(r["op_o_ctype"] or r["op_u_ctype"] or "").strip()
        otype = str(r["op_o_otype"] or r["op_u_otype"] or "").strip()
        in_grp = bool(int(r["op_o_grp"] or 0) > 0 or int(r["op_u_grp"] or 0) > 0)
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(r["own_store_code"] or ""),
            store_name=str(r["own_store_name"] or ""),
            fallback_target_code=str(r["target_code"] or ""),
        )
        dsc, dsn, _ = _resolve_store(
            resolver,
            store_code=str(r["delivery_store_code"] or ""),
            store_name=str(r["delivery_store_name"] or ""),
        )
        dt = str(r["data_type"] or "").strip()
        ser = str(r["series"] or "")
        as_ser = str(r["aftersales_series"] or "") or ser
        owner_url, vehicle_url = _entity_profile_urls(primary_oid, vin, host_header=host_header)
        out.append({
            "entity_type": ENTITY_VEHICLE,
            "record_key": vin,
            "cohort_id": cohort_id,
            "dataset_id": cohort_id,
            "owner_id": primary_oid,
            "customer_name": privacy.mask_sensitive_text(cname),
            "phone": privacy.mask_phone(phone),
            "vin": vin,
            "plate": str(r["plate"] or ""),
            "delivery_date": str(r["delivery_date"] or "") or deliv_dates.get(vin, ""),
            "series": ser,
            "series_name": ser,
            "aftersales_series": as_ser,
            "model": str(r["model"] or ""),
            "data_type": dt,
            "vehicle_type": dt,
            "is_test_drive": dt in owners.NON_CUSTOMER_DATA_TYPES,
            "vip_level": str(r["vip_level"] or r["op_o_vip"] or r["op_u_vip"] or ""),
            "vip_attr": privacy.mask_sensitive_text(str(r["vip_attr"] or r["op_o_vip_attr"] or r["op_u_vip_attr"] or "")),
            "owner_type": otype,
            "customer_type": ctype,
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "store": privacy.mask_sensitive_text(sn),
            "delivery_store_code": dsc,
            "delivery_store": privacy.mask_sensitive_text(dsn),
            "region": reg,
            "in_group": in_grp,
            "custom_fields": {},
            "owner_url": owner_url,
            "vehicle_url": vehicle_url,
        })
    return out


def preview_base_filter(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    filters: dict[str, Any] | None = None,
    sample_limit: int = 8,
    host_header: str = "",
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    et = normalize_entity_type(entity_type, strict=True)
    clean_filters = normalize_filter_rules(et, filters)
    lim = max(1, min(20, int(sample_limit)))
    if et == ENTITY_PERSON:
        where, params = _person_filter_where_sql(clean_filters)
        ca = _person_sql_cross_analysis(conn, where, params)
        samples = _query_person_records_sql(
            conn, where, params, cohort_id=BASE_PERSON_ID, limit=lim, host_header=host_header
        )
    elif et == ENTITY_STORE:
        all_recs = _query_store_records(conn, clean_filters, cohort_id=BASE_STORE_ID, host_header=host_header)
        ca = compute_cross_analysis(ENTITY_STORE, all_recs)
        samples = _strip_internal_record_flags(all_recs[:lim])
    else:
        where, params = _vehicle_filter_where_sql(clean_filters)
        ca = _vehicle_sql_cross_analysis(conn, where, params)
        samples = _query_vehicle_records_sql(
            conn, where, params, cohort_id=BASE_VEHICLE_ID, limit=lim, host_header=host_header
        )
    return {
        **entity_meta(et),
        "filters": clean_filters,
        "record_count": ca["matched_count"],
        "cross_analysis": ca,
        "sample_records": samples,
    }


def create_cohort_from_base_filter(
    conn: sqlite3.Connection,
    *,
    name: str,
    description: str = "",
    entity_type: str,
    filters: dict[str, Any] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
    owner_regions: list[str] | None = None,
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    clean_name = str(name or "").strip()[:80]
    if not clean_name:
        raise CohortValidationError("请填写用户分群名称")
    et = normalize_entity_type(entity_type, strict=True)
    clean_filters = normalize_filter_rules(et, filters)
    if et == ENTITY_PERSON:
        where, params = _person_filter_where_sql(clean_filters)
        ca = _person_sql_cross_analysis(conn, where, params)
    elif et == ENTITY_STORE:
        all_recs = _query_store_records(conn, clean_filters, cohort_id=BASE_STORE_ID)
        ca = compute_cross_analysis(ENTITY_STORE, all_recs)
    else:
        where, params = _vehicle_filter_where_sql(clean_filters)
        ca = _vehicle_sql_cross_analysis(conn, where, params)

    now = config.now_beijing()
    cid = _generate_cohort_id(clean_name)
    while conn.execute("SELECT 1 FROM user_cohorts WHERE id = ?", (cid,)).fetchone():
        cid = _generate_cohort_id(clean_name)

    em = entity_meta(et)
    stats = {"cross_analysis": ca, "filters": clean_filters}
    tpl: dict[str, Any] = {
        "entity_type": et,
        "cohort_mode": "filter",
        "id_column": em["id_label"],
        "columns": [],
    }
    if owner_regions:
        tpl["owner_regions"] = sorted({_norm_region_key(r) for r in owner_regions if _norm_region_key(r)})
    with conn:
        conn.execute(
            """
            INSERT INTO user_cohorts(
                id, name, kind, description, is_default, entity_type, cohort_mode,
                filter_rules_json, template_json, source_name, relation_source,
                stats_json, record_count, created_at, updated_at, created_by, updated_by
            ) VALUES (?, ?, 'custom', ?, 0, ?, 'filter', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                clean_name,
                str(description or "").strip()[:240],
                et,
                json.dumps(clean_filters, ensure_ascii=False),
                json.dumps(tpl, ensure_ascii=False),
                f"{em['base_name']}筛选",
                em["base_name"],
                json.dumps(stats, ensure_ascii=False),
                int(ca["matched_count"]),
                now,
                now,
                actor,
                actor,
            ),
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="create_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"基于{em['base_name']}筛选新建分群「{clean_name}」，当前命中 {ca['matched_count']} 条",
            diff={"name": clean_name, "entity_type": et, "cohort_mode": "filter", "filters": clean_filters, "record_count": ca["matched_count"]},
            ts=now,
        )
    return {"cohort": get_cohort_detail(conn, cid), "cross_analysis": ca}


def create_manual_store_cohort(
    conn: sqlite3.Connection,
    *,
    name: str,
    description: str = "",
    color: str = "blue",
    store_codes: list[str] | None = None,
    slug: str = "",
    actor: str = "admin",
    actor_role: str = "admin",
    owner_regions: list[str] | None = None,
) -> dict[str, Any]:
    """手动勾选门店创建门店分群（与 segments 表保持 100% 双向兼容同步）。"""
    ensure_cohorts_ready(conn)
    clean_name = str(name or "").strip()[:60]
    if not clean_name:
        raise CohortValidationError("请填写门店分群名称")
    s = str(slug or "").strip().lower()
    if not s:
        s = f"seg-{uuid.uuid4().hex[:8]}"
    try:
        ops.create_segment(
            conn,
            slug=s,
            name=clean_name,
            description=description,
            color=color,
            store_codes=store_codes or [],
            actor=actor,
            actor_role=actor_role,
            owner_regions=owner_regions,
        )
    except ops.ValidationError as exc:
        raise CohortValidationError(str(exc)) from exc
    return {"cohort": get_cohort_detail(conn, s)}


def update_manual_store_cohort(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    color: str | None = None,
    store_codes: list[str] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    """更新手动勾选门店分群（同步更新 segments 与 user_cohorts）。"""
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or "").strip()
    seg_row = conn.execute("SELECT slug FROM segments WHERE slug = ?", (cid,)).fetchone()
    if seg_row is not None:
        try:
            ops.update_segment(
                conn,
                slug=cid,
                name=name,
                description=description,
                color=color,
                store_codes=store_codes,
                actor=actor,
                actor_role=actor_role,
            )
        except ops.NotFoundError as exc:
            raise CohortNotFoundError(str(exc)) from exc
        except ops.ValidationError as exc:
            raise CohortValidationError(str(exc)) from exc
        return get_cohort_detail(conn, cid)

    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise CohortNotFoundError("未找到对应门店分群")
    if row["kind"] == "builtin":
        raise CohortValidationError("内置门店分群不允许手动修改")
    new_name = str(name if name is not None else row["name"]).strip()[:60]
    if not new_name:
        raise CohortValidationError("分群名称不能为空")
    new_desc = str(description if description is not None else row["description"]).strip()[:200]
    new_color = str(color or "blue").strip()[:24] or "blue"
    codes = list(store_codes) if store_codes is not None else resolve_store_cohort_codes(conn, cid, cohort_row=dict(row))
    now = config.now_beijing()
    with conn:
        ops._sync_manual_segment_to_user_cohort(
            conn,
            slug=cid,
            name=new_name,
            description=new_desc,
            color=new_color,
            store_codes=codes,
            now=now,
            actor=actor,
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"更新门店分群「{new_name}」",
            diff={"name": new_name, "store_count": len(codes)},
            ts=now,
        )
    return get_cohort_detail(conn, cid)


def update_cohort_filter(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    filters: dict[str, Any] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or "").strip()
    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise CohortNotFoundError("未找到对应用户分群")
    if row["kind"] == "builtin":
        raise CohortValidationError("内置用户分群不允许修改")
    if str(row["cohort_mode"] or "") != "filter":
        raise CohortValidationError("该分群不是底表筛选分群，不支持修改筛选条件")

    et = normalize_entity_type(row["entity_type"])
    new_name = str(name if name is not None else row["name"]).strip()[:80]
    if not new_name:
        raise CohortValidationError("用户分群名称不能为空")
    new_desc = str(description if description is not None else row["description"]).strip()[:240]
    if filters is not None:
        clean_filters = normalize_filter_rules(et, filters)
    else:
        try:
            clean_filters = normalize_filter_rules(et, json.loads(row["filter_rules_json"] or "{}"))
        except ValueError:
            clean_filters = {}

    if et == ENTITY_PERSON:
        where, params = _person_filter_where_sql(clean_filters)
        ca = _person_sql_cross_analysis(conn, where, params)
    elif et == ENTITY_STORE:
        all_recs = _query_store_records(conn, clean_filters, cohort_id=cid)
        ca = compute_cross_analysis(ENTITY_STORE, all_recs)
    else:
        where, params = _vehicle_filter_where_sql(clean_filters)
        ca = _vehicle_sql_cross_analysis(conn, where, params)

    now = config.now_beijing()
    with conn:
        conn.execute(
            """
            UPDATE user_cohorts
            SET name = ?, description = ?, filter_rules_json = ?, stats_json = ?,
                record_count = ?, updated_at = ?, updated_by = ?
            WHERE id = ?
            """,
            (
                new_name,
                new_desc,
                json.dumps(clean_filters, ensure_ascii=False),
                json.dumps({"cross_analysis": ca, "filters": clean_filters}, ensure_ascii=False),
                int(ca["matched_count"]),
                now,
                actor,
                cid,
            ),
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"更新底表筛选分群「{new_name}」，当前命中 {ca['matched_count']} 条",
            diff={"name": new_name, "filters": clean_filters, "record_count": ca["matched_count"]},
            ts=now,
        )
    return get_cohort_detail(conn, cid)


# -------------------- 默认分群初始化与 NSS 数据平滑迁移 --------------------


def ensure_default_cohort(conn: sqlite3.Connection) -> None:
    row = conn.execute(
        "SELECT id, name, entity_type, cohort_mode FROM user_cohorts WHERE id = ?",
        (DEFAULT_COHORT_ID,),
    ).fetchone()
    now = config.now_beijing()
    if row is not None:
        updates = []
        params: list[Any] = []
        if str(row["name"] or "") == "车辆交付明细（默认）":
            updates.append("name = ?")
            params.append(DEFAULT_COHORT_NAME)
        if str(row["entity_type"] or "") != ENTITY_VEHICLE:
            updates.append("entity_type = ?")
            params.append(ENTITY_VEHICLE)
        if str(row["cohort_mode"] or "") != "builtin":
            updates.append("cohort_mode = ?")
            params.append("builtin")
        if updates:
            params.append(DEFAULT_COHORT_ID)
            with conn:
                conn.execute(f"UPDATE user_cohorts SET {', '.join(updates)} WHERE id = ?", params)
        return

    default_tpl = {
        "entity_type": ENTITY_VEHICLE,
        "sheet_name": DELIVERY_SHEET_NAME,
        "header_row": 1,
        "vin_column": "VIN码",
        "id_column": "VIN码",
        "default_date_column": "交付时间",
        "date_columns": ["交付时间"],
        "columns": [],
        "column_types": {},
        "skipped_pii_columns": [],
        "dedupe_mode": "vin",
        "record_key_column": "",
        "locked_at": now,
    }
    with conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO user_cohorts(
                id, name, kind, description, is_default, entity_type, cohort_mode,
                filter_rules_json, template_json, source_name, relation_source,
                stats_json, record_count, created_at, updated_at, created_by, updated_by
            ) VALUES (?, ?, 'builtin', ?, 1, 'vehicle', 'builtin', '{}', ?, '', '', '{}', 0, ?, '', 'system', 'system')
            """,
            (
                DEFAULT_COHORT_ID,
                DEFAULT_COHORT_NAME,
                DEFAULT_COHORT_DESC,
                json.dumps(default_tpl, ensure_ascii=False),
                now,
            ),
        )


def _clean_sparse_fields(raw: Any) -> dict[str, str]:
    """剔除银行卡/密码等凭据列与空/占位稀疏值；对手机号、18 位身份证号及自由文本内嵌敏感号码强制脱敏，其余业务字段原样保留。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        if not ks or is_pii_header(ks) or v is None:
            continue
        vs = str(v).strip()
        if not vs or vs in owners.NULL_TOKENS:
            continue
        out[ks] = privacy.mask_field_value(ks, vs)
    return out


def _store_cohort_records(
    conn: sqlite3.Connection,
    cohort_id: str,
    records: list[dict[str, Any]],
) -> None:
    conn.execute("DELETE FROM user_cohort_records WHERE cohort_id = ?", (cohort_id,))
    if not records:
        return
    conn.executemany(
        """
        INSERT OR REPLACE INTO user_cohort_records(
            cohort_id, record_key, owner_id, customer_name, vin, delivery_date, plate,
            series_name, aftersales_series, model, data_type, is_test_drive,
            store_code, store_name, store_type, store_func,
            delivery_store_code, delivery_store, region, custom_fields_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                cohort_id,
                str(r.get("record_key") or r.get("store_code") or r.get("owner_id") or r.get("vin") or f"row-{idx}"),
                str(r.get("owner_id") or "").strip(),
                str(r.get("customer_name") or "").strip(),
                str(r.get("vin") or "").strip().upper(),
                str(r.get("delivery_date") or "").strip(),
                str(r.get("plate") or "").strip(),
                str(r.get("series_name") or r.get("series") or "").strip(),
                str(r.get("aftersales_series") or "").strip(),
                str(r.get("model") or "").strip(),
                str(r.get("data_type") or "").strip(),
                1 if (r.get("is_test_drive") or str(r.get("data_type") or "").strip() in owners.NON_CUSTOMER_DATA_TYPES) else 0,
                str(r.get("store_code") or "").strip().upper(),
                str(r.get("store_name") or r.get("store") or "").strip(),
                str(r.get("store_type") or "").strip(),
                str(r.get("store_func") or "").strip(),
                str(r.get("delivery_store_code") or "").strip().upper(),
                str(r.get("delivery_store") or "").strip(),
                str(r.get("region") or "").strip(),
                json.dumps(
                    _clean_sparse_fields(r.get("custom_fields") or r.get("delivery_fields")),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            )
            for idx, r in enumerate(records, 1)
        ],
    )


def _normalize_imported_record(
    raw: dict[str, Any],
    *,
    entity_type: str = ENTITY_VEHICLE,
    resolver: dict[str, Any],
    db_rel: dict[str, dict[str, Any]],
    db_owners: dict[str, Any] | None = None,
    db_stores: dict[str, dict[str, Any]] | None = None,
    fallback_idx: int,
) -> dict[str, Any]:
    et = normalize_entity_type(entity_type)
    raw_fields = raw.get("custom_fields") if isinstance(raw.get("custom_fields"), dict) else raw.get("delivery_fields")
    clean_fields = _clean_sparse_fields(raw_fields)

    if et == ENTITY_STORE:
        raw_sc = str(raw.get("store_code") or raw.get("code") or "").strip().upper()
        raw_sn = str(raw.get("store_name") or raw.get("name") or raw.get("store") or "").strip()
        sc, sn, reg = _resolve_store(resolver, store_code=raw_sc, store_name=raw_sn)
        base_s = (db_stores or {}).get(sc) if sc else None
        matched = base_s is not None
        if base_s is not None:
            return _format_store_cohort_record(
                base_s,
                cohort_id="",
                custom_fields=clean_fields,
                base_matched=True,
            )
        rkey = privacy.mask_sensitive_text(str(raw.get("record_key") or raw_sc or raw_sn or f"row-{fallback_idx}"))
        return _format_store_cohort_record(
            {
                "record_key": rkey,
                "code": raw_sc,
                "name": sn or raw_sn or raw_sc,
                "region": reg or str(raw.get("region") or "").strip(),
                "store_type": str(raw.get("store_type") or "").strip(),
                "store_func": str(raw.get("store_func") or "").strip(),
                "status": "",
            },
            cohort_id="",
            custom_fields=clean_fields,
            base_matched=matched,
        )

    if et == ENTITY_PERSON:
        oid = str(raw.get("owner_id") or raw.get("customer_id") or "").strip()
        phone_raw = str(raw.get("phone") or "").strip()
        om_by_id = (db_owners or {}).get("by_id") or {}
        om_by_phone = (db_owners or {}).get("by_phone") or {}
        om_by_phash = (db_owners or {}).get("by_phone_hash") or {}
        if not oid and phone_raw:
            np = owners.normalize_phone(phone_raw)
            oid = om_by_phone.get(np, "") or om_by_phash.get(owners.hash_phone(np), "")
        base_o = om_by_id.get(oid) or {}
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(raw.get("store_code") or base_o.get("store_code") or ""),
            store_name=str(raw.get("store_name") or raw.get("store") or base_o.get("store_name") or ""),
        )
        raw_date = str(raw.get("delivery_date") or "").strip()
        parsed_d = parse_portal_datetime(raw_date)
        iso_date = parsed_d.isoformat() if parsed_d else (raw_date or str(base_o.get("delivery_date") or ""))
        dt = str(raw.get("data_type") or base_o.get("data_type") or "").strip()
        return {
            "owner_id": privacy.mask_sensitive_text(oid),
            "customer_name": privacy.mask_sensitive_text(str(raw.get("customer_name") or base_o.get("customer_name") or "").strip()),
            "phone": privacy.mask_phone(phone_raw or str(base_o.get("phone") or "")),
            "vin": str(raw.get("vin") or base_o.get("vin") or "").strip().upper(),
            "record_key": privacy.mask_sensitive_text(str(raw.get("record_key") or oid or f"row-{fallback_idx}")),
            "delivery_date": iso_date,
            "plate": str(raw.get("plate") or base_o.get("plate") or "").strip(),
            "series_name": str(raw.get("series_name") or raw.get("series") or base_o.get("series_name") or "").strip(),
            "aftersales_series": str(raw.get("aftersales_series") or base_o.get("aftersales_series") or "").strip(),
            "model": str(raw.get("model") or base_o.get("model") or "").strip(),
            "data_type": dt,
            "is_test_drive": dt in owners.NON_CUSTOMER_DATA_TYPES,
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "delivery_store_code": str(raw.get("delivery_store_code") or base_o.get("delivery_store_code") or "").upper(),
            "delivery_store": privacy.mask_sensitive_text(str(raw.get("delivery_store") or base_o.get("delivery_store") or "")),
            "region": reg or str(base_o.get("region") or raw.get("region") or "").strip(),
            "vip_level": str(base_o.get("vip_level") or ""),
            "owner_type": str(base_o.get("owner_type") or ""),
            "customer_type": str(base_o.get("customer_type") or ""),
            "vehicle_count": int(base_o.get("vehicle_count") or 0),
            "in_group": bool(base_o.get("in_group")),
            "custom_fields": clean_fields,
            "_base_matched": bool(base_o),
        }

    vin = str(raw.get("vin") or "").strip().upper()
    rel = db_rel.get(vin) or {}
    raw_sc = str(raw.get("store_code") or "").strip().upper()
    raw_sn = str(raw.get("store_name") or raw.get("store") or "").strip()
    sc, sn, reg = _resolve_store(
        resolver,
        store_code=raw_sc or rel.get("store_code", ""),
        store_name=raw_sn or rel.get("store_name", ""),
        fallback_target_code=rel.get("store_code", ""),
    )
    dsc_raw = str(raw.get("delivery_store_code") or rel.get("delivery_store_code") or "").strip().upper()
    dsn_raw = str(raw.get("delivery_store") or rel.get("delivery_store") or "").strip()
    if dsc_raw and not dsn_raw and dsc_raw in resolver["active"]:
        dsn_raw = resolver["active"][dsc_raw]["name"]

    dt = str(raw.get("data_type") or raw.get("vehicle_type") or rel.get("data_type") or "").strip()
    is_td = bool(raw.get("is_test_drive")) or (dt in owners.NON_CUSTOMER_DATA_TYPES)
    raw_date = str(raw.get("delivery_date") or "").strip()
    parsed_d = parse_portal_datetime(raw_date)
    iso_date = parsed_d.isoformat() if parsed_d else (raw_date or str(rel.get("delivery_date") or ""))
    return {
        "owner_id": str(raw.get("owner_id") or rel.get("owner_id") or "").strip(),
        "customer_name": privacy.mask_sensitive_text(str(raw.get("customer_name") or rel.get("customer_name") or "").strip()),
        "phone": privacy.mask_phone(str(raw.get("phone") or rel.get("phone") or "").strip()),
        "vin": vin,
        "record_key": str(raw.get("record_key") or vin or f"row-{fallback_idx}"),
        "delivery_date": iso_date,
        "plate": str(raw.get("plate") or rel.get("plate") or "").strip(),
        "series_name": str(raw.get("series_name") or raw.get("series") or rel.get("series_name") or "").strip(),
        "aftersales_series": str(raw.get("aftersales_series") or rel.get("aftersales_series") or "").strip(),
        "model": str(raw.get("model") or rel.get("model") or "").strip(),
        "data_type": dt,
        "is_test_drive": is_td,
        "store_code": sc,
        "store_name": privacy.mask_sensitive_text(sn),
        "delivery_store_code": dsc_raw,
        "delivery_store": privacy.mask_sensitive_text(dsn_raw),
        "region": reg or str(raw.get("region") or "").strip(),
        "vip_level": str(rel.get("vip_level") or ""),
        "owner_type": str(rel.get("owner_type") or ""),
        "customer_type": str(rel.get("customer_type") or ""),
        "in_group": bool(rel.get("in_group")),
        "custom_fields": clean_fields,
        "_base_matched": bool(rel),
    }


def migrate_nss_data(
    conn: sqlite3.Connection,
    *,
    nss_dir: str | Path | None = None,
    actor: str = "system",
    actor_role: str = "",
    overwrite_existing: bool = False,
) -> dict[str, Any]:
    """平滑迁移 NSS 既有 `vehicles.json` 与 `datasets.json` / `datasets/*.json` 到中台 SQLite。"""
    ensure_default_cohort(conn)
    base = Path(nss_dir).expanduser() if nss_dir else config.nss_data_dir()
    if base is None or not base.is_dir():
        return {"migrated": False, "reason": "未检测到可迁移的历史数据目录", "cohorts": 0, "records": 0}

    resolver = _load_store_resolver(conn)
    db_rel = _load_db_relations(conn)
    now = config.now_beijing()

    ds_index_path = base / "datasets.json"
    ds_entries: list[dict[str, Any]] = []
    if ds_index_path.is_file():
        try:
            raw_idx = json.loads(ds_index_path.read_text(encoding="utf-8"))
            if isinstance(raw_idx, dict) and isinstance(raw_idx.get("datasets"), list):
                ds_entries = [d for d in raw_idx["datasets"] if isinstance(d, dict) and d.get("id")]
        except (OSError, ValueError):
            ds_entries = []

    vehicles_path = base / "vehicles.json"
    migrated_cohorts = 0
    migrated_records = 0

    def _read_records_doc(path: Path) -> tuple[list[dict[str, Any]], list[str], str, str]:
        if not path.is_file():
            return [], [], "", ""
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [], [], "", ""
        if not isinstance(doc, dict):
            return [], [], "", ""
        recs = doc.get("vehicles") or doc.get("records") or []
        headers = doc.get("custom_headers") or doc.get("delivery_headers") or []
        return (
            recs if isinstance(recs, list) else [],
            [str(h).strip() for h in headers if str(h or "").strip() and not is_pii_header(str(h))],
            str(doc.get("source") or ""),
            str(doc.get("imported_at") or ""),
        )

    # 1) 默认交付明细（default-delivery）
    def_entry = next((d for d in ds_entries if d.get("id") == DEFAULT_COHORT_ID), None)
    cur_def = conn.execute("SELECT record_count FROM user_cohorts WHERE id = ?", (DEFAULT_COHORT_ID,)).fetchone()
    cur_def_cnt = int(cur_def["record_count"]) if cur_def else 0
    if overwrite_existing or cur_def_cnt == 0:
        v_recs, v_headers, v_source, v_imported = _read_records_doc(vehicles_path)
        if v_recs or def_entry:
            norm_recs = [
                _normalize_imported_record(r, entity_type=ENTITY_VEHICLE, resolver=resolver, db_rel=db_rel, fallback_idx=i)
                for i, r in enumerate(v_recs, 1)
                if isinstance(r, dict)
            ]
            tpl = copy.deepcopy((def_entry or {}).get("template") or {})
            if v_headers and not tpl.get("columns"):
                tpl["columns"] = v_headers
            tpl.setdefault("entity_type", ENTITY_VEHICLE)
            tpl.setdefault("sheet_name", DELIVERY_SHEET_NAME)
            tpl.setdefault("header_row", 1)
            tpl.setdefault("vin_column", "VIN码")
            tpl.setdefault("id_column", tpl.get("vin_column") or "VIN码")
            tpl.setdefault("default_date_column", "交付时间")
            tpl.setdefault("dedupe_mode", "vin")
            tpl["columns"] = [c for c in (tpl.get("columns") or []) if not is_pii_header(c)]
            ca = compute_cross_analysis(ENTITY_VEHICLE, norm_recs, columns=tpl["columns"], id_column=tpl["id_column"])
            st_obj = dict((def_entry or {}).get("last_stats") or {})
            st_obj["cross_analysis"] = ca
            def_name = str((def_entry or {}).get("name") or DEFAULT_COHORT_NAME)
            if def_name == "车辆交付明细（默认）":
                def_name = DEFAULT_COHORT_NAME
            with conn:
                conn.execute(
                    """
                    UPDATE user_cohorts
                    SET name = ?, description = ?, entity_type = 'vehicle', cohort_mode = 'builtin',
                        template_json = ?, source_name = ?, relation_source = ?, stats_json = ?,
                        record_count = ?, updated_at = ?, updated_by = ?
                    WHERE id = ?
                    """,
                    (
                        def_name,
                        DEFAULT_COHORT_DESC,
                        json.dumps(tpl, ensure_ascii=False),
                        str((def_entry or {}).get("custom_source") or v_source),
                        str((def_entry or {}).get("relation_source") or ""),
                        json.dumps(st_obj, ensure_ascii=False),
                        len(norm_recs),
                        str((def_entry or {}).get("updated_at") or v_imported or now),
                        actor,
                        DEFAULT_COHORT_ID,
                    ),
                )
                _store_cohort_records(conn, DEFAULT_COHORT_ID, norm_recs)
            if norm_recs:
                migrated_cohorts += 1
                migrated_records += len(norm_recs)

    # 2) 自定义数据集（datasets/*.json）
    for entry in ds_entries:
        cid = str(entry.get("id") or "").strip()
        if not cid or cid == DEFAULT_COHORT_ID or not COHORT_ID_RE.match(cid):
            continue
        exists = conn.execute("SELECT 1 FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
        if exists and not overwrite_existing:
            continue
        rel_file = str(entry.get("data_file") or f"datasets/{cid}.json")
        data_path = Path(rel_file) if Path(rel_file).is_absolute() else (base / rel_file)
        c_recs, c_headers, c_source, c_imported = _read_records_doc(data_path)
        norm_recs = [
            _normalize_imported_record(r, entity_type=ENTITY_VEHICLE, resolver=resolver, db_rel=db_rel, fallback_idx=i)
            for i, r in enumerate(c_recs, 1)
            if isinstance(r, dict)
        ]
        tpl = copy.deepcopy(entry.get("template") or {})
        if c_headers and not tpl.get("columns"):
            tpl["columns"] = c_headers
        tpl["columns"] = [c for c in (tpl.get("columns") or []) if not is_pii_header(c)]
        tpl.setdefault("entity_type", ENTITY_VEHICLE)
        tpl.setdefault("id_column", tpl.get("vin_column") or "VIN码")
        ca = compute_cross_analysis(ENTITY_VEHICLE, norm_recs, columns=tpl["columns"], id_column=tpl["id_column"])
        st_obj = dict(entry.get("last_stats") or {})
        st_obj["cross_analysis"] = ca
        with conn:
            conn.execute(
                """
                INSERT INTO user_cohorts(
                    id, name, kind, description, is_default, entity_type, cohort_mode,
                    filter_rules_json, template_json, source_name, relation_source,
                    stats_json, record_count, created_at, updated_at, created_by, updated_by
                ) VALUES (?, ?, 'custom', ?, 0, 'vehicle', 'upload', '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    description = excluded.description,
                    entity_type = excluded.entity_type,
                    cohort_mode = excluded.cohort_mode,
                    template_json = excluded.template_json,
                    source_name = excluded.source_name,
                    relation_source = excluded.relation_source,
                    stats_json = excluded.stats_json,
                    record_count = excluded.record_count,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (
                    cid,
                    str(entry.get("name") or cid)[:80],
                    str(entry.get("description") or "")[:240],
                    json.dumps(tpl, ensure_ascii=False),
                    str(entry.get("custom_source") or c_source),
                    str(entry.get("relation_source") or ""),
                    json.dumps(st_obj, ensure_ascii=False),
                    len(norm_recs),
                    str(entry.get("created_at") or now),
                    str(entry.get("updated_at") or c_imported or now),
                    actor,
                    actor,
                ),
            )
            _store_cohort_records(conn, cid, norm_recs)
        migrated_cohorts += 1
        migrated_records += len(norm_recs)

    with conn:
        db.set_meta(conn, "nss_cohorts_migrated_at", now)
        if migrated_cohorts > 0:
            db.log_audit(
                conn,
                actor=actor,
                actor_role=actor_role,
                action="migrate_nss_cohorts",
                target_type="user_cohort",
                target_key=DEFAULT_COHORT_ID,
                summary=f"迁移既有用户分群 {migrated_cohorts} 个（共 {migrated_records} 条记录）",
                diff={"cohorts": migrated_cohorts, "records": migrated_records},
                ts=now,
            )
    return {"migrated": True, "cohorts": migrated_cohorts, "records": migrated_records}


def _sync_custom_segments_to_store_cohorts(conn: sqlite3.Connection) -> None:
    """维护 segments 与 user_cohorts(entity_type='store') 的双向一致性：
    1. 自动清理已被系统门店分群（segments.is_system=1）或门店底表接管的旧 manual/影子行（含 user_cohort_records），
       避免生产升级时序导致的影子行遮蔽（如旧版 manual direct-stores 遮蔽新版系统 direct-stores）；
    2. 将 segments 表中的非系统自定义门店分群无损镜像至 user_cohorts(entity_type='store', cohort_mode='manual')。
    """
    sys_slugs = {
        str(r["slug"])
        for r in conn.execute("SELECT slug FROM segments WHERE is_system = 1")
    }
    sys_slugs.add(BASE_STORE_ID)
    sys_slugs.add("all-active")

    shadow_ids = [
        str(r["id"])
        for r in conn.execute(
            "SELECT id FROM user_cohorts WHERE entity_type = 'store' AND cohort_mode IN ('manual', 'builtin', 'base')"
        )
        if str(r["id"]) in sys_slugs
    ]
    if shadow_ids:
        with conn:
            for sid in shadow_ids:
                conn.execute("DELETE FROM user_cohort_records WHERE cohort_id = ?", (sid,))
                conn.execute(
                    "DELETE FROM user_cohorts WHERE id = ? AND entity_type = 'store' AND cohort_mode IN ('manual', 'builtin', 'base')",
                    (sid,),
                )

    custom_segs = list(conn.execute("SELECT * FROM segments WHERE is_system = 0"))
    if not custom_segs:
        return
    existing_ids = {
        str(r["id"])
        for r in conn.execute("SELECT id FROM user_cohorts WHERE entity_type = 'store'")
    }
    missing = [
        dict(s)
        for s in custom_segs
        if str(s["slug"]) not in existing_ids and str(s["slug"]) not in sys_slugs
    ]
    if not missing:
        return
    now = config.now_beijing()
    with conn:
        for seg in missing:
            slug = str(seg["slug"])
            codes = [
                str(r["store_code"])
                for r in conn.execute(
                    """
                    SELECT ss.store_code FROM segment_stores ss
                    JOIN canonical_stores s ON s.code = ss.store_code
                    WHERE ss.segment_slug = ? AND s.status = 'active'
                    """,
                    (slug,),
                )
            ]
            ops._sync_manual_segment_to_user_cohort(
                conn,
                slug=slug,
                name=str(seg["name"] or slug),
                description=str(seg["description"] or ""),
                color=str(seg["color"] or "blue"),
                store_codes=codes,
                now=str(seg["updated_at"] or now),
                actor=str(seg["updated_by"] or "system"),
            )


def ensure_cohorts_ready(conn: sqlite3.Connection) -> None:
    ensure_default_cohort(conn)
    _sync_custom_segments_to_store_cohorts(conn)
    if not db.get_meta(conn, "nss_cohorts_migrated_at", ""):
        nss_dir = config.nss_data_dir()
        if nss_dir is not None and ((nss_dir / "vehicles.json").is_file() or (nss_dir / "datasets.json").is_file()):
            migrate_nss_data(conn, nss_dir=nss_dir, actor="system")


# -------------------- 双底表（base）与预置分群（builtin）定义 --------------------


def _dynamic_specs(conn: sqlite3.Connection, *, entity_type: str = "") -> list[dict[str, Any]]:
    want_et = normalize_entity_type(entity_type) if entity_type else ""
    last_sync = db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", "") or db.get_meta(conn, "contacts_synced_at", "")
    specs: list[dict[str, Any]] = []

    if not want_et or want_et == ENTITY_PERSON:
        specs.extend([
            {
                "id": BASE_PERSON_ID,
                "name": "车主档案",
                "entity_type": ENTITY_PERSON,
                "cohort_mode": "base",
                "kind": "builtin",
                "is_base": True,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "全量车主档案基础数据集（车主实体）",
                "updated_at": last_sync,
                "where": "1=1",
                "params": [],
            },
            {
                "id": BUILTIN_PERSON_VIP_ID,
                "name": "VIP 车主",
                "entity_type": ENTITY_PERSON,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "S / A / B 级重点 VIP 车主",
                "updated_at": last_sync,
                "where": "vip_level != ''",
                "params": [],
            },
            {
                "id": BUILTIN_PERSON_WECHAT_ID,
                "name": "企微在群车主",
                "entity_type": ENTITY_PERSON,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "已进入企微服务群的车主群体",
                "updated_at": last_sync,
                "where": "linked_group_count > 0",
                "params": [],
            },
            {
                "id": BUILTIN_PERSON_MULTI_ID,
                "name": "复购多车车主",
                "entity_type": ENTITY_PERSON,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "名下持有 2 至 4 台客户车辆的复购车主",
                "updated_at": last_sync,
                "where": "owner_type = 'multi_car'",
                "params": [],
            },
            {
                "id": BUILTIN_PERSON_FLEET_ID,
                "name": "集团大客户",
                "entity_type": ENTITY_PERSON,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "名下持有 5 台及以上客户车辆的大客户",
                "updated_at": last_sync,
                "where": "owner_type = 'fleet'",
                "params": [],
            },
        ])

    if not want_et or want_et == ENTITY_VEHICLE:
        specs.extend([
            {
                "id": BASE_VEHICLE_ID,
                "name": "车辆档案",
                "entity_type": ENTITY_VEHICLE,
                "cohort_mode": "base",
                "kind": "builtin",
                "is_base": True,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "全量车辆档案基础数据集（车辆实体）",
                "updated_at": last_sync,
                "where": "1=1",
                "params": [],
            },
            {
                "id": BUILTIN_VIP_ID,
                "name": "VIP 车辆",
                "entity_type": ENTITY_VEHICLE,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "S / A / B 级 VIP 车主名下在网客户车辆",
                "updated_at": last_sync,
                "where": "v.vip_level != '' AND v.data_type NOT IN ('试驾车', '质检')",
                "params": [],
            },
            {
                "id": BUILTIN_WECHAT_ID,
                "name": "企微在群车辆",
                "entity_type": ENTITY_VEHICLE,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": "已关联企微客户群的车主名下在网客户车辆",
                "updated_at": last_sync,
                "where": (
                    "v.data_type NOT IN ('试驾车', '质检') AND ("
                    "COALESCE(op_o.linked_group_count, 0) > 0 OR COALESCE(op_u.linked_group_count, 0) > 0)"
                ),
                "params": [],
            },
        ])
        for r in conn.execute(
            """
            SELECT series, COUNT(*) AS cnt
            FROM vehicle_attribution
            WHERE series != '' AND data_type NOT IN ('试驾车', '质检')
            GROUP BY series
            ORDER BY cnt DESC, series
            """
        ):
            ser = str(r["series"]).strip()
            if not ser:
                continue
            specs.append({
                "id": _series_cohort_id(ser),
                "name": f"{ser} 车辆",
                "entity_type": ENTITY_VEHICLE,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": f"车系为「{ser}」的在网客户车辆",
                "updated_at": last_sync,
                "where": "v.series = ? AND v.data_type NOT IN ('试驾车', '质检')",
                "params": [ser],
                "series_filter": ser,
            })

    if not want_et or want_et == ENTITY_STORE:
        store_sync = db.get_meta(conn, "contacts_synced_at", "") or last_sync
        specs.append({
            "id": BASE_STORE_ID,
            "name": "门店档案",
            "entity_type": ENTITY_STORE,
            "cohort_mode": "base",
            "kind": "builtin",
            "is_base": True,
            "is_default": False,
            "dynamic_builtin": True,
            "description": "全部在网售后门店基础数据集（门店实体）",
            "updated_at": store_sync,
            "store_segment_slug": "",
            "where": "",
            "params": [],
        })
        for srow in conn.execute(
            """
            SELECT slug, name, category, description, color, updated_at
            FROM segments
            WHERE is_system = 1 AND slug != 'all-active'
            ORDER BY sort_order, name
            """
        ):
            slug = str(srow["slug"])
            specs.append({
                "id": slug,
                "name": str(srow["name"]),
                "entity_type": ENTITY_STORE,
                "cohort_mode": "builtin",
                "kind": "builtin",
                "is_base": False,
                "is_default": False,
                "dynamic_builtin": True,
                "description": str(srow["description"] or ""),
                "color": str(srow["color"] or "blue"),
                "updated_at": str(srow["updated_at"] or store_sync),
                "store_segment_slug": slug,
                "where": "",
                "params": [],
            })

    return specs


def _dynamic_spec_to_summary(conn: sqlite3.Connection, spec: dict[str, Any]) -> dict[str, Any]:
    et = spec["entity_type"]
    em = entity_meta(et)
    store_codes: list[str] = []
    if et == ENTITY_PERSON:
        ca = _person_sql_cross_analysis(conn, spec["where"], spec["params"])
        base_fields = [dict(f, dynamic=False) for f in PERSON_FIELD_DEFS]
        date_fields = [{"value": "delivery_date", "label": "最近交付日期"}]
    elif et == ENTITY_STORE:
        seg_slug = str(spec.get("store_segment_slug") or "")
        if seg_slug:
            allow = {
                str(r["store_code"]).upper()
                for r in conn.execute("SELECT store_code FROM segment_stores WHERE segment_slug = ?", (seg_slug,))
            }
            recs = _query_store_records(conn, {"status": "active"}, cohort_id=spec["id"], store_codes_allow=allow)
        else:
            recs = _query_store_records(conn, {"status": "active"}, cohort_id=spec["id"])
        store_codes = [r["store_code"] for r in recs if r.get("store_code")]
        ca = compute_cross_analysis(ENTITY_STORE, recs)
        base_fields = [dict(f, dynamic=False) for f in STORE_FIELD_DEFS]
        date_fields = [{"value": "joined_at", "label": "入网时间"}]
    else:
        ca = _vehicle_sql_cross_analysis(conn, spec["where"], spec["params"])
        base_fields = [dict(f, dynamic=False) for f in BASE_FIELD_DEFS]
        date_fields = [{"value": "delivery_date", "label": "交付日期"}]
    out = {
        "id": spec["id"],
        "name": spec["name"],
        "kind": spec["kind"],
        "entity_type": et,
        "entity_label": em["entity_label"],
        "id_field": em["id_field"],
        "id_label": em["id_label"],
        "cohort_mode": spec["cohort_mode"],
        "is_base": bool(spec["is_base"]),
        "is_default": bool(spec["is_default"]),
        "dynamic_builtin": True,
        "description": spec["description"],
        "record_count": int(ca["matched_count"]),
        "source_name": em["base_name"],
        "relation_source": em["base_name"],
        "updated_at": spec["updated_at"],
        "created_at": "",
        "manage_url": MANAGE_URL,
        "dynamic_prefix": CUSTOM_FIELD_PREFIX,
        "dynamic_group": f"分群·{spec['name']}",
        "delivery_headers": [],
        "custom_headers": [],
        "fields": base_fields,
        "date_fields": date_fields,
        "filter_rules": {},
        "template": {},
        "stats": {"cross_analysis": ca},
        "cross_analysis": ca,
    }
    if et == ENTITY_STORE:
        out["store_codes"] = store_codes
        out["color"] = str(spec.get("color") or "blue")
    return out


def _stored_cohort_to_summary(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    cid = str(row["id"])
    is_default = bool(row["is_default"]) or cid == DEFAULT_COHORT_ID
    et = normalize_entity_type(row.get("entity_type"), default=ENTITY_VEHICLE)
    em = entity_meta(et)
    mode = str(row.get("cohort_mode") or ("builtin" if is_default else "upload")).strip()
    if mode not in ("base", "builtin", "manual", "filter", "upload"):
        mode = "builtin" if is_default else "upload"
    try:
        tpl = privacy.mask_sensitive_obj(json.loads(row.get("template_json") or "{}"))
    except ValueError:
        tpl = {}
    try:
        stats = privacy.mask_sensitive_obj(json.loads(row.get("stats_json") or "{}"))
    except ValueError:
        stats = {}
    try:
        filter_rules = normalize_filter_rules(et, json.loads(row.get("filter_rules_json") or "{}")) if mode == "filter" else {}
    except (ValueError, CohortValidationError):
        filter_rules = {}

    store_codes: list[str] = []
    if mode == "filter":
        if et == ENTITY_PERSON:
            where, params = _person_filter_where_sql(filter_rules)
            ca = _person_sql_cross_analysis(conn, where, params)
        elif et == ENTITY_STORE:
            recs = _query_store_records(conn, filter_rules, cohort_id=cid)
            store_codes = [r["store_code"] for r in recs if r.get("store_code")]
            ca = compute_cross_analysis(ENTITY_STORE, recs)
        else:
            where, params = _vehicle_filter_where_sql(filter_rules)
            ca = _vehicle_sql_cross_analysis(conn, where, params)
        rec_count = int(ca["matched_count"])
    elif et == ENTITY_STORE:
        recs = _read_stored_cohort_records(conn, cid, entity_type=ENTITY_STORE, is_default=False)
        store_codes = [r["store_code"] for r in recs if r.get("store_code")]
        ca = compute_cross_analysis(
            ENTITY_STORE,
            recs,
            uploaded_total=len(recs),
            columns=[str(c) for c in (tpl.get("columns") or []) if str(c).strip() and not is_pii_header(str(c))],
            id_column=str(tpl.get("id_column") or ""),
        )
        rec_count = len(recs)
    else:
        ca = _stored_sql_quick_cross_analysis(conn, cid, et, stats)
        rec_count = int(row.get("record_count") or 0)

    dyn_prefix = DELIVERY_FIELD_PREFIX if is_default else CUSTOM_FIELD_PREFIX
    dyn_group = "车辆交付明细" if is_default else f"分群·{row['name']}"
    columns = [str(c) for c in (tpl.get("columns") or []) if str(c).strip() and not is_pii_header(str(c))]
    col_types = dict(tpl.get("column_types") or {})
    date_cols = list(tpl.get("date_columns") or [])
    default_date_col = str(tpl.get("default_date_column") or ("交付时间" if is_default else "")).strip()

    if et == ENTITY_PERSON:
        base_defs = PERSON_FIELD_DEFS
    elif et == ENTITY_STORE:
        base_defs = STORE_FIELD_DEFS
    else:
        base_defs = BASE_FIELD_DEFS
    fields_summary = [dict(f, dynamic=False) for f in base_defs]
    for col in columns:
        ctype = col_types.get(col) or ("date" if col in date_cols else "enum")
        fields_summary.append({
            "key": f"{dyn_prefix}{col}",
            "label": col,
            "group": dyn_group,
            "type": ctype,
            "dynamic": True,
        })

    if is_default:
        date_fields = [{"value": "delivery_date", "label": "交付日期"}]
    elif default_date_col:
        date_fields = [{"value": "delivery_date", "label": f"主日期 · {default_date_col}"}]
    else:
        date_fields = []
    for dc in date_cols:
        if dc != default_date_col:
            date_fields.append({"value": f"{dyn_prefix}{dc}", "label": f"{'交付明细' if is_default else '自定义表'} · {dc}"})
    if not date_fields:
        if et == ENTITY_STORE:
            date_fields = [{"value": "joined_at", "label": "入网时间"}]
        else:
            date_fields = [{"value": "delivery_date", "label": "最近交付日期" if et == ENTITY_PERSON else "交付日期"}]

    out = {
        "id": cid,
        "name": str(row["name"]),
        "kind": str(row["kind"]),
        "entity_type": et,
        "entity_label": em["entity_label"],
        "id_field": em["id_field"],
        "id_label": em["id_label"],
        "cohort_mode": mode,
        "is_base": mode == "base",
        "is_default": is_default,
        "dynamic_builtin": False,
        "description": str(row.get("description") or ""),
        "record_count": rec_count,
        "source_name": str(row.get("source_name") or ""),
        "relation_source": str(row.get("relation_source") or ""),
        "updated_at": str(row.get("updated_at") or ""),
        "created_at": str(row.get("created_at") or ""),
        "manage_url": MANAGE_URL,
        "dynamic_prefix": dyn_prefix,
        "dynamic_group": dyn_group,
        "delivery_headers": columns,
        "custom_headers": columns,
        "fields": fields_summary,
        "date_fields": date_fields,
        "filter_rules": filter_rules,
        "template": tpl,
        "stats": stats,
        "cross_analysis": ca,
    }
    if et == ENTITY_STORE:
        out["store_codes"] = store_codes
        out["color"] = str(tpl.get("color") or ("green" if mode == "filter" else ("purple" if mode == "upload" else "blue")))
    return out


def list_cohorts(conn: sqlite3.Connection, *, entity_type: str = "") -> list[dict[str, Any]]:
    ensure_cohorts_ready(conn)
    want_et = normalize_entity_type(entity_type, strict=True) if str(entity_type or "").strip() else ""

    stored_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM user_cohorts ORDER BY is_default DESC, CASE kind WHEN 'builtin' THEN 0 ELSE 1 END, updated_at DESC, name"
        )
    ]
    dyn_summaries = [_dynamic_spec_to_summary(conn, spec) for spec in _dynamic_specs(conn, entity_type=want_et)]
    dyn_ids = {c["id"] for c in dyn_summaries}

    default_item = None
    custom_items: list[dict[str, Any]] = []
    for r in stored_rows:
        if str(r["id"]) in dyn_ids:
            continue
        item = _stored_cohort_to_summary(conn, r)
        if want_et and item["entity_type"] != want_et:
            continue
        if item["is_default"]:
            default_item = item
        else:
            custom_items.append(item)

    # 排序：先人/车/门店各自的基础底表（is_base），然后默认交付表与预置分群（builtin），再自定义分群（manual / filter / upload）
    base_items = [c for c in dyn_summaries if c["is_base"]]
    builtin_items = [c for c in dyn_summaries if not c["is_base"]]

    out: list[dict[str, Any]] = []
    if want_et in (ENTITY_PERSON, ENTITY_STORE):
        out.extend(base_items)
        out.extend(builtin_items)
        out.extend(custom_items)
        return out
    if want_et == ENTITY_VEHICLE:
        out.extend(base_items)
        if default_item is not None:
            out.append(default_item)
        out.extend(builtin_items)
        out.extend(custom_items)
        return out

    person_base = [c for c in base_items if c["entity_type"] == ENTITY_PERSON]
    vehicle_base = [c for c in base_items if c["entity_type"] == ENTITY_VEHICLE]
    store_base = [c for c in base_items if c["entity_type"] == ENTITY_STORE]
    person_builtin = [c for c in builtin_items if c["entity_type"] == ENTITY_PERSON]
    vehicle_builtin = [c for c in builtin_items if c["entity_type"] == ENTITY_VEHICLE]
    store_builtin = [c for c in builtin_items if c["entity_type"] == ENTITY_STORE]

    out.extend(person_base)
    out.extend(person_builtin)
    out.extend(vehicle_base)
    if default_item is not None:
        out.append(default_item)
    out.extend(vehicle_builtin)
    out.extend(store_base)
    out.extend(store_builtin)
    out.extend(custom_items)
    return out


def get_entities_summary(conn: sqlite3.Connection, all_cohorts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    items = all_cohorts if all_cohorts is not None else list_cohorts(conn)
    out: dict[str, Any] = {}
    for et in (ENTITY_PERSON, ENTITY_VEHICLE, ENTITY_STORE):
        em = entity_meta(et)
        sub = [c for c in items if c.get("entity_type") == et]
        base_item = next((c for c in sub if c.get("is_base")), None)
        out[et] = {
            **em,
            "base_count": int(base_item["record_count"]) if base_item else 0,
            "cohort_count": len(sub),
            "base_cohorts": sum(1 for c in sub if c.get("cohort_mode") == "base"),
            "builtin_cohorts": sum(1 for c in sub if c.get("cohort_mode") == "builtin"),
            "manual_cohorts": sum(1 for c in sub if c.get("cohort_mode") == "manual"),
            "filter_cohorts": sum(1 for c in sub if c.get("cohort_mode") == "filter"),
            "upload_cohorts": sum(1 for c in sub if c.get("cohort_mode") == "upload"),
            "custom_cohorts": sum(1 for c in sub if c.get("kind") != "builtin"),
        }
    return out


# -------------------- 读取分群明细、详情与版本键 --------------------


def _load_owner_by_vin(conn: sqlite3.Connection, vins: list[str] | None = None) -> dict[str, dict[str, Any]]:
    owner_meta: dict[str, dict[str, Any]] = {
        str(r["owner_id"]): {
            "customer_name": str(r["customer_name"] or r["name_masked"] or "").strip(),
            "phone": str(r["phone"] or "").strip(),
            "customer_type": str(r["customer_type"] or ""),
            "owner_type": str(r["owner_type"] or ""),
            "in_group": int(r["linked_group_count"] or 0) > 0,
        }
        for r in conn.execute(
            "SELECT owner_id, customer_name, name_masked, phone, customer_type, owner_type, linked_group_count FROM owner_profiles"
        )
    }
    if vins is not None:
        uniq = sorted({v for v in vins if v})
        if not uniq:
            return {}
        rows = []
        for i in range(0, len(uniq), 400):
            chunk = uniq[i:i + 400]
            ph = ",".join("?" for _ in chunk)
            rows.extend(
                conn.execute(
                    f"""
                    SELECT vin, vip_level, vip_attr, delivery_date, user_id, owner_id,
                           owner_name, user_name, owner_phone, user_phone
                    FROM vehicle_attribution WHERE vin IN ({ph})
                    """,
                    chunk,
                )
            )
    else:
        rows = conn.execute(
            """
            SELECT vin, vip_level, vip_attr, delivery_date, user_id, owner_id,
                   owner_name, user_name, owner_phone, user_phone
            FROM vehicle_attribution
            """
        )
    owner_by_vin: dict[str, dict[str, Any]] = {}
    for r in rows:
        vin = str(r["vin"] or "").strip().upper()
        if not vin or vin in owner_by_vin:
            continue
        oid = str(r["owner_id"] or "").strip()
        uid = str(r["user_id"] or "").strip()
        primary_oid = oid or uid
        om = owner_meta.get(primary_oid) or owner_meta.get(uid) or owner_meta.get(oid) or {}
        in_grp = bool((owner_meta.get(oid) or {}).get("in_group") or (owner_meta.get(uid) or {}).get("in_group"))
        owner_by_vin[vin] = {
            "owner_id": primary_oid,
            "customer_name": str(om.get("customer_name") or r["owner_name"] or r["user_name"] or "").strip(),
            "phone": str(om.get("phone") or r["owner_phone"] or r["user_phone"] or "").strip(),
            "customer_type": str(om.get("customer_type") or ""),
            "vip_level": str(r["vip_level"] or ""),
            "vip_attr": str(r["vip_attr"] or ""),
            "delivery_date": str(r["delivery_date"] or ""),
            "owner_type": str(om.get("owner_type") or ""),
            "in_group": in_grp,
        }
    return owner_by_vin


def _read_stored_cohort_records(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    entity_type: str,
    is_default: bool,
    sql_limit: int = 0,
    sql_offset: int = 0,
    host_header: str = "",
) -> list[dict[str, Any]]:
    et = normalize_entity_type(entity_type)
    resolver = _load_store_resolver(conn)
    if sql_limit > 0:
        db_rows = conn.execute(
            "SELECT * FROM user_cohort_records WHERE cohort_id = ? ORDER BY delivery_date DESC, owner_id, vin, record_key LIMIT ? OFFSET ?",
            (cohort_id, sql_limit, max(0, sql_offset)),
        ).fetchall()
    else:
        db_rows = conn.execute(
            "SELECT * FROM user_cohort_records WHERE cohort_id = ? ORDER BY delivery_date DESC, owner_id, vin, record_key",
            (cohort_id,),
        ).fetchall()

    if et == ENTITY_STORE:
        all_stores = {str(s["code"]).upper(): s for s in ops.list_stores(conn, status="all")}
        out_stores: list[dict[str, Any]] = []
        for r in db_rows:
            raw_sc = str(r["store_code"] or "").strip().upper()
            raw_sn = str(r["store_name"] or "").strip()
            sc, sn, reg = _resolve_store(resolver, store_code=raw_sc, store_name=raw_sn)
            try:
                cf = _clean_sparse_fields(json.loads(r["custom_fields_json"] or "{}"))
            except ValueError:
                cf = {}
            st_obj = all_stores.get(sc) or all_stores.get(raw_sc)
            if st_obj is not None:
                rec = _format_store_cohort_record(
                    st_obj,
                    cohort_id=cohort_id,
                    custom_fields=cf,
                    host_header=host_header,
                    base_matched=True,
                )
                rec["record_key"] = str(r["record_key"] or st_obj["code"])
                out_stores.append(rec)
            else:
                out_stores.append(
                    _format_store_cohort_record(
                        {
                            "record_key": privacy.mask_sensitive_text(str(r["record_key"] or raw_sc or raw_sn)),
                            "code": raw_sc,
                            "name": sn or raw_sn or raw_sc,
                            "region": reg or str(r["region"] or ""),
                            "store_type": str(r["store_type"] or ""),
                            "store_func": str(r["store_func"] or ""),
                            "status": "",
                        },
                        cohort_id=cohort_id,
                        custom_fields=cf,
                        host_header=host_header,
                        base_matched=False,
                    )
                )
        return out_stores

    if et == ENTITY_PERSON:
        db_owners = _load_db_owners(conn)["by_id"]
        out: list[dict[str, Any]] = []
        for r in db_rows:
            oid = str(r["owner_id"] or "").strip()
            om = db_owners.get(oid) or {}
            sc, sn, reg = _resolve_store(
                resolver,
                store_code=str(r["store_code"] or om.get("store_code") or ""),
                store_name=str(r["store_name"] or om.get("store_name") or ""),
            )
            reg = reg or str(r["region"] or om.get("region") or "")
            try:
                cf = _clean_sparse_fields(json.loads(r["custom_fields_json"] or "{}"))
            except ValueError:
                cf = {}
            vin = str(r["vin"] or om.get("vin") or "").strip().upper()
            dt = str(r["data_type"] or om.get("data_type") or "")
            owner_url, vehicle_url = _entity_profile_urls(oid, vin, host_header=host_header)
            ser = str(r["series_name"] or om.get("series_name") or "")
            as_ser = str(r["aftersales_series"] or om.get("aftersales_series") or "") or ser
            out.append({
                "entity_type": ENTITY_PERSON,
                "record_key": privacy.mask_sensitive_text(str(r["record_key"] or oid or vin)),
                "cohort_id": cohort_id,
                "dataset_id": cohort_id,
                "owner_id": privacy.mask_sensitive_text(oid),
                "customer_name": privacy.mask_sensitive_text(str(r["customer_name"] or om.get("customer_name") or "").strip()),
                "phone": privacy.mask_phone(om.get("phone") or cf.get("联系电话") or cf.get("手机号") or cf.get("手机号码") or ""),
                "vin": vin,
                "plate": str(r["plate"] or om.get("plate") or ""),
                "delivery_date": str(r["delivery_date"] or om.get("delivery_date") or ""),
                "series": ser,
                "series_name": ser,
                "aftersales_series": as_ser,
                "model": str(r["model"] or om.get("model") or ""),
                "data_type": dt,
                "vehicle_type": dt,
                "is_test_drive": bool(r["is_test_drive"]) or (dt in owners.NON_CUSTOMER_DATA_TYPES),
                "vip_level": str(om.get("vip_level") or ""),
                "vip_attr": privacy.mask_sensitive_text(str(om.get("vip_attr") or "")),
                "owner_type": str(om.get("owner_type") or ""),
                "customer_type": str(om.get("customer_type") or ""),
                "vehicle_count": int(om.get("vehicle_count") or 0),
                "store_code": sc,
                "store_name": privacy.mask_sensitive_text(sn),
                "store": privacy.mask_sensitive_text(sn),
                "delivery_store_code": str(r["delivery_store_code"] or om.get("delivery_store_code") or ""),
                "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store"] or om.get("delivery_store") or "")),
                "region": reg,
                "in_group": bool(om.get("in_group")),
                "custom_fields": cf,
                "owner_url": owner_url,
                "vehicle_url": vehicle_url,
                "_base_matched": bool(om),
            })
        return out

    vins = [str(r["vin"] or "").strip().upper() for r in db_rows] if sql_limit > 0 else None
    owner_by_vin = _load_owner_by_vin(conn, vins)
    out = []
    for r in db_rows:
        vin = str(r["vin"] or "").strip().upper()
        sc, sn, reg = _resolve_store(
            resolver,
            store_code=str(r["store_code"] or ""),
            store_name=str(r["store_name"] or ""),
        )
        reg = reg or str(r["region"] or "")
        try:
            cf = _clean_sparse_fields(json.loads(r["custom_fields_json"] or "{}"))
        except ValueError:
            cf = {}
        om = owner_by_vin.get(vin) or {}
        oid = str(r["owner_id"] or om.get("owner_id") or "").strip()
        cname = str(r["customer_name"] or om.get("customer_name") or "").strip()
        dt = str(r["data_type"] or "")
        is_td = bool(r["is_test_drive"]) or (dt in owners.NON_CUSTOMER_DATA_TYPES)
        owner_url, vehicle_url = _entity_profile_urls(oid, vin, host_header=host_header)
        out.append({
            "entity_type": ENTITY_VEHICLE,
            "record_key": str(r["record_key"] or vin),
            "cohort_id": cohort_id,
            "dataset_id": cohort_id,
            "owner_id": oid,
            "customer_name": privacy.mask_sensitive_text(cname),
            "phone": privacy.mask_phone(om.get("phone") or ""),
            "vin": vin,
            "plate": str(r["plate"] or ""),
            "delivery_date": str(r["delivery_date"] or om.get("delivery_date") or ""),
            "series": str(r["series_name"] or ""),
            "series_name": str(r["series_name"] or ""),
            "aftersales_series": str(r["aftersales_series"] or ""),
            "model": str(r["model"] or ""),
            "data_type": dt,
            "vehicle_type": dt,
            "is_test_drive": is_td,
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "store": privacy.mask_sensitive_text(sn),
            "delivery_store_code": str(r["delivery_store_code"] or ""),
            "delivery_store": privacy.mask_sensitive_text(str(r["delivery_store"] or "")),
            "region": reg,
            "vip_level": str(om.get("vip_level") or ""),
            "vip_attr": privacy.mask_sensitive_text(str(om.get("vip_attr") or "")),
            "owner_type": str(om.get("owner_type") or ""),
            "customer_type": str(om.get("customer_type") or ""),
            "in_group": bool(om.get("in_group")),
            "custom_fields": cf,
            "owner_url": owner_url,
            "vehicle_url": vehicle_url,
            "_base_matched": bool(om),
        })
    return out


def _strip_internal_record_flags(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for r in records:
        r.pop("_base_matched", None)
    return records


def get_cohort_version_key(conn: sqlite3.Connection, cohort_id: str) -> tuple[str, str, int, str, str, str, str] | None:
    """返回分群轻量版本键，用于响应层缓存命中校验（零大表扫描；内置/系统分群优先动态解析）。"""
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    last_sync = db.get_meta(conn, "last_sync_at", "")
    owners_sync = db.get_meta(conn, "owners_dms_synced_at", "")
    contacts_sync = db.get_meta(conn, "contacts_synced_at", "")
    exp_ver = db.get_meta(conn, "export_version", "0")

    if cid == BASE_STORE_ID:
        cnt = int(conn.execute("SELECT COUNT(*) FROM canonical_stores WHERE status='active'").fetchone()[0])
        return (cid, contacts_sync, cnt, "dynamic-store-base", last_sync, owners_sync, f"{contacts_sync}:{exp_ver}")
    sys_seg = conn.execute(
        """
        SELECT updated_at,
               (SELECT COUNT(*) FROM segment_stores ss
                JOIN canonical_stores cs ON cs.code = ss.store_code
                WHERE ss.segment_slug = segments.slug AND cs.status = 'active') AS cnt
        FROM segments
        WHERE slug = ? AND is_system = 1 AND slug != 'all-active'
        """,
        (cid,),
    ).fetchone()
    if sys_seg is not None:
        return (
            cid,
            str(sys_seg["updated_at"] or contacts_sync),
            int(sys_seg["cnt"] or 0),
            "dynamic-store-seg",
            last_sync,
            owners_sync,
            f"{contacts_sync}:{exp_ver}",
        )
    if (
        cid in (BASE_PERSON_ID, BASE_VEHICLE_ID, BUILTIN_VIP_ID, BUILTIN_WECHAT_ID)
        or cid in BUILTIN_PERSON_IDS
        or cid.startswith(BUILTIN_SERIES_PREFIX)
    ):
        deliv_row = conn.execute(
            "SELECT updated_at, record_count FROM user_cohorts WHERE id = ?",
            (DEFAULT_COHORT_ID,),
        ).fetchone()
        d_upd = str(deliv_row["updated_at"] or "") if deliv_row else ""
        d_cnt = int(deliv_row["record_count"] or 0) if deliv_row else 0
        return (cid, d_upd, d_cnt, "dynamic", last_sync, owners_sync, f"{contacts_sync}:{exp_ver}")

    row = conn.execute(
        "SELECT updated_at, record_count, cohort_mode, filter_rules_json FROM user_cohorts WHERE id = ?",
        (cid,),
    ).fetchone()
    if row is not None:
        return (
            cid,
            str(row["updated_at"] or ""),
            int(row["record_count"] or 0),
            f"{row['cohort_mode']}:{row['filter_rules_json']}",
            last_sync,
            owners_sync,
            f"{contacts_sync}:{exp_ver}",
        )
    return None


def get_cohort_records(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    region: str = "",
    store_code: str = "",
    q: str = "",
    limit: int = 0,
    offset: int = 0,
    host_header: str = "",
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    off = max(0, int(offset or 0))
    lim = max(0, int(limit or 0))

    # 内置/系统动态分群优先实时解析，绝不被任何历史影子行遮蔽
    dyn = next((s for s in _dynamic_specs(conn) if s["id"] == cid), None)
    if dyn is not None:
        meta = _dynamic_spec_to_summary(conn, dyn)
        et = dyn["entity_type"]
        if not region and not store_code and not q and lim > 0 and et != ENTITY_STORE:
            if et == ENTITY_PERSON:
                total = int(conn.execute(f"SELECT COUNT(*) FROM owner_profiles WHERE {dyn['where']}", dyn["params"]).fetchone()[0])
                sliced = _query_person_records_sql(
                    conn, dyn["where"], dyn["params"], cohort_id=cid, limit=lim, offset=off, host_header=host_header
                )
            else:
                from_sql = """
                    FROM vehicle_attribution v
                    LEFT JOIN canonical_stores s ON s.code = v.target_code
                    LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
                    LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
                """
                total = int(conn.execute(f"SELECT COUNT(*) {from_sql} WHERE {dyn['where']}", dyn["params"]).fetchone()[0])
                sliced = _query_vehicle_records_sql(
                    conn, dyn["where"], dyn["params"], cohort_id=cid, limit=lim, offset=off, host_header=host_header
                )
            return {
                "cohort_id": meta["id"],
                "name": meta["name"],
                "kind": meta["kind"],
                "entity_type": meta["entity_type"],
                "entity_label": meta["entity_label"],
                "cohort_mode": meta["cohort_mode"],
                "is_base": meta["is_base"],
                "is_default": meta["is_default"],
                "updated_at": meta["updated_at"],
                "delivery_headers": meta["delivery_headers"],
                "custom_headers": meta["custom_headers"],
                "total": total,
                "count": len(sliced),
                "offset": off,
                "limit": lim,
                "records": sliced,
            }
        if et == ENTITY_PERSON:
            all_recs = _query_person_records_sql(
                conn, dyn["where"], dyn["params"], cohort_id=cid, host_header=host_header
            )
        elif et == ENTITY_STORE:
            seg_slug = str(dyn.get("store_segment_slug") or "")
            allow_codes = None
            if seg_slug:
                allow_codes = {
                    str(r["store_code"]).upper()
                    for r in conn.execute("SELECT store_code FROM segment_stores WHERE segment_slug = ?", (seg_slug,))
                }
            all_recs = _strip_internal_record_flags(
                _query_store_records(
                    conn,
                    {"status": "active"},
                    cohort_id=cid,
                    store_codes_allow=allow_codes,
                    host_header=host_header,
                )
            )
        else:
            all_recs = _query_vehicle_records_sql(
                conn, dyn["where"], dyn["params"], cohort_id=cid, host_header=host_header
            )
    else:
        stored = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
        if stored is None:
            raise CohortNotFoundError("未找到对应用户分群")
        meta = _stored_cohort_to_summary(conn, dict(stored))
        if meta["cohort_mode"] == "filter":
            et = meta["entity_type"]
            merged_filters = dict(meta["filter_rules"])
            if region:
                merged_filters["region"] = region.strip()
            if store_code:
                merged_filters["store_code"] = store_code.strip()
            if q and not merged_filters.get("q"):
                merged_filters["q"] = q.strip()
            if et == ENTITY_PERSON:
                where, params = _person_filter_where_sql(merged_filters)
                if q and meta["filter_rules"].get("q"):
                    all_recs = _query_person_records_sql(conn, where, params, cohort_id=cid, host_header=host_header)
                else:
                    total = int(conn.execute(f"SELECT COUNT(*) FROM owner_profiles WHERE {where}", params).fetchone()[0])
                    sliced = _query_person_records_sql(
                        conn, where, params, cohort_id=cid, limit=lim, offset=off, host_header=host_header
                    )
                    return {
                        "cohort_id": meta["id"],
                        "name": meta["name"],
                        "kind": meta["kind"],
                        "entity_type": meta["entity_type"],
                        "entity_label": meta["entity_label"],
                        "cohort_mode": meta["cohort_mode"],
                        "is_base": meta["is_base"],
                        "is_default": meta["is_default"],
                        "updated_at": meta["updated_at"],
                        "delivery_headers": meta["delivery_headers"],
                        "custom_headers": meta["custom_headers"],
                        "total": total,
                        "count": len(sliced),
                        "offset": off,
                        "limit": lim,
                        "records": sliced,
                    }
            elif et == ENTITY_STORE:
                all_recs = _strip_internal_record_flags(
                    _query_store_records(conn, meta["filter_rules"], cohort_id=cid, host_header=host_header)
                )
            else:
                where, params = _vehicle_filter_where_sql(merged_filters)
                if q and meta["filter_rules"].get("q"):
                    all_recs = _query_vehicle_records_sql(conn, where, params, cohort_id=cid, host_header=host_header)
                else:
                    from_sql = """
                        FROM vehicle_attribution v
                        LEFT JOIN canonical_stores s ON s.code = v.target_code
                        LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
                        LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
                    """
                    total = int(conn.execute(f"SELECT COUNT(*) {from_sql} WHERE {where}", params).fetchone()[0])
                    sliced = _query_vehicle_records_sql(
                        conn, where, params, cohort_id=cid, limit=lim, offset=off, host_header=host_header
                    )
                    return {
                        "cohort_id": meta["id"],
                        "name": meta["name"],
                        "kind": meta["kind"],
                        "entity_type": meta["entity_type"],
                        "entity_label": meta["entity_label"],
                        "cohort_mode": meta["cohort_mode"],
                        "is_base": meta["is_base"],
                        "is_default": meta["is_default"],
                        "updated_at": meta["updated_at"],
                        "delivery_headers": meta["delivery_headers"],
                        "custom_headers": meta["custom_headers"],
                        "total": total,
                        "count": len(sliced),
                        "offset": off,
                        "limit": lim,
                        "records": sliced,
                    }
        elif not region and not store_code and not q and lim > 0:
            total = int(
                conn.execute("SELECT COUNT(*) FROM user_cohort_records WHERE cohort_id = ?", (cid,)).fetchone()[0]
            )
            sliced = _strip_internal_record_flags(
                _read_stored_cohort_records(
                    conn,
                    cid,
                    entity_type=meta["entity_type"],
                    is_default=meta["is_default"],
                    sql_limit=lim,
                    sql_offset=off,
                    host_header=host_header,
                )
            )
            return {
                "cohort_id": meta["id"],
                "name": meta["name"],
                "kind": meta["kind"],
                "entity_type": meta["entity_type"],
                "entity_label": meta["entity_label"],
                "cohort_mode": meta["cohort_mode"],
                "is_base": meta["is_base"],
                "is_default": meta["is_default"],
                "updated_at": meta["updated_at"],
                "delivery_headers": meta["delivery_headers"],
                "custom_headers": meta["custom_headers"],
                "total": total,
                "count": len(sliced),
                "offset": off,
                "limit": lim,
                "records": sliced,
            }
        else:
            all_recs = _strip_internal_record_flags(
                _read_stored_cohort_records(
                    conn,
                    cid,
                    entity_type=meta["entity_type"],
                    is_default=meta["is_default"],
                    host_header=host_header,
                )
            )

    filtered = all_recs
    if region:
        reg_key = region.strip()
        filtered = [r for r in filtered if r.get("region") == reg_key]
    if store_code:
        sc_key = store_code.strip().upper()
        filtered = [r for r in filtered if str(r.get("store_code") or "").upper() == sc_key]
    if q:
        ql = q.strip().lower()
        filtered = [
            r
            for r in filtered
            if (
                ql in str(r.get("owner_id") or "").lower()
                or ql in str(r.get("customer_name") or "").lower()
                or ql in str(r.get("phone") or "").lower()
                or ql in str(r.get("vin") or "").lower()
                or ql in str(r.get("plate") or "").lower()
                or ql in str(r.get("store_name") or "").lower()
                or ql in str(r.get("store_code") or "").lower()
                or ql in str(r.get("full_name") or "").lower()
                or ql in str(r.get("store_type") or "").lower()
                or ql in str(r.get("store_func") or "").lower()
                or ql in str(r.get("city") or "").lower()
                or ql in str(r.get("supervisor_name") or "").lower()
                or ql in str(r.get("series_name") or "").lower()
                or ql in str(r.get("model") or "").lower()
                or any(ql in str(v).lower() for v in (r.get("custom_fields") or {}).values())
            )
        ]

    total = len(filtered)
    sliced = filtered[off: off + lim] if lim > 0 else filtered[off:]
    return {
        "cohort_id": meta["id"],
        "name": meta["name"],
        "kind": meta["kind"],
        "entity_type": meta["entity_type"],
        "entity_label": meta["entity_label"],
        "cohort_mode": meta["cohort_mode"],
        "is_base": meta["is_base"],
        "is_default": meta["is_default"],
        "updated_at": meta["updated_at"],
        "delivery_headers": meta["delivery_headers"],
        "custom_headers": meta["custom_headers"],
        "total": total,
        "count": len(sliced),
        "offset": off,
        "limit": lim,
        "records": sliced,
    }


def get_cohort_detail(conn: sqlite3.Connection, cohort_id: str) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID

    # 内置/系统动态分群优先实时解析，绝不被任何历史影子行遮蔽
    dyn = next((s for s in _dynamic_specs(conn) if s["id"] == cid), None)
    if dyn is not None:
        meta = _dynamic_spec_to_summary(conn, dyn)
        et = meta["entity_type"]
        if et == ENTITY_PERSON:
            recs = _query_person_records_sql(conn, dyn["where"], dyn["params"], cohort_id=cid)
        elif et == ENTITY_STORE:
            seg_slug = str(dyn.get("store_segment_slug") or "")
            allow_codes = None
            if seg_slug:
                allow_codes = {
                    str(r["store_code"]).upper()
                    for r in conn.execute("SELECT store_code FROM segment_stores WHERE segment_slug = ?", (seg_slug,))
                }
            recs = _strip_internal_record_flags(
                _query_store_records(conn, {"status": "active"}, cohort_id=cid, store_codes_allow=allow_codes)
            )
        else:
            recs = _query_vehicle_records_sql(conn, dyn["where"], dyn["params"], cohort_id=cid)
        ca = meta["cross_analysis"]
    else:
        stored = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
        if stored is None:
            raise CohortNotFoundError("未找到对应用户分群")
        meta = _stored_cohort_to_summary(conn, dict(stored))
        et = meta["entity_type"]
        if meta["cohort_mode"] == "filter":
            if et == ENTITY_PERSON:
                where, params = _person_filter_where_sql(meta["filter_rules"])
                recs = _query_person_records_sql(conn, where, params, cohort_id=cid)
            elif et == ENTITY_STORE:
                recs = _query_store_records(conn, meta["filter_rules"], cohort_id=cid)
            else:
                where, params = _vehicle_filter_where_sql(meta["filter_rules"])
                recs = _query_vehicle_records_sql(conn, where, params, cohort_id=cid)
            ca = meta["cross_analysis"]
        else:
            recs = _read_stored_cohort_records(conn, cid, entity_type=et, is_default=meta["is_default"])
            tpl = meta.get("template") or {}
            st = meta.get("stats") or {}
            ca = compute_cross_analysis(
                et,
                recs,
                uploaded_total=int(st.get("total_rows") or len(recs)) if (not meta["is_default"] and et != ENTITY_STORE) else len(recs),
                columns=meta["custom_headers"],
                id_column=str(tpl.get("id_column") or tpl.get("vin_column") or ""),
            )
            _strip_internal_record_flags(recs)

    facet_keys = (
        "series_name",
        "data_type",
        "model",
        "aftersales_series",
        "region",
        "store_code",
        "delivery_store_code",
        "vip_level",
        "owner_type",
        "customer_type",
        "store_type",
        "store_func",
        "status",
        "province",
        "city",
        "supervisor_name",
        "tech_director",
        "tech_region",
    )
    counters: dict[str, Counter[str]] = {k: Counter() for k in facet_keys}
    store_names: dict[str, str] = {}
    for r in conn.execute("SELECT code, name, region FROM canonical_stores WHERE status='active'"):
        store_names[str(r["code"]).upper()] = str(r["name"])
        if r["region"]:
            counters["region"][str(r["region"])] += 0

    dyn_cols = list(meta["custom_headers"])
    seen_dyn = set(dyn_cols)
    dyn_counters: dict[str, Counter[str]] = {}
    dyn_samples: dict[str, list[str]] = {}

    for rec in recs:
        for fk in facet_keys:
            val = normalize_text(rec.get(fk))
            if not val:
                continue
            if fk in ("store_code", "delivery_store_code"):
                val = val.upper()
            counters[fk][val] += 1
        sc = str(rec.get("store_code") or "").upper()
        if sc and rec.get("store_name") and sc not in store_names:
            store_names[sc] = str(rec["store_name"])
        for col, vraw in (rec.get("custom_fields") or {}).items():
            cname = normalize_text(col)
            if not cname or is_pii_header(cname):
                continue
            if cname not in seen_dyn:
                seen_dyn.add(cname)
                dyn_cols.append(cname)
            val = normalize_text(vraw)
            if val:
                dyn_counters.setdefault(cname, Counter())[val] += 1
                bucket = dyn_samples.setdefault(cname, [])
                if len(bucket) < 200:
                    bucket.append(val)

    tpl = meta.get("template") or {}
    default_date_col = str(tpl.get("default_date_column") or ("交付时间" if meta["is_default"] else "")).strip()
    tpl_date_cols = set(tpl.get("date_columns") or [])
    dyn_prefix = meta["dynamic_prefix"]
    dyn_group = meta["dynamic_group"]
    if et == ENTITY_PERSON:
        base_defs = PERSON_FIELD_DEFS
    elif et == ENTITY_STORE:
        base_defs = STORE_FIELD_DEFS
    else:
        base_defs = BASE_FIELD_DEFS

    fields_out: list[dict[str, Any]] = []
    for fdef in base_defs:
        item = dict(fdef, dynamic=False)
        if fdef["key"] == "delivery_date" and not meta["is_default"] and default_date_col:
            item["label"] = f"主日期（{default_date_col}）"
        opts: list[dict[str, Any]] = []
        if fdef["key"] in counters:
            for val, cnt in counters[fdef["key"]].most_common(200):
                if fdef["key"] in ("store_code", "delivery_store_code") and val in store_names:
                    lbl = f"{val} · {store_names[val]}"
                elif fdef["key"] == "owner_type":
                    lbl = OWNER_TYPE_LABELS.get(val, val)
                else:
                    lbl = val
                opts.append({"value": val, "label": lbl, "count": cnt})
        item["options"] = opts
        item["distinct_count"] = len(opts)
        fields_out.append(item)

    date_fields_out = (
        [{"value": "delivery_date", "label": "交付日期"}]
        if meta["is_default"]
        else ([{"value": "delivery_date", "label": f"主日期 · {default_date_col}"}] if default_date_col else [])
    )

    for col in dyn_cols:
        ccnt = dyn_counters.get(col) or Counter()
        ctype = _infer_column_type(col, dyn_samples.get(col) or [])
        if col in tpl_date_cols:
            ctype = "date"
        if ctype == "date":
            if col != default_date_col:
                date_fields_out.append({"value": f"{dyn_prefix}{col}", "label": f"{'交付明细' if meta['is_default'] else '自定义表'} · {col}"})
            day_cnt: Counter[str] = Counter()
            for rv, c in ccnt.items():
                pd = parse_portal_datetime(rv)
                day_cnt[pd.isoformat() if pd else rv] += c
            opts = [{"value": v, "label": v, "count": c} for v, c in sorted(day_cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:60]]
            distinct = len(day_cnt)
        else:
            opts = [{"value": v, "label": v, "count": c} for v, c in ccnt.most_common(100)]
            distinct = len(ccnt)
        fields_out.append({
            "key": f"{dyn_prefix}{col}",
            "label": col,
            "group": dyn_group,
            "type": ctype,
            "dynamic": True,
            "options": opts,
            "distinct_count": distinct,
        })

    if not date_fields_out:
        if et == ENTITY_STORE:
            date_fields_out = [{"value": "joined_at", "label": "入网时间"}]
        else:
            date_fields_out = [{"value": "delivery_date", "label": "最近交付日期" if et == ENTITY_PERSON else "交付日期"}]

    detail = dict(meta)
    detail["record_count"] = len(recs)
    detail["delivery_headers"] = dyn_cols
    detail["custom_headers"] = dyn_cols
    detail["fields"] = fields_out
    detail["date_fields"] = date_fields_out
    detail["cross_analysis"] = ca
    if et == ENTITY_STORE:
        detail["store_codes"] = [r["store_code"] for r in recs if r.get("store_code")]
    return detail


def get_entity_cohort_memberships(
    conn: sqlite3.Connection,
    *,
    owner_id: str = "",
    vins: list[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """查询指定车主与/或关联车辆命中的所有用户分群标签（供人/车专属详情页展示直达）。"""
    ensure_cohorts_ready(conn)
    oid = str(owner_id or "").strip()
    clean_vins = sorted({str(v or "").strip().upper() for v in (vins or ()) if str(v or "").strip()})

    memberships: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(cid: str, name: str, et: str, mode: str) -> None:
        if cid in seen:
            return
        seen.add(cid)
        memberships.append({
            "id": cid,
            "name": name,
            "entity_type": et,
            "entity_label": ENTITY_META[et]["entity_label"],
            "cohort_mode": mode,
            "is_base": mode == "base",
            "url": f"/cohorts?entity_type={et}&cohort_id={quote(cid, safe='')}",
        })

    if oid:
        op = conn.execute(
            "SELECT owner_id, vip_level, owner_type, linked_group_count FROM owner_profiles WHERE owner_id = ?",
            (oid,),
        ).fetchone()
        if op is not None:
            _add(BASE_PERSON_ID, "车主档案", ENTITY_PERSON, "base")
            if str(op["vip_level"] or ""):
                _add(BUILTIN_PERSON_VIP_ID, "VIP 车主", ENTITY_PERSON, "builtin")
            if int(op["linked_group_count"] or 0) > 0:
                _add(BUILTIN_PERSON_WECHAT_ID, "企微在群车主", ENTITY_PERSON, "builtin")
            if str(op["owner_type"] or "") == "multi_car":
                _add(BUILTIN_PERSON_MULTI_ID, "复购多车车主", ENTITY_PERSON, "builtin")
            if str(op["owner_type"] or "") == "fleet":
                _add(BUILTIN_PERSON_FLEET_ID, "集团大客户", ENTITY_PERSON, "builtin")

            # 动态筛选分群（人）
            for cr in conn.execute(
                "SELECT id, name, filter_rules_json FROM user_cohorts WHERE entity_type = 'person' AND cohort_mode = 'filter'"
            ):
                try:
                    fr = normalize_filter_rules(ENTITY_PERSON, json.loads(cr["filter_rules_json"] or "{}"))
                except (ValueError, CohortValidationError):
                    fr = {}
                where, params = _person_filter_where_sql(fr)
                hit = conn.execute(
                    f"SELECT 1 FROM owner_profiles WHERE owner_id = ? AND ({where}) LIMIT 1",
                    [oid, *params],
                ).fetchone()
                if hit:
                    _add(str(cr["id"]), str(cr["name"]), ENTITY_PERSON, "filter")

        # 上传分群（人）
        for cr in conn.execute(
            """
            SELECT DISTINCT uc.id, uc.name, uc.cohort_mode
            FROM user_cohort_records r
            JOIN user_cohorts uc ON uc.id = r.cohort_id
            WHERE uc.entity_type = 'person' AND r.owner_id = ?
            """,
            (oid,),
        ):
            _add(str(cr["id"]), str(cr["name"]), ENTITY_PERSON, str(cr["cohort_mode"] or "upload"))

    if clean_vins:
        ph = ",".join("?" for _ in clean_vins)
        v_rows = conn.execute(
            f"""
            SELECT v.vin, v.series, v.vip_level, v.data_type,
                   COALESCE(op_o.linked_group_count, 0) AS o_grp,
                   COALESCE(op_u.linked_group_count, 0) AS u_grp
            FROM vehicle_attribution v
            LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
            LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
            WHERE v.vin IN ({ph})
            """,
            clean_vins,
        ).fetchall()
        if v_rows:
            _add(BASE_VEHICLE_ID, "车辆档案", ENTITY_VEHICLE, "base")
            has_vip = any(str(v["vip_level"] or "") and str(v["data_type"] or "") not in owners.NON_CUSTOMER_DATA_TYPES for v in v_rows)
            has_grp = any((int(v["o_grp"] or 0) > 0 or int(v["u_grp"] or 0) > 0) and str(v["data_type"] or "") not in owners.NON_CUSTOMER_DATA_TYPES for v in v_rows)
            if has_vip:
                _add(BUILTIN_VIP_ID, "VIP 车辆", ENTITY_VEHICLE, "builtin")
            if has_grp:
                _add(BUILTIN_WECHAT_ID, "企微在群车辆", ENTITY_VEHICLE, "builtin")
            for v in v_rows:
                ser = str(v["series"] or "").strip()
                if ser and str(v["data_type"] or "") not in owners.NON_CUSTOMER_DATA_TYPES:
                    _add(_series_cohort_id(ser), f"{ser} 车辆", ENTITY_VEHICLE, "builtin")

            # 动态筛选分群（车）
            for cr in conn.execute(
                "SELECT id, name, filter_rules_json FROM user_cohorts WHERE entity_type = 'vehicle' AND cohort_mode = 'filter'"
            ):
                try:
                    fr = normalize_filter_rules(ENTITY_VEHICLE, json.loads(cr["filter_rules_json"] or "{}"))
                except (ValueError, CohortValidationError):
                    fr = {}
                where, params = _vehicle_filter_where_sql(fr)
                hit = conn.execute(
                    f"""
                    SELECT 1
                    FROM vehicle_attribution v
                    LEFT JOIN canonical_stores s ON s.code = v.target_code
                    LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
                    LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
                    WHERE v.vin IN ({ph}) AND ({where})
                    LIMIT 1
                    """,
                    [*clean_vins, *params],
                ).fetchone()
                if hit:
                    _add(str(cr["id"]), str(cr["name"]), ENTITY_VEHICLE, "filter")

        # 已落库车分群（包含 default-delivery 与自定义上传车分群）
        for cr in conn.execute(
            f"""
            SELECT DISTINCT uc.id, uc.name, uc.cohort_mode
            FROM user_cohort_records r
            JOIN user_cohorts uc ON uc.id = r.cohort_id
            WHERE uc.entity_type = 'vehicle' AND r.vin IN ({ph})
            """,
            clean_vins,
        ):
            _add(str(cr["id"]), str(cr["name"]), ENTITY_VEHICLE, str(cr["cohort_mode"] or "upload"))

    return memberships


# -------------------- 预检 / 创建 / 导入 / 编辑 / 删除 / 模板导出 --------------------


def inspect_upload(
    conn: sqlite3.Connection,
    *,
    custom_path: Path,
    relation_path: Path | None = None,
    entity_type: str = ENTITY_VEHICLE,
    sheet_name: str | None = None,
    header_row: int | None = None,
    id_column: str | None = None,
    vin_column: str | None = None,
    default_date_column: str | None = None,
    dedupe_mode: str = "vin",
    record_key_column: str | None = None,
) -> dict[str, Any]:
    et = normalize_entity_type(entity_type, strict=True)
    em = entity_meta(et)
    sheet_names, selected_sheet, rows = _read_tabular_file(Path(custom_path), sheet_name=sheet_name)
    if not rows:
        raise CohortValidationError("上传的数据文件为空")
    h_row = int(header_row) if header_row and int(header_row) >= 1 else _detect_header_row(rows)
    if h_row > len(rows):
        raise CohortValidationError(f"表头行号 {h_row} 超出表格总行数 {len(rows)}")
    idx = _header_map(rows[h_row - 1])
    if not idx:
        raise CohortValidationError("未识别到有效表头列，请检查文件第一行是否为列名")
    if et == ENTITY_VEHICLE and all(m in idx for m in RELATION_HEADER_MARKERS) and "客户车辆关系" in selected_sheet:
        raise CohortValidationError("上传的名单表疑似为客户车辆关系表，请核对文件位置")

    all_headers = list(idx.keys())
    kept_columns: list[str] = []
    skipped_pii: list[str] = []
    for h in all_headers:
        if is_pii_header(h):
            skipped_pii.append(h)
        else:
            kept_columns.append(h)

    data_rows = [r for r in rows[h_row:] if r and any(str(c or "").strip() for c in r)]

    req_id_col = (id_column or vin_column or "").strip()
    if req_id_col and req_id_col not in idx:
        req_id_col = ""

    match_mode = "vin"
    store_resolver = _load_store_resolver(conn) if et == ENTITY_STORE else None
    if et == ENTITY_PERSON:
        detected_id, match_mode = _detect_person_id_column(all_headers, data_rows, idx)
        if req_id_col:
            detected_id = req_id_col
            if req_id_col.lower() in PHONE_HEADER_EXACT or PHONE_HEADER_HINT_RE.search(req_id_col):
                match_mode = "phone"
            else:
                match_mode = "owner_id"
    elif et == ENTITY_STORE:
        detected_id, match_mode = _detect_store_id_column(all_headers, data_rows, idx, resolver=store_resolver)
        if req_id_col:
            detected_id = req_id_col
            if req_id_col.lower() in STORE_NAME_HEADER_EXACT or STORE_NAME_HEADER_HINT_RE.search(req_id_col):
                match_mode = "store_name"
            else:
                match_mode = "store_code"
    else:
        detected_id = req_id_col or _detect_vin_column(all_headers, data_rows, idx)
        match_mode = "vin"

    col_types: dict[str, str] = {}
    date_columns: list[str] = []
    for h in kept_columns:
        ci = idx[h]
        vals = [_format_cell_value(r[ci] if ci < len(r) else None) for r in data_rows[:300]]
        ctype = _infer_column_type(h, vals)
        col_types[h] = ctype
        if ctype == "date":
            date_columns.append(h)

    rec_date = _pick_default_date_column(date_columns)
    use_date = (default_date_column if default_date_column is not None else rec_date).strip()
    if use_date and use_date not in all_headers:
        use_date = rec_date
    rec_key = _pick_record_key_column(kept_columns, detected_id)

    # 与底表交叉分析预览
    preview_records: list[dict[str, Any]] = []
    unique_ids: set[str] = set()
    matched_count = 0
    if et == ENTITY_PERSON:
        db_owners = _load_db_owners(conn)
        by_id = db_owners["by_id"]
        by_phone = db_owners["by_phone"]
        by_phash = db_owners["by_phone_hash"]
        rel_source = "车主实体"
        if detected_id and detected_id in idx:
            ki = idx[detected_id]
            for r in data_rows:
                raw_k = _format_cell_value(r[ki] if ki < len(r) else None)
                if not raw_k:
                    continue
                resolved_oid = ""
                if raw_k in by_id:
                    resolved_oid = raw_k
                else:
                    np = owners.normalize_phone(raw_k)
                    if np:
                        resolved_oid = by_phone.get(np, "") or by_phash.get(owners.hash_phone(np), "")
                dedup_k = resolved_oid or raw_k
                if dedup_k in unique_ids:
                    continue
                unique_ids.add(dedup_k)
                base_o = by_id.get(resolved_oid) if resolved_oid else None
                cf = {
                    h: privacy.mask_field_value(h, _format_cell_value(r[idx[h]] if idx[h] < len(r) else None))
                    for h in kept_columns
                }
                cf = {k: v for k, v in cf.items() if v}
                if base_o is not None:
                    matched_count += 1
                    preview_records.append({**base_o, "phone": privacy.mask_phone(base_o.get("phone") or ""), "custom_fields": cf, "_base_matched": True})
                else:
                    preview_records.append({"owner_id": privacy.mask_sensitive_text(raw_k), "custom_fields": cf, "_base_matched": False})
    elif et == ENTITY_STORE:
        resolver_s = store_resolver or _load_store_resolver(conn)
        all_stores_map = {str(s["code"]).upper(): s for s in ops.list_stores(conn, status="all")}
        rel_source = "门店实体"
        sname_fallback_col = next((h for h in all_headers if h != detected_id and (h.lower() in STORE_NAME_HEADER_EXACT or STORE_NAME_HEADER_HINT_RE.search(h))), "")
        if detected_id and detected_id in idx:
            ki = idx[detected_id]
            sni = idx[sname_fallback_col] if sname_fallback_col and sname_fallback_col in idx else None
            for r in data_rows:
                raw_k = _format_cell_value(r[ki] if ki < len(r) else None)
                if not raw_k:
                    continue
                extra_sn = _format_cell_value(r[sni] if (sni is not None and sni < len(r)) else None) if sni is not None else ""
                if match_mode == "store_name":
                    sc, sn, reg = _resolve_store(resolver_s, store_name=raw_k)
                    if not sc or sc not in all_stores_map:
                        sc, sn, reg = _resolve_store(resolver_s, store_code=raw_k, store_name=raw_k)
                else:
                    sc, sn, reg = _resolve_store(resolver_s, store_code=raw_k, store_name=extra_sn or raw_k)
                st_hit = all_stores_map.get(sc) if sc else None
                dedup_k = st_hit["code"] if st_hit is not None else raw_k.upper()
                if dedup_k in unique_ids:
                    continue
                unique_ids.add(dedup_k)
                cf = {
                    h: privacy.mask_field_value(h, _format_cell_value(r[idx[h]] if idx[h] < len(r) else None))
                    for h in kept_columns
                }
                cf = {k: v_val for k, v_val in cf.items() if v_val}
                if st_hit is not None:
                    matched_count += 1
                    preview_records.append(_format_store_cohort_record(st_hit, cohort_id="", custom_fields=cf, base_matched=True))
                else:
                    preview_records.append(
                        _format_store_cohort_record(
                            {"record_key": privacy.mask_sensitive_text(raw_k), "code": "", "name": privacy.mask_sensitive_text(raw_k), "status": ""},
                            cohort_id="",
                            custom_fields=cf,
                            base_matched=False,
                        )
                    )
    else:
        if relation_path is not None:
            rel_records, _ = parse_relation_xlsx(Path(relation_path))
            rel_source = Path(relation_path).name
            db_rel = _load_db_relations(conn)
        else:
            rel_records = _load_db_relations(conn)
            db_rel = rel_records
            rel_source = "车辆实体"
        if detected_id and detected_id in idx:
            vi = idx[detected_id]
            for r in data_rows:
                v = str(r[vi] if vi < len(r) else "" or "").strip().upper()
                if not v or v in unique_ids:
                    continue
                unique_ids.add(v)
                cf = {
                    h: privacy.mask_field_value(h, _format_cell_value(r[idx[h]] if idx[h] < len(r) else None))
                    for h in kept_columns
                }
                cf = {k: v_val for k, v_val in cf.items() if v_val}
                rel_hit = rel_records.get(v) or db_rel.get(v)
                if rel_hit is not None:
                    matched_count += 1
                    merged_hit = {**(db_rel.get(v) or {}), **rel_hit}
                    merged_hit["phone"] = privacy.mask_phone(merged_hit.get("phone") or "")
                    preview_records.append({**merged_hit, "custom_fields": cf, "_base_matched": True})
                else:
                    preview_records.append({"vin": v, "custom_fields": cf, "_base_matched": False})

    unmatched_count = max(0, len(unique_ids) - matched_count)
    ca = compute_cross_analysis(
        et,
        preview_records,
        uploaded_total=len(unique_ids),
        matched_count=matched_count,
        unmatched_count=unmatched_count,
        columns=kept_columns,
        id_column=detected_id,
    )

    preview_cols = kept_columns[:8]
    sample_rows = [
        {h: privacy.mask_field_value(h, _format_cell_value(r[idx[h]] if idx[h] < len(r) else None)) for h in preview_cols}
        for r in data_rows[:3]
    ]

    return {
        **em,
        "sheet_names": sheet_names,
        "selected_sheet": selected_sheet,
        "header_row": h_row,
        "total_rows": len(data_rows),
        "all_headers": all_headers,
        "columns": kept_columns,
        "skipped_pii_columns": skipped_pii,
        "column_types": col_types,
        "date_columns": date_columns,
        "match_mode": match_mode,
        "recommended_id_column": detected_id,
        "selected_id_column": detected_id,
        "recommended_vin_column": detected_id,
        "selected_vin_column": detected_id,
        "recommended_date_column": rec_date,
        "selected_date_column": use_date,
        "recommended_record_key_column": rec_key,
        "unique_id_count": len(unique_ids),
        "matched_base_count": matched_count,
        "unmatched_base_count": unmatched_count,
        "match_rate": ca["match_rate"],
        "unique_vin_count": len(unique_ids),
        "matched_relation_vins": matched_count,
        "relation_source": rel_source,
        "dedupe_mode": "multi" if dedupe_mode == "multi" else "vin",
        "record_key_column": (record_key_column or rec_key or "").strip(),
        "sample_columns": preview_cols,
        "sample_rows": sample_rows,
        "cross_analysis": ca,
    }


def _extract_tabular_records(
    custom_path: Path,
    *,
    template: dict[str, Any],
    allowed_columns: list[str] | None = None,
) -> dict[str, Any]:
    et = normalize_entity_type(template.get("entity_type"), default=ENTITY_VEHICLE)
    sheet_name = str(template.get("sheet_name") or "").strip() or None
    h_row = int(template.get("header_row") or 1)
    id_col = str(template.get("id_column") or template.get("vin_column") or "").strip()
    date_col = str(template.get("default_date_column") or "").strip()
    dedupe_mode = "multi" if str(template.get("dedupe_mode") or "vin") == "multi" else "vin"
    key_col = str(template.get("record_key_column") or "").strip()

    _, selected_sheet, rows = _read_tabular_file(Path(custom_path), sheet_name=sheet_name)
    if not rows:
        raise CohortValidationError("上传的数据文件为空")
    if h_row > len(rows):
        h_row = _detect_header_row(rows)
    idx = _header_map(rows[h_row - 1])

    match_mode = str(template.get("match_mode") or ("vin" if et == ENTITY_VEHICLE else ("store_code" if et == ENTITY_STORE else "owner_id")))
    if not id_col or id_col not in idx:
        if et == ENTITY_PERSON:
            detected, match_mode = _detect_person_id_column(list(idx.keys()), rows[h_row:], idx)
            if not detected:
                raise CohortValidationError(f"上传的数据表缺少客户编号或联系电话列「{id_col or '客户编号'}」")
            id_col = detected
        elif et == ENTITY_STORE:
            detected, match_mode = _detect_store_id_column(list(idx.keys()), rows[h_row:], idx)
            if not detected:
                raise CohortValidationError(f"上传的数据表缺少门店编码或门店名称列「{id_col or '门店编码'}」")
            id_col = detected
        else:
            detected = _detect_vin_column(list(idx.keys()), rows[h_row:], idx)
            if not detected:
                raise CohortValidationError(f"上传的数据表缺少 VIN 关联列「{id_col or 'VIN'}」")
            id_col = detected
            match_mode = "vin"
    if date_col and date_col not in idx:
        date_col = ""

    file_kept_headers: list[str] = []
    skipped_pii: list[str] = []
    for h in idx:
        if is_pii_header(h):
            skipped_pii.append(h)
        else:
            file_kept_headers.append(h)

    tpl_cols = list(allowed_columns if allowed_columns is not None else (template.get("columns") or file_kept_headers))
    tpl_cols = [c for c in tpl_cols if not is_pii_header(c)]
    tpl_set = set(tpl_cols)
    file_set = set(file_kept_headers)
    missing_cols = [c for c in tpl_cols if c not in file_set]
    new_cols = [c for c in file_kept_headers if c not in tpl_set]
    active_cols = [c for c in tpl_cols if c in file_set]

    data_rows = [r for r in rows[h_row:] if r and any(str(c or "").strip() for c in r)]
    id_i = idx[id_col]
    di = idx[date_col] if date_col and date_col in idx else None
    ki = idx[key_col] if key_col and key_col in idx else None

    store_code_col = next((h for h in idx if h.strip().lower() in STORE_CODE_HEADER_EXACT or STORE_CODE_HEADER_HINT_RE.search(h)), "")
    store_name_col = next((h for h in idx if h.strip().lower() in STORE_NAME_HEADER_EXACT or STORE_NAME_HEADER_HINT_RE.search(h)), "")
    series_col = next((h for h in ("车系名称", "车系", "售后车系", "series_name", "series") if h in idx), "")
    model_col = next((h for h in ("车型名称", "车型", "销售车型", "model") if h in idx), "")
    plate_col = next((h for h in ("车牌号", "车牌", "plate") if h in idx), "")
    dtype_col = next((h for h in ("数据类型", "车辆类型", "车辆性质", "data_type") if h in idx), "")
    name_col = next((h for h in idx if h.strip().lower() in NAME_HEADER_EXACT), "")
    phone_col = next((h for h in idx if h.strip().lower() in PHONE_HEADER_EXACT), "")

    parsed_rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    id_seq: dict[str, int] = {}
    duplicates = 0
    skipped_no_date = 0
    empty_id = 0

    for r in data_rows:
        raw_id = _format_cell_value(r[id_i] if id_i < len(r) else None)
        if et == ENTITY_VEHICLE:
            raw_id = raw_id.upper()
        if not raw_id:
            empty_id += 1
            continue
        day: date | None = None
        if di is not None:
            day = parse_portal_datetime(r[di] if di < len(r) else None)
            if day is None:
                skipped_no_date += 1
                continue
        if dedupe_mode != "multi":
            if raw_id in seen_ids:
                duplicates += 1
                continue
            seen_ids.add(raw_id)
            rkey = raw_id
        else:
            id_seq[raw_id] = id_seq.get(raw_id, 0) + 1
            raw_k = _format_cell_value(r[ki] if (ki is not None and ki < len(r)) else None) if ki is not None else ""
            cand = f"{raw_id}#{raw_k}" if raw_k else f"{raw_id}#{id_seq[raw_id]}"
            if cand in seen_keys:
                cand = f"{cand}#{id_seq[raw_id]}"
            seen_keys.add(cand)
            rkey = cand

        fields: dict[str, str] = {}
        for col in active_cols:
            ci = idx[col]
            fv = _format_cell_value(r[ci] if ci < len(r) else None)
            if fv:
                fields[col] = fv

        def _opt(col_name: str) -> str:
            if not col_name:
                return ""
            ci = idx[col_name]
            return _format_cell_value(r[ci] if ci < len(r) else None)

        parsed_rows.append({
            "raw_id": raw_id,
            "vin": raw_id if et == ENTITY_VEHICLE else "",
            "record_key": rkey,
            "date": day.isoformat() if day else "",
            "fields": fields,
            "inline_store_code": _opt(store_code_col).upper(),
            "inline_store_name": _opt(store_name_col),
            "inline_series": _opt(series_col),
            "inline_model": _opt(model_col),
            "inline_plate": _opt(plate_col),
            "inline_data_type": _opt(dtype_col),
            "inline_name": _opt(name_col),
            "inline_phone": _opt(phone_col),
        })

    new_col_types: dict[str, str] = {}
    new_date_cols: list[str] = []
    for col in new_cols:
        ci = idx[col]
        vals = [_format_cell_value(r[ci] if ci < len(r) else None) for r in data_rows[:200]]
        ct = _infer_column_type(col, vals)
        new_col_types[col] = ct
        if ct == "date":
            new_date_cols.append(col)

    return {
        "entity_type": et,
        "selected_sheet": selected_sheet,
        "id_column": id_col,
        "vin_column": id_col,
        "match_mode": match_mode,
        "default_date_column": date_col,
        "rows": parsed_rows,
        "active_columns": active_cols,
        "missing_columns": missing_cols,
        "new_columns": new_cols,
        "new_column_types": new_col_types,
        "new_date_columns": new_date_cols,
        "skipped_pii_columns": skipped_pii,
        "duplicates": duplicates,
        "skipped_no_date": skipped_no_date,
        "empty_vin": empty_id,
        "empty_id": empty_id,
        "total_rows": len(data_rows),
    }


def _enrich_and_merge_rows(
    conn: sqlite3.Connection,
    parsed: dict[str, Any],
    *,
    relation_path: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    et = normalize_entity_type(parsed.get("entity_type"), default=ENTITY_VEHICLE)
    resolver = _load_store_resolver(conn)

    if et == ENTITY_STORE:
        all_stores_map = {str(s["code"]).upper(): s for s in ops.list_stores(conn, status="all")}
        rel_source = "门店实体"
        match_mode = str(parsed.get("match_mode") or "store_code")
        merged_s: list[dict[str, Any]] = []
        matched_s = 0
        unmatched_s = 0
        seen_s: set[str] = set()
        extra_dups_s = 0
        is_multi_s = any("#" in str(r.get("record_key") or "") for r in parsed["rows"])

        for row in parsed["rows"]:
            raw_id = str(row["raw_id"] or "").strip()
            inline_sc = str(row.get("inline_store_code") or "").strip().upper()
            inline_sn = str(row.get("inline_store_name") or "").strip()
            if match_mode == "store_name":
                sc, sn, reg = _resolve_store(resolver, store_code=inline_sc, store_name=raw_id or inline_sn)
                if not sc or sc not in all_stores_map:
                    sc, sn, reg = _resolve_store(resolver, store_code=raw_id.upper(), store_name=raw_id)
            else:
                sc, sn, reg = _resolve_store(resolver, store_code=raw_id.upper(), store_name=inline_sn or raw_id)
            st_hit = all_stores_map.get(sc) if sc else None
            dedup_key = st_hit["code"] if st_hit is not None else privacy.mask_sensitive_text(raw_id)
            if not is_multi_s:
                if dedup_key in seen_s:
                    extra_dups_s += 1
                    continue
                seen_s.add(dedup_key)
            masked_fields = _clean_sparse_fields(row["fields"])
            if st_hit is not None:
                matched_s += 1
                rec = _format_store_cohort_record(st_hit, cohort_id="", custom_fields=masked_fields, base_matched=True)
                rec["record_key"] = st_hit["code"] if not is_multi_s else privacy.mask_sensitive_text(row["record_key"])
                merged_s.append(rec)
            else:
                unmatched_s += 1
                safe_raw = privacy.mask_sensitive_text(raw_id)
                merged_s.append(
                    _format_store_cohort_record(
                        {
                            "record_key": safe_raw if not is_multi_s else privacy.mask_sensitive_text(row["record_key"]),
                            "code": inline_sc if match_mode == "store_name" else (raw_id.upper() if re.fullmatch(r"[A-Za-z0-9_-]{3,24}", raw_id) else ""),
                            "name": privacy.mask_sensitive_text(inline_sn or safe_raw),
                            "region": reg,
                            "status": "",
                        },
                        cohort_id="",
                        custom_fields=masked_fields,
                        base_matched=False,
                    )
                )

        ca_s = compute_cross_analysis(
            ENTITY_STORE,
            merged_s,
            uploaded_total=len(merged_s),
            matched_count=matched_s,
            unmatched_count=unmatched_s,
            columns=parsed["active_columns"],
            id_column=parsed["id_column"],
        )
        stats_s = {
            "entity_type": ENTITY_STORE,
            "total_rows": parsed["total_rows"],
            "imported": len(merged_s),
            "matched": len(merged_s),
            "matched_relations": matched_s,
            "unmatched_relations": unmatched_s,
            "store_matched": matched_s,
            "duplicates": parsed["duplicates"] + extra_dups_s,
            "skipped_no_date": parsed["skipped_no_date"],
            "empty_vin": parsed["empty_id"],
            "empty_id": parsed["empty_id"],
            "columns": parsed["active_columns"],
            "new_columns": parsed["new_columns"],
            "missing_columns": parsed["missing_columns"],
            "skipped_pii_columns": parsed["skipped_pii_columns"],
            "cross_analysis": ca_s,
        }
        return merged_s, stats_s, rel_source

    if et == ENTITY_PERSON:
        db_owners = _load_db_owners(conn)
        by_id = db_owners["by_id"]
        by_phone = db_owners["by_phone"]
        by_phash = db_owners["by_phone_hash"]
        rel_source = "车主实体"

        merged: list[dict[str, Any]] = []
        matched_rel = 0
        unmatched_rel = 0
        store_matched = 0
        seen_resolved: set[str] = set()
        extra_dups = 0
        is_multi = any("#" in str(r.get("record_key") or "") for r in parsed["rows"])

        for row in parsed["rows"]:
            raw_id = str(row["raw_id"] or "").strip()
            resolved_oid = ""
            if raw_id in by_id:
                resolved_oid = raw_id
            else:
                for cand in (raw_id, row["inline_phone"]):
                    np = owners.normalize_phone(cand)
                    if np:
                        hit = by_phone.get(np, "") or by_phash.get(owners.hash_phone(np), "")
                        if hit:
                            resolved_oid = hit
                            break
            base_o = by_id.get(resolved_oid) if resolved_oid else None
            safe_raw_id = privacy.mask_sensitive_text(raw_id)
            final_oid = resolved_oid or safe_raw_id
            if not is_multi:
                if final_oid in seen_resolved:
                    extra_dups += 1
                    continue
                seen_resolved.add(final_oid)

            if base_o is not None:
                matched_rel += 1
            else:
                unmatched_rel += 1
                base_o = {}

            sc, sn, reg = _resolve_store(
                resolver,
                store_code=base_o.get("store_code") or row["inline_store_code"],
                store_name=base_o.get("store_name") or row["inline_store_name"],
            )
            reg = reg or str(base_o.get("region") or "")
            if sc in resolver["active"]:
                store_matched += 1
            dt = str(base_o.get("data_type") or row["inline_data_type"] or "")
            ser = str(base_o.get("series_name") or row["inline_series"] or "")
            as_ser = str(base_o.get("aftersales_series") or "") or ser
            rkey = final_oid if not is_multi else privacy.mask_sensitive_text(row["record_key"])
            masked_fields = _clean_sparse_fields(row["fields"])
            merged.append({
                "owner_id": final_oid,
                "customer_name": privacy.mask_sensitive_text(str(base_o.get("customer_name") or row["inline_name"] or "")),
                "phone": privacy.mask_phone(base_o.get("phone") or row["inline_phone"] or ""),
                "vin": str(base_o.get("vin") or "").upper(),
                "record_key": rkey,
                "delivery_date": row["date"] or str(base_o.get("delivery_date") or ""),
                "plate": str(base_o.get("plate") or row["inline_plate"] or ""),
                "series_name": ser,
                "aftersales_series": as_ser,
                "model": str(base_o.get("model") or row["inline_model"] or ""),
                "data_type": dt,
                "is_test_drive": dt in owners.NON_CUSTOMER_DATA_TYPES,
                "store_code": sc,
                "store_name": privacy.mask_sensitive_text(sn),
                "delivery_store_code": str(base_o.get("delivery_store_code") or ""),
                "delivery_store": privacy.mask_sensitive_text(str(base_o.get("delivery_store") or "")),
                "region": reg,
                "vip_level": str(base_o.get("vip_level") or ""),
                "owner_type": str(base_o.get("owner_type") or ""),
                "customer_type": str(base_o.get("customer_type") or ""),
                "vehicle_count": int(base_o.get("vehicle_count") or 0),
                "in_group": bool(base_o.get("in_group")),
                "custom_fields": masked_fields,
                "_base_matched": bool(base_o),
            })

        ca = compute_cross_analysis(
            ENTITY_PERSON,
            merged,
            uploaded_total=len(merged),
            matched_count=matched_rel,
            unmatched_count=unmatched_rel,
            columns=parsed["active_columns"],
            id_column=parsed["id_column"],
        )
        stats = {
            "entity_type": ENTITY_PERSON,
            "total_rows": parsed["total_rows"],
            "imported": len(merged),
            "matched": len(merged),
            "matched_relations": matched_rel,
            "unmatched_relations": unmatched_rel,
            "store_matched": store_matched,
            "duplicates": parsed["duplicates"] + extra_dups,
            "skipped_no_date": parsed["skipped_no_date"],
            "empty_vin": parsed["empty_id"],
            "empty_id": parsed["empty_id"],
            "columns": parsed["active_columns"],
            "new_columns": parsed["new_columns"],
            "missing_columns": parsed["missing_columns"],
            "skipped_pii_columns": parsed["skipped_pii_columns"],
            "cross_analysis": ca,
        }
        return merged, stats, rel_source

    db_rel = _load_db_relations(conn)
    rel_dups = 0
    explicit_rel: dict[str, dict[str, str]] | None = None
    if relation_path is not None:
        explicit_rel, rel_dups = parse_relation_xlsx(Path(relation_path))
        rel_source = Path(relation_path).name
    else:
        rel_source = "车辆实体"

    merged = []
    matched_rel = 0
    unmatched_rel = 0
    store_matched = 0

    for row in parsed["rows"]:
        vin = row["vin"]
        if explicit_rel is not None:
            rel = explicit_rel.get(vin)
            if rel is None:
                unmatched_rel += 1
                continue
            matched_rel += 1
            base_rel = db_rel.get(vin) or {}
            sc, sn, reg = _resolve_store(
                resolver,
                store_code=rel.get("store_code") or base_rel.get("store_code", ""),
                store_name=rel.get("store_name") or base_rel.get("store_name", ""),
                fallback_target_code=base_rel.get("store_code", ""),
            )
            dsc = rel.get("delivery_store_code") or base_rel.get("delivery_store_code", "")
            dsn = rel.get("delivery_store") or base_rel.get("delivery_store", "")
            plate = rel.get("plate") or base_rel.get("plate") or row["inline_plate"]
            series_name = rel.get("series_name") or base_rel.get("series_name") or row["inline_series"]
            as_series = rel.get("aftersales_series") or base_rel.get("aftersales_series") or series_name
            model = rel.get("model") or base_rel.get("model") or row["inline_model"]
            dt = rel.get("data_type") or base_rel.get("data_type") or row["inline_data_type"]
            is_matched = True
        else:
            base_rel = db_rel.get(vin)
            if base_rel is not None:
                matched_rel += 1
                is_matched = True
            else:
                unmatched_rel += 1
                base_rel = {}
                is_matched = False
            sc, sn, reg = _resolve_store(
                resolver,
                store_code=base_rel.get("store_code") or row["inline_store_code"],
                store_name=base_rel.get("store_name") or row["inline_store_name"],
                fallback_target_code=base_rel.get("store_code", ""),
            )
            dsc = base_rel.get("delivery_store_code", "")
            dsn = base_rel.get("delivery_store", "")
            plate = base_rel.get("plate") or row["inline_plate"]
            series_name = base_rel.get("series_name") or row["inline_series"]
            as_series = base_rel.get("aftersales_series") or series_name
            model = base_rel.get("model") or row["inline_model"]
            dt = base_rel.get("data_type") or row["inline_data_type"]

        if sc in resolver["active"]:
            store_matched += 1
        merged.append({
            "owner_id": str(base_rel.get("owner_id") or ""),
            "customer_name": privacy.mask_sensitive_text(str(base_rel.get("customer_name") or row["inline_name"] or "")),
            "phone": privacy.mask_phone(base_rel.get("phone") or row["inline_phone"] or ""),
            "vin": vin,
            "record_key": row["record_key"],
            "delivery_date": row["date"] or str(base_rel.get("delivery_date") or ""),
            "plate": plate,
            "series_name": series_name,
            "aftersales_series": as_series,
            "model": model,
            "data_type": dt,
            "is_test_drive": dt in owners.NON_CUSTOMER_DATA_TYPES,
            "store_code": sc,
            "store_name": privacy.mask_sensitive_text(sn),
            "delivery_store_code": dsc,
            "delivery_store": privacy.mask_sensitive_text(dsn),
            "region": reg,
            "vip_level": str(base_rel.get("vip_level") or ""),
            "owner_type": str(base_rel.get("owner_type") or ""),
            "customer_type": str(base_rel.get("customer_type") or ""),
            "in_group": bool(base_rel.get("in_group")),
            "custom_fields": _clean_sparse_fields(row["fields"]),
            "_base_matched": is_matched,
        })

    ca = compute_cross_analysis(
        ENTITY_VEHICLE,
        merged,
        uploaded_total=len(parsed["rows"]),
        matched_count=matched_rel,
        unmatched_count=unmatched_rel,
        columns=parsed["active_columns"],
        id_column=parsed["id_column"],
    )
    stats = {
        "entity_type": ENTITY_VEHICLE,
        "total_rows": parsed["total_rows"],
        "imported": len(merged),
        "matched": len(merged),
        "matched_relations": matched_rel,
        "unmatched_relations": unmatched_rel,
        "store_matched": store_matched,
        "duplicates": parsed["duplicates"] + rel_dups,
        "skipped_no_date": parsed["skipped_no_date"],
        "empty_vin": parsed["empty_id"],
        "empty_id": parsed["empty_id"],
        "columns": parsed["active_columns"],
        "new_columns": parsed["new_columns"],
        "missing_columns": parsed["missing_columns"],
        "skipped_pii_columns": parsed["skipped_pii_columns"],
        "cross_analysis": ca,
    }
    return merged, stats, rel_source


def create_cohort_from_file(
    conn: sqlite3.Connection,
    *,
    name: str,
    description: str = "",
    custom_path: Path,
    custom_display_name: str = "",
    relation_path: Path | None = None,
    entity_type: str = ENTITY_VEHICLE,
    sheet_name: str | None = None,
    header_row: int | None = None,
    id_column: str | None = None,
    vin_column: str | None = None,
    default_date_column: str | None = None,
    dedupe_mode: str = "vin",
    record_key_column: str = "",
    actor: str = "admin",
    actor_role: str = "admin",
    allowed_regions: set[str] | None = None,
    owner_regions: list[str] | None = None,
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    clean_name = str(name or "").strip()[:80]
    if not clean_name:
        raise CohortValidationError("请填写用户分群名称")
    et = normalize_entity_type(entity_type, strict=True)
    req_id_col = (id_column or vin_column or "").strip() or None

    info = inspect_upload(
        conn,
        custom_path=custom_path,
        relation_path=relation_path,
        entity_type=et,
        sheet_name=sheet_name,
        header_row=header_row,
        id_column=req_id_col,
        default_date_column=default_date_column,
        dedupe_mode=dedupe_mode,
        record_key_column=record_key_column,
    )
    use_id = req_id_col or info["recommended_id_column"]
    if not use_id or use_id not in info["all_headers"]:
        if et == ENTITY_PERSON:
            raise CohortValidationError("未能自动识别客户编号或联系电话列，请检查文件表头或手动指定关联列")
        if et == ENTITY_STORE:
            raise CohortValidationError("未能自动识别门店编码或门店名称列，请检查文件表头或手动指定关联列")
        raise CohortValidationError("未能自动识别 VIN 关联列，请检查文件表头或手动指定 VIN 列")
    use_date = (default_date_column if default_date_column is not None else info["recommended_date_column"]).strip()
    if use_date and use_date not in info["all_headers"]:
        raise CohortValidationError(f"指定的主日期列「{use_date}」不存在")

    mode = "multi" if str(dedupe_mode or "vin") == "multi" else "vin"
    key_col = str(record_key_column or "").strip() if mode == "multi" else ""

    date_cols = list(info["date_columns"])
    col_types = dict(info["column_types"])
    if use_date and use_date not in date_cols:
        date_cols.insert(0, use_date)
        col_types[use_date] = "date"

    now = config.now_beijing()
    cid = _generate_cohort_id(clean_name)
    while conn.execute("SELECT 1 FROM user_cohorts WHERE id = ?", (cid,)).fetchone():
        cid = _generate_cohort_id(clean_name)

    template = {
        "entity_type": et,
        "sheet_name": info["selected_sheet"],
        "header_row": info["header_row"],
        "id_column": use_id,
        "vin_column": use_id,
        "match_mode": info["match_mode"],
        "default_date_column": use_date,
        "date_columns": date_cols,
        "columns": list(info["columns"]),
        "column_types": col_types,
        "skipped_pii_columns": list(info["skipped_pii_columns"]),
        "dedupe_mode": mode,
        "record_key_column": key_col,
        "locked_at": now,
    }
    if owner_regions:
        template["owner_regions"] = sorted({_norm_region_key(r) for r in owner_regions if _norm_region_key(r)})
    parsed = _extract_tabular_records(custom_path, template=template, allowed_columns=template["columns"])
    merged, stats, rel_source = _enrich_and_merge_rows(conn, parsed, relation_path=relation_path)
    _assert_records_in_regions(conn, merged, allowed_regions)
    src_name = custom_display_name or Path(custom_path).name

    with conn:
        conn.execute(
            """
            INSERT INTO user_cohorts(
                id, name, kind, description, is_default, entity_type, cohort_mode,
                filter_rules_json, template_json, source_name, relation_source,
                stats_json, record_count, created_at, updated_at, created_by, updated_by
            ) VALUES (?, ?, 'custom', ?, 0, ?, 'upload', '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                clean_name,
                str(description or "").strip()[:240],
                et,
                json.dumps(template, ensure_ascii=False),
                src_name,
                rel_source,
                json.dumps(stats, ensure_ascii=False),
                len(merged),
                now,
                now,
                actor,
                actor,
            ),
        )
        _store_cohort_records(conn, cid, merged)
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="create_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"新建{ENTITY_META[et]['entity_label']}实体用户分群「{clean_name}」，导入 {len(merged)} 条记录",
            diff={"name": clean_name, "entity_type": et, "record_count": len(merged)},
            ts=now,
        )
    return {"cohort": get_cohort_detail(conn, cid), "stats": stats}


def import_cohort_from_file(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    custom_path: Path,
    custom_display_name: str = "",
    relation_path: Path | None = None,
    expand_template: bool = False,
    actor: str = "admin",
    actor_role: str = "admin",
    allowed_regions: set[str] | None = None,
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise CohortNotFoundError("未找到对应用户分群（内置统计分群随档案自动更新，无需手动导入）")
    if str(row["cohort_mode"] or "") == "filter":
        raise CohortValidationError("条件筛选分群随实体数据实时更新，无需上传文件覆盖")

    is_default = bool(row["is_default"]) or cid == DEFAULT_COHORT_ID
    et = normalize_entity_type(row["entity_type"], default=ENTITY_VEHICLE)
    try:
        template = json.loads(row["template_json"] or "{}")
    except ValueError:
        template = {}
    template["entity_type"] = et
    initial_unlock = not (template.get("columns") or [])
    allowed_cols = None if initial_unlock else list(template.get("columns") or [])

    parsed = _extract_tabular_records(custom_path, template=template, allowed_columns=allowed_cols)
    expanded_cols: list[str] = []
    if initial_unlock:
        info = inspect_upload(conn, custom_path=custom_path, entity_type=et, sheet_name=template.get("sheet_name"))
        template["sheet_name"] = info["selected_sheet"]
        template["header_row"] = info["header_row"]
        template["id_column"] = parsed["id_column"]
        template["vin_column"] = parsed["id_column"]
        template["match_mode"] = parsed["match_mode"]
        template["default_date_column"] = parsed["default_date_column"] or info["recommended_date_column"]
        template["columns"] = list(parsed["active_columns"])
        template["date_columns"] = list(info["date_columns"])
        template["column_types"] = dict(info["column_types"])
        template["skipped_pii_columns"] = list(parsed["skipped_pii_columns"])
    elif expand_template and parsed["new_columns"]:
        expanded_cols = list(parsed["new_columns"])
        updated_cols = list(template.get("columns") or []) + expanded_cols
        template["columns"] = updated_cols
        ctypes = dict(template.get("column_types") or {})
        ctypes.update(parsed.get("new_column_types") or {})
        template["column_types"] = ctypes
        dcols = list(template.get("date_columns") or [])
        for dc in parsed.get("new_date_columns") or []:
            if dc not in dcols:
                dcols.append(dc)
        template["date_columns"] = dcols
        parsed = _extract_tabular_records(custom_path, template=template, allowed_columns=updated_cols)

    merged, stats, rel_source = _enrich_and_merge_rows(conn, parsed, relation_path=relation_path)
    _assert_records_in_regions(conn, merged, allowed_regions)
    stats["expanded_columns"] = expanded_cols
    now = config.now_beijing()
    src_name = custom_display_name or Path(custom_path).name

    with conn:
        conn.execute(
            """
            UPDATE user_cohorts
            SET template_json = ?, source_name = ?, relation_source = ?,
                stats_json = ?, record_count = ?, updated_at = ?, updated_by = ?
            WHERE id = ?
            """,
            (
                json.dumps(template, ensure_ascii=False),
                src_name,
                rel_source,
                json.dumps(stats, ensure_ascii=False),
                len(merged),
                now,
                actor,
                cid,
            ),
        )
        _store_cohort_records(conn, cid, merged)
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="import_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"导入更新用户分群「{row['name']}」，共 {len(merged)} 条记录",
            diff={"name": row["name"], "record_count": len(merged), "is_default": is_default},
            ts=now,
        )
    return {"cohort": get_cohort_detail(conn, cid), "stats": stats}


def import_cohort_from_records(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    records: list[dict[str, Any]],
    entity_type: str = ENTITY_VEHICLE,
    delivery_headers: list[str] | None = None,
    template_override: dict[str, Any] | None = None,
    source_name: str = "",
    relation_source: str = "",
    name: str = "",
    description: str = "",
    create_if_missing: bool = False,
    actor: str = "admin",
    actor_role: str = "admin",
    allowed_regions: set[str] | None = None,
    owner_regions: list[str] | None = None,
) -> dict[str, Any]:
    """通过记录列表直接导入/同步用户分群（供上游中台或业务系统交叉调用）。"""
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or DEFAULT_COHORT_ID).strip() or DEFAULT_COHORT_ID
    if not COHORT_ID_RE.match(cid):
        raise CohortValidationError("分群标识格式无效")

    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None and not create_if_missing:
        raise CohortNotFoundError("未找到对应用户分群")

    et = normalize_entity_type(row["entity_type"] if row is not None else entity_type, strict=True)
    resolver = _load_store_resolver(conn)
    db_rel = _load_db_relations(conn) if et == ENTITY_VEHICLE else {}
    db_owners = _load_db_owners(conn) if et == ENTITY_PERSON else None
    db_stores = {str(s["code"]).upper(): s for s in ops.list_stores(conn, status="all")} if et == ENTITY_STORE else None
    norm_recs = [
        _normalize_imported_record(
            r,
            entity_type=et,
            resolver=resolver,
            db_rel=db_rel,
            db_owners=db_owners,
            db_stores=db_stores,
            fallback_idx=i,
        )
        for i, r in enumerate(records or [], 1)
        if isinstance(r, dict)
    ]

    _assert_records_in_regions(conn, norm_recs, allowed_regions)

    now = config.now_beijing()
    existing_tpl: dict[str, Any] = {}
    if row is not None:
        try:
            existing_tpl = json.loads(row["template_json"] or "{}")
        except ValueError:
            existing_tpl = {}
    tpl = copy.deepcopy(existing_tpl)
    if isinstance(template_override, dict):
        tpl.update(template_override)
    if owner_regions:
        tpl["owner_regions"] = sorted({_norm_region_key(r) for r in owner_regions if _norm_region_key(r)})
    tpl["entity_type"] = et
    headers = [
        str(h).strip()
        for h in (delivery_headers or tpl.get("columns") or [])
        if str(h or "").strip() and not is_pii_header(str(h))
    ]
    if not headers and norm_recs:
        seen_h: set[str] = set()
        for r in norm_recs[:200]:
            for k in (r.get("custom_fields") or {}).keys():
                if k not in seen_h and not is_pii_header(k):
                    seen_h.add(k)
                    headers.append(k)
    tpl["columns"] = headers
    ca = compute_cross_analysis(et, norm_recs, columns=headers, id_column=str(tpl.get("id_column") or ""))
    stats = {
        "entity_type": et,
        "imported": len(norm_recs),
        "matched": len(norm_recs),
        "matched_relations": ca["matched_count"],
        "unmatched_relations": ca["unmatched_count"],
        "store_matched": sum(1 for r in norm_recs if r["store_code"] in resolver["active"]),
        "columns": headers,
        "cross_analysis": ca,
    }

    with conn:
        if row is None:
            clean_name = str(name or cid).strip()[:80]
            conn.execute(
                """
                INSERT INTO user_cohorts(
                    id, name, kind, description, is_default, entity_type, cohort_mode,
                    filter_rules_json, template_json, source_name, relation_source,
                    stats_json, record_count, created_at, updated_at, created_by, updated_by
                ) VALUES (?, ?, 'custom', ?, 0, ?, 'upload', '{}', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    clean_name,
                    str(description or "").strip()[:240],
                    et,
                    json.dumps(tpl, ensure_ascii=False),
                    str(source_name or ""),
                    str(relation_source or ""),
                    json.dumps(stats, ensure_ascii=False),
                    len(norm_recs),
                    now,
                    now,
                    actor,
                    actor,
                ),
            )
            audit_action = "create_user_cohort"
            audit_name = clean_name
        else:
            audit_name = str(name or row["name"]).strip()[:80] or str(row["name"])
            conn.execute(
                """
                UPDATE user_cohorts
                SET name = ?, description = ?, template_json = ?, source_name = ?,
                    relation_source = ?, stats_json = ?, record_count = ?,
                    updated_at = ?, updated_by = ?
                WHERE id = ?
                """,
                (
                    audit_name,
                    str(description if description else row["description"]).strip()[:240],
                    json.dumps(tpl, ensure_ascii=False),
                    str(source_name or row["source_name"] or ""),
                    str(relation_source or row["relation_source"] or ""),
                    json.dumps(stats, ensure_ascii=False),
                    len(norm_recs),
                    now,
                    actor,
                    cid,
                ),
            )
            audit_action = "import_user_cohort"
        _store_cohort_records(conn, cid, norm_recs)
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action=audit_action,
            target_type="user_cohort",
            target_key=cid,
            summary=f"更新用户分群「{audit_name}」，共 {len(norm_recs)} 条记录",
            diff={"name": audit_name, "record_count": len(norm_recs)},
            ts=now,
        )
    return {"cohort": get_cohort_detail(conn, cid), "stats": stats}


def update_cohort_meta(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    filters: dict[str, Any] | None = None,
    color: str | None = None,
    store_codes: list[str] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or "").strip()
    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise CohortNotFoundError("未找到对应用户分群")
    if row["kind"] == "builtin":
        raise CohortValidationError("内置用户分群不允许修改名称")
    if str(row["cohort_mode"] or "") == "filter" and filters is not None:
        return update_cohort_filter(
            conn, cid, name=name, description=description, filters=filters, actor=actor, actor_role=actor_role
        )
    if str(row["entity_type"] or "") == ENTITY_STORE and str(row["cohort_mode"] or "") == "manual":
        return update_manual_store_cohort(
            conn,
            cid,
            name=name,
            description=description,
            color=color,
            store_codes=store_codes,
            actor=actor,
            actor_role=actor_role,
        )

    new_name = str(name if name is not None else row["name"]).strip()[:80]
    if not new_name:
        raise CohortValidationError("用户分群名称不能为空")
    new_desc = str(description if description is not None else row["description"]).strip()[:240]
    now = config.now_beijing()
    with conn:
        conn.execute(
            "UPDATE user_cohorts SET name = ?, description = ?, updated_at = ?, updated_by = ? WHERE id = ?",
            (new_name, new_desc, now, actor, cid),
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"更新用户分群「{new_name}」",
            diff={"name": new_name},
            ts=now,
        )
    return get_cohort_detail(conn, cid)


def delete_cohort(
    conn: sqlite3.Connection,
    cohort_id: str,
    *,
    actor: str = "admin",
    actor_role: str = "admin",
) -> None:
    ensure_cohorts_ready(conn)
    cid = str(cohort_id or "").strip()
    row = conn.execute("SELECT * FROM user_cohorts WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise CohortNotFoundError("未找到对应用户分群")
    if row["kind"] == "builtin" or row["is_default"] or cid == DEFAULT_COHORT_ID:
        raise CohortValidationError("内置用户分群不允许删除")
    now = config.now_beijing()
    with conn:
        conn.execute("DELETE FROM user_cohorts WHERE id = ?", (cid,))
        if str(row["entity_type"] or "") == ENTITY_STORE and str(row["cohort_mode"] or "") == "manual":
            conn.execute("DELETE FROM segments WHERE slug = ? AND is_system = 0", (cid,))
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="delete_user_cohort",
            target_type="user_cohort",
            target_key=cid,
            summary=f"删除用户分群「{row['name']}」",
            diff={"name": row["name"]},
            ts=now,
        )


def export_template_xlsx(conn: sqlite3.Connection, cohort_id: str) -> tuple[bytes, str]:
    detail = get_cohort_detail(conn, cohort_id)
    tpl = detail.get("template") or {}
    et = normalize_entity_type(detail.get("entity_type"))
    sheet_title = str(tpl.get("sheet_name") or detail.get("name") or "模板")[:31]
    sheet_title = re.sub(r'[\\/*?:\[\]]', "_", sheet_title) or "模板"

    headers: list[str] = []
    for col in [tpl.get("id_column") or tpl.get("vin_column"), tpl.get("default_date_column"), *(tpl.get("columns") or [])]:
        c = str(col or "").strip()
        if c and not is_pii_header(c) and c not in headers:
            headers.append(c)
    if not headers:
        if et == ENTITY_PERSON:
            headers = ["客户编号", "客户姓名", "联系电话", "业务标签"]
        elif et == ENTITY_STORE:
            headers = ["门店编码", "门店名称", "业务标签"]
        else:
            headers = ["VIN码", "交付时间"] if detail.get("is_default") else ["VIN码", "日期"]

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    header_font = Font(bold=True, color="1E3A5F")
    header_fill = PatternFill(start_color="E8F1FF", end_color="E8F1FF", fill_type="solid")
    for ci, col in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=ci, value=col)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = max(14, min(32, len(col) * 2 + 4))
    ws.row_dimensions[1].height = 24

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    safe_name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(detail.get("name") or cohort_id)).strip(" .") or cohort_id
    return buf.getvalue(), f"{safe_name}_模板.xlsx"
