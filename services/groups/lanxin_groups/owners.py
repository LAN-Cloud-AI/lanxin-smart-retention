"""车主档案清洗与 DMS 三表融合关系模块。

支持以 DMS 权威三表作为车主档案基准主数据源（全量重刷时彻底清除历史 CSV 脏数据），并向后兼容历史 CSV 导入：
1. DMS「车辆档案*.xlsx」（12 列：VIN、车系、售后车系、车型、基础车型名称、车牌号、车身颜色、交付日期、生产日期、VIP属性、VIP等级、交付门店）；
2. DMS「客户信息*.xlsx」（8 列：客户编号、客户姓名、联系电话、客户类型[个人/企业]、性别、客户属性、证件类型、客户地址[仅抽取省/市]）；
3. DMS「客户车辆关系*.xlsx」（22 列：VIN、车辆品牌、售后车系、车系名称、车型名称、销售车型、车牌号、用车人ID/姓名/电话、所属门店编码/名称、交付门店编码/名称、车主姓名/企业名称、车主电话、车主ID、数据类型[客户/试驾车/质检]、VIP属性/等级、异常车辆标签、创建时间）。

核心安全与口径规则：
- 手机号仅在内存中做不可逆 SHA-256 哈希用于跨库反查企微关联，落库绝不保存明文手机号；
- 客户地址仅提取省/市级归属地，严格剔除街道门牌等详细住址；绝不读取或落库证件号码；
- 以「客户编号 ↔ 车主ID / 用车人ID」为主键关联，构建客户实体 + 车辆完整档案 + 多对多角色关系（车主兼用车人 / 车主 / 用车人）；
- 正确处理无客户库存车、无车客户、一人多车、集团大客户、人车分离、试驾车/质检车及异常车辆标签，隔离试驾车与大客户避免跨店客户群误归属。
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

NULL_TOKENS = frozenset({"", "\\N", "NULL", "null", "None", "无", "-", "N/A", "nan", "NaN"})
VIRTUAL_STORE_CODES = frozenset({"MSXN001", "MSXN002", "MSXN005"})
NON_CUSTOMER_DATA_TYPES = frozenset({"试驾车", "质检"})
FLEET_VEHICLE_THRESHOLD = 5
VIP_LEVEL_RANK = {"S": 3, "A": 2, "B": 1}

PLATE_CLEAN_RE = re.compile(r"[\s\-·•_]+")
CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
ISO_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
MASKED_PHONE_RE = re.compile(r"^1[3-9]\d\*{4}\d{4}$")
STRICT_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
DUMMY_PHONES = frozenset({
    "13800138000",
    "13900139000",
    "12345678901",
    "13012345678",
    "13812345678",
    "18812345678",
})
VALID_PLATE_RE = re.compile(
    r"^[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
    r"[A-HJ-NP-Z][A-HJ-NP-Z0-9]{5,6}[挂学警港澳]?$"
)

CORPORATE_NAME_KEYWORDS = (
    "有限公司",
    "有限责任公司",
    "股份有限公司",
    "股份公司",
    "集团",
    "公司",
    "汽车销售",
    "汽车服务",
    "用户中心",
    "体验中心",
    "服务中心",
    "4S店",
    "专卖店",
    "经销",
    "商贸",
    "贸易",
    "科技",
    "实业",
    "投资",
    "租赁",
    "物流",
    "工程",
    "研究院",
    "研究所",
    "协会",
    "委员会",
    "医院",
    "学校",
    "大学",
    "银行",
    "事务所",
    "经营部",
    "工作室",
    "合作社",
    "车队",
)

_MUNICIPALITIES = ("北京市", "上海市", "天津市", "重庆市")
_MUNICIPALITY_SHORT = {
    "北京": "北京市",
    "上海": "上海市",
    "天津": "天津市",
    "重庆": "重庆市",
}
_PROV_CITY_RE = re.compile(
    r"^([\u4e00-\u9fa5]{2,5}(?:省|自治区|特别行政区))"
    r"([\u4e00-\u9fa5]{2,8}(?:自治州|地区|盟|市))?"
)
_CITY_ONLY_RE = re.compile(r"^([\u4e00-\u9fa5]{2,8}(?:自治州|地区|盟|市))")
_STREET_HINT_RE = re.compile(
    r"(?:\d|[A-Za-z]|路|街|巷|道|弄|村|镇|乡|号|栋|幢|座|单元|室|楼|层|小区|大厦|广场|园|组|段|附|甲|乙|丙)"
)
_SHORT_REGION_RE = re.compile(r"^[\u4e00-\u9fa5]{2,10}$")


def clean_cell(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return "" if s in NULL_TOKENS else s


def normalize_phone(value: Any) -> str:
    text = clean_cell(value)
    if not text or "*" in text:
        return ""
    digits = re.sub(r"\D+", "", text)
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if not STRICT_PHONE_RE.fullmatch(digits):
        return ""
    # 排除已知占位测试号与 8 位全同尾号（如 18888888888 / 19999999999 / 13900000000）
    if digits in DUMMY_PHONES or len(set(digits[3:])) == 1:
        return ""
    return digits


def hash_phone(phone: str) -> str:
    clean = normalize_phone(phone)
    if not clean:
        return ""
    return hashlib.sha256(f"lanxin-phone-v1:{clean}".encode("utf-8")).hexdigest()[:32]


def mask_phone(phone: str) -> str:
    raw = clean_cell(phone)
    if MASKED_PHONE_RE.match(raw):
        return raw
    clean = normalize_phone(raw)
    if not clean:
        return ""
    return f"{clean[:3]}****{clean[-4:]}"


def mask_name(name: str) -> str:
    text = clean_cell(name)
    if not text:
        return ""
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return text[0] + "*"
    return text[0] + "*" * min(4, len(text) - 2) + text[-1]


def normalize_plate(value: Any) -> str:
    text = PLATE_CLEAN_RE.sub("", clean_cell(value)).upper()
    return text if VALID_PLATE_RE.match(text) else ""


def normalize_date_str(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d")
        except Exception:
            pass
    text = clean_cell(value)
    if not text:
        return ""
    m = CN_DATE_RE.search(text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = ISO_DATE_RE.match(text)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def normalize_customer_type(value: Any) -> str:
    text = clean_cell(value)
    if not text:
        return ""
    if "企" in text or "公" in text or "机构" in text or "单位" in text:
        return "企业"
    if "个" in text or "私" in text:
        return "个人"
    return ""


def normalize_gender(value: Any) -> str:
    text = clean_cell(value)
    if text in ("男", "先生", "M", "male", "Male"):
        return "男"
    if text in ("女", "女士", "F", "female", "Female"):
        return "女"
    return ""


def sanitize_city_region(value: Any) -> str:
    """从客户地址中仅提取省/市级区域标签，严格剔除街道门牌、区县及数字等详细住址信息。"""
    text = re.sub(r"[\s,，、/|\\]+", "", clean_cell(value))
    if not text:
        return ""
    if text.startswith("中国"):
        text = text[2:]
    for muni in _MUNICIPALITIES:
        if text.startswith(muni):
            return muni
    for short_m, full_m in _MUNICIPALITY_SHORT.items():
        if text == short_m or (text.startswith(short_m) and len(text) > 2 and text[2] in ("市", "区", "县")):
            return full_m
    m = _PROV_CITY_RE.match(text)
    if m:
        prov = m.group(1) or ""
        city = m.group(2) or ""
        # 避免把「某区/县」误吞为市名
        if city and ("区" in city[:-1] or "县" in city[:-1]):
            city = ""
        res = f"{prov}{city}"
        if not _STREET_HINT_RE.search(res) and len(res) <= 14:
            return res
    m2 = _CITY_ONLY_RE.match(text)
    if m2:
        city = m2.group(1)
        if not _STREET_HINT_RE.search(city) and len(city) <= 10:
            return city
    # 无省/市后缀但本身为干净的短中文省市名（如「湖北武汉」「浙江宁波」）
    if not _STREET_HINT_RE.search(text) and _SHORT_REGION_RE.match(text):
        cleaned = re.sub(r"[\u4e00-\u9fa5]{1,4}(?:区|县|旗)$", "", text)
        return cleaned if len(cleaned) >= 2 else text
    return ""


def infer_customer_type(raw_name: str, *, explicit_type: str = "", owner_type: str = "") -> str:
    norm = normalize_customer_type(explicit_type)
    if norm:
        return norm
    text = clean_cell(raw_name)
    if text and any(kw in text for kw in CORPORATE_NAME_KEYWORDS):
        return "企业"
    if owner_type in ("fleet", "test_drive"):
        return "企业"
    return "个人"


def _pick_higher_vip(a: str, b: str) -> str:
    return a if VIP_LEVEL_RANK.get(a, 0) >= VIP_LEVEL_RANK.get(b, 0) else b


def _open_csv_reader(path: Path):
    raw = path.read_bytes()[:4096]
    encoding = "utf-8-sig"
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            raw.decode(enc)
            encoding = enc
            break
        except UnicodeDecodeError:
            continue
    return open(path, "r", encoding=encoding, errors="replace", newline="")


def _pick_col(row: dict[str, Any], candidates: tuple[str, ...]) -> str:
    for key in candidates:
        if key in row:
            return clean_cell(row.get(key))
    norm = {k.strip(): v for k, v in row.items() if isinstance(k, str)}
    for key in candidates:
        if key in norm:
            return clean_cell(norm.get(key))
    return ""


def _iter_vehicle_files_xlsx(path: Path):
    """流式读取 DMS 车辆档案 .xlsx（12 列：VIN、车系、售后车系、车型、基础车型名称、车牌号、车身颜色、交付日期、生产日期、VIP属性、VIP等级、交付门店）。"""
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb.active
        ws.reset_dimensions()
        rows = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows)
        except StopIteration:
            return
        header = [clean_cell(c) for c in header_raw]
        idx = {h: i for i, h in enumerate(header) if h}

        def cell(row: tuple[Any, ...], *names: str) -> Any:
            for name in names:
                pos = idx.get(name)
                if pos is not None and pos < len(row):
                    val = row[pos]
                    if clean_cell(val):
                        return val
            return ""

        for row in rows:
            vin = clean_cell(cell(row, "VIN", "车架号", "车架号(未加密)")).upper()
            if len(vin) != 17:
                continue
            aftersales_series = clean_cell(cell(row, "售后车系"))
            series = clean_cell(cell(row, "车系", "车系名称")) or aftersales_series
            yield {
                "vin": vin,
                "series": series,
                "aftersales_series": aftersales_series,
                "model": clean_cell(cell(row, "车型", "车型名称")),
                "base_model": clean_cell(cell(row, "基础车型名称", "基础车型")),
                "plate": normalize_plate(cell(row, "车牌号", "车牌")),
                "body_color": clean_cell(cell(row, "车身颜色", "颜色")),
                "delivery_date": normalize_date_str(cell(row, "交付日期", "交付时间", "交车日期")),
                "production_date": normalize_date_str(cell(row, "生产日期", "下线日期")),
                "vip_attr": clean_cell(cell(row, "VIP属性")),
                "vip_level": clean_cell(cell(row, "VIP等级")).upper(),
                "delivery_store_name": clean_cell(cell(row, "交付门店", "交付门店名称")),
            }
    finally:
        wb.close()


def _iter_customer_info_xlsx(path: Path):
    """流式读取 DMS 客户信息 .xlsx（8 列：客户编号、客户姓名、联系电话、客户类型、性别、客户属性、证件类型、客户地址[仅抽取省/市]）。"""
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb.active
        ws.reset_dimensions()
        rows = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows)
        except StopIteration:
            return
        header = [clean_cell(c) for c in header_raw]
        idx = {h: i for i, h in enumerate(header) if h}

        def cell(row: tuple[Any, ...], *names: str) -> str:
            for name in names:
                pos = idx.get(name)
                if pos is not None and pos < len(row):
                    val = clean_cell(row[pos])
                    if val:
                        return val
            return ""

        for row in rows:
            cid = cell(row, "客户编号", "客户ID", "用车人ID", "车主ID", "QT_USERID")
            if not cid:
                continue
            raw_phone = cell(row, "联系电话", "手机号码", "车主电话")
            raw_name = cell(row, "客户姓名", "姓名", "车主姓名/企业名称")
            raw_addr = cell(row, "客户地址", "地址", "省市")
            norm_phone = normalize_phone(raw_phone)
            yield {
                "owner_id": cid,
                "raw_name": raw_name,
                "customer_name": raw_name,
                "name_masked": raw_name,
                "phone_raw": norm_phone,
                "phone": norm_phone or raw_phone,
                "phone_masked": mask_phone(raw_phone),
                "customer_type": normalize_customer_type(cell(row, "客户类型")),
                "gender": normalize_gender(cell(row, "性别")),
                "customer_attr": cell(row, "客户属性"),
                "id_type": cell(row, "证件类型"),
                "address": raw_addr,
                "city_region": sanitize_city_region(raw_addr),
            }
    finally:
        wb.close()


def _iter_relations_xlsx(path: Path):
    """流式读取 DMS 客户车辆关系 .xlsx（22 列，强制 reset_dimensions 规避 DMS 导出 A1 维度缺陷）。"""
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb.active
        ws.reset_dimensions()
        rows = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows)
        except StopIteration:
            return
        header = [clean_cell(c) for c in header_raw]
        idx = {h: i for i, h in enumerate(header) if h}

        def cell(row: tuple[Any, ...], *names: str) -> Any:
            for name in names:
                pos = idx.get(name)
                if pos is not None and pos < len(row):
                    val = row[pos]
                    if clean_cell(val):
                        return val
            return ""

        for row in rows:
            vin = clean_cell(cell(row, "VIN", "车架号", "车架号(未加密)")).upper()
            if len(vin) != 17:
                continue
            aftersales_series = clean_cell(cell(row, "售后车系"))
            series_name = clean_cell(cell(row, "车系名称", "车系")) or aftersales_series
            model_name = clean_cell(cell(row, "车型名称", "车型"))
            sale_model = clean_cell(cell(row, "销售车型"))
            raw_owner_phone = clean_cell(cell(row, "车主电话", "手机号码"))
            raw_user_phone = clean_cell(cell(row, "用车人电话"))
            norm_owner_phone = normalize_phone(raw_owner_phone)
            norm_user_phone = normalize_phone(raw_user_phone)
            explicit_deliv_date = normalize_date_str(cell(row, "交付时间", "交付日期", "交车日期"))
            created_at = normalize_date_str(cell(row, "创建时间"))
            yield {
                "vin": vin,
                "brand": clean_cell(cell(row, "车辆品牌", "品牌")),
                "aftersales_series": aftersales_series,
                "series": series_name,
                "model": model_name or sale_model,
                "sale_model": sale_model,
                "plate": normalize_plate(cell(row, "车牌号", "车牌")),
                "user_id": clean_cell(cell(row, "用车人ID", "QT_USERID")),
                "user_name": clean_cell(cell(row, "用车人姓名")),
                "user_phone": norm_user_phone,
                "user_phone_display": norm_user_phone or raw_user_phone,
                "user_phone_masked": mask_phone(raw_user_phone),
                "owner_id": clean_cell(cell(row, "车主ID")),
                "owner_name": clean_cell(cell(row, "车主姓名/企业名称", "车主姓名")),
                "owner_phone": norm_owner_phone,
                "owner_phone_display": norm_owner_phone or raw_owner_phone,
                "owner_phone_masked": mask_phone(raw_owner_phone),
                "own_store_code": clean_cell(cell(row, "所属门店编码")).upper(),
                "own_store_name": clean_cell(cell(row, "所属门店名称")),
                "delivery_store_code": clean_cell(cell(row, "交付门店编码")).upper(),
                "delivery_store_name": clean_cell(cell(row, "交付门店名称")),
                "data_type": clean_cell(cell(row, "数据类型")),
                "vip_attr": clean_cell(cell(row, "VIP属性")),
                "vip_level": clean_cell(cell(row, "VIP等级")).upper(),
                "abnormal_tag": clean_cell(cell(row, "异常车辆标签")),
                "relation_created_at": created_at,
                "delivery_date": explicit_deliv_date,
            }
    finally:
        wb.close()


def load_owner_csvs(
    *,
    vehicle_files_xlsx: str | Path | None = None,
    customer_info_xlsx: str | Path | None = None,
    relations_xlsx: str | Path | None = None,
    vehicles_csv: str | Path | None = None,
    users_csv: str | Path | None = None,
    reset_from_dms: bool = False,
) -> dict[str, Any]:
    """融合清洗 DMS 三表（车辆档案 + 客户信息 + 客户车辆关系），并向后兼容历史 CSV。

    当 `reset_from_dms=True` 时，严格以 DMS 工作簿作为唯一基准源，忽略历史 CSV 以彻底清除旧脏数据。
    """
    vf_path = Path(vehicle_files_xlsx).expanduser() if vehicle_files_xlsx else None
    ci_path = Path(customer_info_xlsx).expanduser() if customer_info_xlsx else None
    r_path = Path(relations_xlsx).expanduser() if relations_xlsx else None
    v_path = None if reset_from_dms else (Path(vehicles_csv).expanduser() if vehicles_csv else None)
    u_path = None if reset_from_dms else (Path(users_csv).expanduser() if users_csv else None)

    has_vf = bool(vf_path and vf_path.is_file())
    has_ci = bool(ci_path and ci_path.is_file())
    has_rel = bool(r_path and r_path.is_file())
    data_source = "dms_3table" if (has_vf or has_ci) else ("dms_rel" if has_rel else "legacy_csv")

    users: dict[str, dict[str, Any]] = {}
    customer_info: dict[str, dict[str, Any]] = {}
    phone_hash_to_owners: dict[str, set[str]] = defaultdict(set)
    owner_extra_phone_hashes: dict[str, set[str]] = defaultdict(set)
    csv_ewid_to_owner: dict[str, str] = {}
    raw_name_hints: dict[str, str] = {}

    # 1) 读取 DMS「客户信息*.xlsx」（权威客户档案属性：客户类型、性别、客户属性、证件类型、脱敏省市）
    ci_rows_read = 0
    if has_ci and ci_path is not None:
        for ci in _iter_customer_info_xlsx(ci_path):
            ci_rows_read += 1
            cid = ci["owner_id"]
            existing = customer_info.get(cid)
            phash = hash_phone(ci["phone_raw"])
            if existing is None:
                customer_info[cid] = {
                    "owner_id": cid,
                    "customer_name": ci["customer_name"],
                    "name_masked": ci["customer_name"],
                    "phone_raw": ci["phone_raw"],
                    "phone": ci["phone"],
                    "phone_masked": ci["phone_masked"],
                    "phone_hash": phash,
                    "customer_type": ci["customer_type"],
                    "gender": ci["gender"],
                    "customer_attr": ci["customer_attr"],
                    "id_type": ci["id_type"],
                    "address": ci["address"],
                    "city_region": ci["city_region"],
                }
            else:
                # 同一客户编号存在重复导出行时，合并补齐缺失字段并保留最新有效属性
                for field in ("customer_name", "name_masked", "phone_masked", "customer_type", "gender", "customer_attr", "id_type", "address", "city_region"):
                    if ci[field]:
                        existing[field] = ci[field]
                if ci["phone_raw"]:
                    existing["phone_raw"] = ci["phone_raw"]
                    existing["phone"] = ci["phone_raw"]
                elif ci["phone"] and not existing["phone"]:
                    existing["phone"] = ci["phone"]
                if phash and not existing["phone_hash"]:
                    existing["phone_hash"] = phash
            if ci["raw_name"]:
                raw_name_hints[cid] = ci["raw_name"]
            if phash:
                phone_hash_to_owners[phash].add(cid)
                owner_extra_phone_hashes[cid].add(phash)

    # 2) 读取历史用户群体 CSV（仅非 DMS 全量重刷模式下）
    user_rows_read = 0
    if u_path and u_path.is_file():
        with _open_csv_reader(u_path) as fh:
            for row in csv.DictReader(fh):
                user_rows_read += 1
                qid = _pick_col(row, ("QT_USERID(未加密)", "QT_USERID", "车主ID", "owner_id"))
                if not qid:
                    continue
                phone = normalize_phone(_pick_col(row, ("手机号码(未加密)", "手机号码", "手机号", "phone")))
                phash = hash_phone(phone)
                ewid = _pick_col(row, ("企微客户ID(未加密)", "企微客户ID", "external_userid"))
                name = _pick_col(row, ("姓名", "车主姓名", "name"))
                if name and qid not in raw_name_hints:
                    raw_name_hints[qid] = name
                users[qid] = {
                    "owner_id": qid,
                    "customer_name": name,
                    "name_masked": name,
                    "phone_raw": phone,
                    "phone": phone,
                    "phone_masked": mask_phone(phone),
                    "phone_hash": phash,
                    "csv_ewid": ewid,
                    "in_user_csv": 1,
                }
                if phash:
                    phone_hash_to_owners[phash].add(qid)
                    owner_extra_phone_hashes[qid].add(phash)
                if ewid:
                    csv_ewid_to_owner[ewid] = qid

    vehicles: dict[str, dict[str, Any]] = {}

    def _ensure_vehicle(vin: str) -> dict[str, Any]:
        rec = vehicles.get(vin)
        if rec is None:
            rec = {
                "vin": vin,
                "owner_id": "",
                "user_id": "",
                "brand": "",
                "aftersales_series": "",
                "series": "",
                "model": "",
                "base_model": "",
                "sale_model": "",
                "body_color": "",
                "production_date": "",
                "sales_channel": "",
                "own_store_code": "",
                "own_store_name": "",
                "delivery_store_code": "",
                "delivery_store_name": "",
                "store_code": "",
                "plate": "",
                "user_phone_hash": "",
                "owner_phone_hash": "",
                "data_type": "",
                "vip_level": "",
                "vip_attr": "",
                "abnormal_tag": "",
                "delivery_date": "",
                "relation_created_at": "",
                "owner_name": "",
                "user_name": "",
                "owner_phone": "",
                "user_phone": "",
                "owner_name_masked": "",
                "user_name_masked": "",
            }
            vehicles[vin] = rec
        return rec

    # 3) 读取历史已交车 CSV（仅非 DMS 全量重刷模式下）
    veh_rows_read = 0
    if v_path and v_path.is_file():
        with _open_csv_reader(v_path) as fh:
            for row in csv.DictReader(fh):
                veh_rows_read += 1
                vin = _pick_col(row, ("车架号(未加密)", "车架号", "VIN", "vin")).upper()
                if not vin:
                    continue
                rec = _ensure_vehicle(vin)
                oid = _pick_col(row, ("车主ID", "QT_USERID(未加密)", "QT_USERID", "owner_id"))
                series = _pick_col(row, ("车系", "series"))
                model = _pick_col(row, ("车型", "model"))
                channel = _pick_col(row, ("销售渠道", "channel"))
                store_code = _pick_col(row, ("门店编码", "店代码", "store_code")).upper()
                plate = normalize_plate(_pick_col(row, ("车牌号", "车牌", "plate")))
                deliv_date = normalize_date_str(_pick_col(row, ("交付时间", "交付日期", "交车日期", "delivery_date")))
                if oid and not rec["owner_id"]:
                    rec["owner_id"] = oid
                if series and not rec["series"]:
                    rec["series"] = series
                if model and not rec["model"]:
                    rec["model"] = model
                if channel and not rec["sales_channel"]:
                    rec["sales_channel"] = channel
                if store_code:
                    rec["store_code"] = store_code
                    if not rec["delivery_store_code"]:
                        rec["delivery_store_code"] = store_code
                if plate and not rec["plate"]:
                    rec["plate"] = plate
                if deliv_date and not rec["delivery_date"]:
                    rec["delivery_date"] = deliv_date
                u = users.get(oid) if oid else None
                if u and u["phone_hash"] and not rec["user_phone_hash"]:
                    rec["user_phone_hash"] = u["phone_hash"]

    # 4) 读取 DMS「车辆档案*.xlsx」（12 列：权威基础车型、颜色、生产日期、真实交付日期、交付门店名称）
    vf_rows_read = 0
    if has_vf and vf_path is not None:
        for vf in _iter_vehicle_files_xlsx(vf_path):
            vf_rows_read += 1
            rec = _ensure_vehicle(vf["vin"])
            if vf["series"]:
                rec["series"] = vf["series"]
            if vf["aftersales_series"]:
                rec["aftersales_series"] = vf["aftersales_series"]
            if vf["model"]:
                rec["model"] = vf["model"]
            if vf["base_model"]:
                rec["base_model"] = vf["base_model"]
            if vf["plate"]:
                rec["plate"] = vf["plate"]
            if vf["body_color"]:
                rec["body_color"] = vf["body_color"]
            if vf["delivery_date"]:
                rec["delivery_date"] = vf["delivery_date"]
            if vf["production_date"]:
                rec["production_date"] = vf["production_date"]
            if vf["vip_level"]:
                rec["vip_level"] = _pick_higher_vip(rec["vip_level"], vf["vip_level"])
            if vf["vip_attr"] and not rec["vip_attr"]:
                rec["vip_attr"] = vf["vip_attr"]
            if vf["delivery_store_name"]:
                rec["delivery_store_name"] = vf["delivery_store_name"]

    # 5) 读取 DMS「客户车辆关系*.xlsx」（22 列：所属门店、交付门店、双 ID、车主未脱敏电话、数据类型、VIP、异常标签）
    rel_rows_read = 0
    rel_data_types: Counter[str] = Counter()
    rel_vip_levels: Counter[str] = Counter()
    delivery_transitions: dict[str, Counter[str]] = defaultdict(Counter)
    delivery_name_transitions: dict[str, Counter[str]] = defaultdict(Counter)
    store_code_names: dict[str, str] = {}
    rel_person_meta: dict[str, dict[str, str]] = {}

    if has_rel and r_path is not None:
        for rr in _iter_relations_xlsx(r_path):
            rel_rows_read += 1
            vin = rr["vin"]
            rec = _ensure_vehicle(vin)
            dt = rr["data_type"]
            rel_data_types[dt or "未标注"] += 1
            if rr["vip_level"]:
                rel_vip_levels[rr["vip_level"]] += 1

            if rr["brand"]:
                rec["brand"] = rr["brand"]
            if rr["aftersales_series"]:
                rec["aftersales_series"] = rr["aftersales_series"]
            if rr["series"]:
                # 若未提供车辆档案，保留关系表车系；若车辆档案已有细分车系则以车辆档案为准、缺失时补齐
                if not rec["series"]:
                    rec["series"] = rr["series"]
            if rr["model"] and not rec["model"]:
                rec["model"] = rr["model"]
            if rr["sale_model"]:
                rec["sale_model"] = rr["sale_model"]
            if rr["plate"]:
                rec["plate"] = rr["plate"]
            if rr["user_id"]:
                rec["user_id"] = rr["user_id"]
            if rr["owner_id"]:
                rec["owner_id"] = rr["owner_id"]
            if rr["owner_name"]:
                rec["owner_name"] = rr["owner_name"]
                rec["owner_name_masked"] = rr["owner_name"]
            if rr["user_name"]:
                rec["user_name"] = rr["user_name"]
                rec["user_name_masked"] = rr["user_name"]
            if rr["owner_phone_display"]:
                rec["owner_phone"] = rr["owner_phone_display"]
            if rr["user_phone_display"]:
                rec["user_phone"] = rr["user_phone_display"]
            elif (not rr["owner_id"] or not rr["user_id"] or rr["owner_id"] == rr["user_id"]) and rr["owner_phone_display"] and not rec["user_phone"]:
                rec["user_phone"] = rr["owner_phone_display"]
            if rr["own_store_code"]:
                rec["own_store_code"] = rr["own_store_code"]
                if rr["own_store_name"]:
                    rec["own_store_name"] = rr["own_store_name"]
                    store_code_names[rr["own_store_code"]] = rr["own_store_name"]
            elif rr["own_store_name"] and not rec["own_store_name"]:
                rec["own_store_name"] = rr["own_store_name"]
            if rr["delivery_store_code"]:
                rec["delivery_store_code"] = rr["delivery_store_code"]
                if rr["delivery_store_name"]:
                    rec["delivery_store_name"] = rr["delivery_store_name"]
                    store_code_names[rr["delivery_store_code"]] = rr["delivery_store_name"]
            elif rr["delivery_store_name"] and not rec["delivery_store_name"]:
                rec["delivery_store_name"] = rr["delivery_store_name"]
            if dt:
                rec["data_type"] = dt
            if rr["vip_level"]:
                rec["vip_level"] = _pick_higher_vip(rec["vip_level"], rr["vip_level"])
            if rr["vip_attr"]:
                rec["vip_attr"] = rr["vip_attr"]
            if rr["abnormal_tag"]:
                rec["abnormal_tag"] = rr["abnormal_tag"]
            if rr["relation_created_at"]:
                rec["relation_created_at"] = rr["relation_created_at"]
            # 交付日期：有车辆档案时以车辆档案真实交付日期为准；仅单关系表时允许用明确交付日期或创建时间兜底
            if rr["delivery_date"] and not rec["delivery_date"]:
                rec["delivery_date"] = rr["delivery_date"]
            elif not has_vf and rr["relation_created_at"] and not rec["delivery_date"]:
                rec["delivery_date"] = rr["relation_created_at"]

            # 手机号哈希关联（仅内存中计算 SHA-256，绝不存明文）
            uid = rr["user_id"]
            oid = rr["owner_id"]
            u_rec = users.get(uid) if uid else (users.get(oid) if oid else None)
            if u_rec and u_rec["phone_hash"]:
                rec["user_phone_hash"] = u_rec["phone_hash"]
            uph = hash_phone(rr["user_phone"])
            if uph and not rec["user_phone_hash"]:
                rec["user_phone_hash"] = uph
            oph = hash_phone(rr["owner_phone"])
            op_mask = rr["owner_phone_masked"] or mask_phone(rr["owner_phone"])
            if oph:
                rec["owner_phone_hash"] = oph
                # 仅车主与用车人为同一人（或仅登记单方）时才将车主电话哈希同步给用车人，杜绝人车分离场景误串号
                if (not oid or not uid or oid == uid) and not rec["user_phone_hash"]:
                    rec["user_phone_hash"] = oph

            # 记录非试驾车的 交付门店 -> 所属门店 迁移频次
            dc, dn = rr["delivery_store_code"], rr["delivery_store_name"]
            oc = rr["own_store_code"]
            if dt not in NON_CUSTOMER_DATA_TYPES and oc and oc not in VIRTUAL_STORE_CODES:
                if dc and dc != oc:
                    delivery_transitions[dc][oc] += 1
                if dn and dc != oc:
                    delivery_name_transitions[dn][oc] += 1

            # 维护来自关系表的完整人员信息（覆盖客户信息导出未包含的车主/用车人，绝不做二次脱敏）
            if oid:
                if rr["owner_name"] and oid not in raw_name_hints:
                    raw_name_hints[oid] = rr["owner_name"]
                meta = rel_person_meta.setdefault(
                    oid,
                    {"customer_name": "", "phone_raw": "", "phone": "", "phone_masked": "", "phone_hash": ""},
                )
                if rr["owner_name"] and not meta["customer_name"]:
                    meta["customer_name"] = rr["owner_name"]
                if rr["owner_phone"]:
                    meta["phone_raw"] = rr["owner_phone"]
                    meta["phone"] = rr["owner_phone"]
                elif rr["owner_phone_display"] and not meta["phone"]:
                    meta["phone"] = rr["owner_phone_display"]
                if op_mask and not meta["phone_masked"]:
                    meta["phone_masked"] = op_mask
                if oph:
                    if not meta["phone_hash"]:
                        meta["phone_hash"] = oph
                    phone_hash_to_owners[oph].add(oid)
                    owner_extra_phone_hashes[oid].add(oph)
            if uid:
                if rr["user_name"] and uid not in raw_name_hints:
                    raw_name_hints[uid] = rr["user_name"]
                meta = rel_person_meta.setdefault(
                    uid,
                    {"customer_name": "", "phone_raw": "", "phone": "", "phone_masked": "", "phone_hash": ""},
                )
                if rr["user_name"] and not meta["customer_name"]:
                    meta["customer_name"] = rr["user_name"]
                if rr["user_phone"]:
                    meta["phone_raw"] = rr["user_phone"]
                    meta["phone"] = rr["user_phone"]
                elif rr["user_phone_display"] and not meta["phone"]:
                    meta["phone"] = rr["user_phone_display"]
                if rr["user_phone_masked"] and not meta["phone_masked"]:
                    meta["phone_masked"] = rr["user_phone_masked"]
                if uph:
                    if not meta["phone_hash"]:
                        meta["phone_hash"] = uph
                    phone_hash_to_owners[uph].add(uid)
                    owner_extra_phone_hashes[uid].add(uph)
                # 若用车人与车主同一人，补齐完整车主电话与哈希（人车分离时不串号）
                if (not oid or oid == uid):
                    if rr["owner_phone"]:
                        meta["phone_raw"] = rr["owner_phone"]
                        meta["phone"] = rr["owner_phone"]
                    elif rr["owner_phone_display"] and not meta["phone"]:
                        meta["phone"] = rr["owner_phone_display"]
                    if oph:
                        if not meta["phone_masked"]:
                            meta["phone_masked"] = op_mask
                        if not meta["phone_hash"]:
                            meta["phone_hash"] = oph
                        phone_hash_to_owners[oph].add(uid)
                        owner_extra_phone_hashes[uid].add(oph)

    # 补齐每台车的 aftersales_series 兜底
    for rec in vehicles.values():
        if not rec["aftersales_series"] and rec["series"]:
            rec["aftersales_series"] = rec["series"]
        elif not rec["series"] and rec["aftersales_series"]:
            rec["series"] = rec["aftersales_series"]

    # 6) 构建多对多 owner_vehicles 关系边并按客户 ID 聚合车主画像（严格隔离试驾车与 >=5 台集团大客户）
    owner_vehicles_map: dict[tuple[str, str], dict[str, Any]] = {}
    person_cust_vins: dict[str, set[str]] = defaultdict(set)
    person_td_vins: dict[str, set[str]] = defaultdict(set)
    person_roles: dict[str, set[str]] = defaultdict(set)
    person_vip_level: dict[str, str] = {}
    person_vip_attr: dict[str, str] = {}
    split_owner_user_vehicles = 0

    for vin, rec in vehicles.items():
        oid = rec["owner_id"]
        uid = rec["user_id"]
        is_non_cust = rec["data_type"] in NON_CUSTOMER_DATA_TYPES
        pairs: list[tuple[str, str]] = []
        if oid and uid:
            if oid == uid:
                pairs.append((oid, "owner_user"))
            else:
                split_owner_user_vehicles += 1
                pairs.append((oid, "owner"))
                pairs.append((uid, "user"))
        elif oid:
            pairs.append((oid, "owner"))
        elif uid:
            pairs.append((uid, "user"))

        for pid, role in pairs:
            owner_vehicles_map[(pid, vin)] = {
                "owner_id": pid,
                "vin": vin,
                "role": role,
                "is_non_customer": 1 if is_non_cust else 0,
            }
            person_roles[pid].add(role)
            if is_non_cust:
                person_td_vins[pid].add(vin)
            else:
                person_cust_vins[pid].add(vin)
            if rec["vip_level"]:
                person_vip_level[pid] = _pick_higher_vip(person_vip_level.get(pid, ""), rec["vip_level"])
            if rec["vip_attr"] and not person_vip_attr.get(pid):
                person_vip_attr[pid] = rec["vip_attr"]

    all_person_ids = (
        set(customer_info.keys())
        | set(users.keys())
        | set(person_cust_vins.keys())
        | set(person_td_vins.keys())
    )
    profiles: dict[str, dict[str, Any]] = {}
    owner_type_counts: Counter[str] = Counter()
    customer_type_counts: Counter[str] = Counter()

    for pid in sorted(all_person_ids):
        ci = customer_info.get(pid) or {}
        u = users.get(pid)
        rm = rel_person_meta.get(pid) or {}
        cvins = sorted(person_cust_vins.get(pid, set()))
        tvins = sorted(person_td_vins.get(pid, set()))
        vcnt = len(cvins)
        if vcnt == 0 and tvins:
            otype = "test_drive"
            all_vins = tvins
        elif vcnt == 0:
            otype = "unlinked"
            all_vins = []
        elif vcnt >= FLEET_VEHICLE_THRESHOLD:
            otype = "fleet"
            all_vins = cvins
        elif vcnt >= 2:
            otype = "multi_car"
            all_vins = cvins
        else:
            otype = "personal"
            all_vins = cvins

        # 若客户名下既有正式车辆又有试驾车，保留全部关联车（vehicle_count 记录客户车辆数，active/test_drive 分列）
        linked_all_vins = sorted(set(cvins) | set(tvins))
        owner_type_counts[otype] += 1

        ctype = infer_customer_type(
            raw_name_hints.get(pid, ""),
            explicit_type=ci.get("customer_type", ""),
            owner_type=otype,
        )
        customer_type_counts[ctype] += 1

        series_list = sorted({vehicles[v]["series"] for v in all_vins if vehicles[v]["series"]})
        channel_list = sorted({vehicles[v]["sales_channel"] for v in all_vins if vehicles[v]["sales_channel"]})
        deliv_dates = sorted({vehicles[v]["delivery_date"] for v in all_vins if vehicles[v]["delivery_date"]})
        abnormal_tags = sorted({vehicles[v]["abnormal_tag"] for v in linked_all_vins if vehicles[v]["abnormal_tag"]})
        roles_sorted = [r for r in ("owner_user", "owner", "user") if r in person_roles.get(pid, set())]

        primary_phash = (
            (u["phone_hash"] if u and u["phone_hash"] else "")
            or rm.get("phone_hash", "")
            or ci.get("phone_hash", "")
        )
        all_phashes = sorted(owner_extra_phone_hashes.get(pid, set()) | ({primary_phash} if primary_phash else set()))

        full_name = (
            ci.get("customer_name")
            or (u["customer_name"] if u and u.get("customer_name") else "")
            or rm.get("customer_name", "")
        )
        # 完整手机号优先取未脱敏 11 位原文；若仅存在于 DMS 客户信息/用车人且原表带 * 则原样保留，绝不做二次脱敏
        full_phone = (
            (u["phone_raw"] if u and u.get("phone_raw") else "")
            or rm.get("phone_raw", "")
            or ci.get("phone_raw", "")
            or rm.get("phone", "")
            or ci.get("phone", "")
        )

        profiles[pid] = {
            "owner_id": pid,
            "customer_name": full_name,
            "name_masked": full_name,
            "phone": full_phone,
            "phone_masked": (u["phone_masked"] if u and u["phone_masked"] else "") or rm.get("phone_masked", "") or ci.get("phone_masked", ""),
            "phone_hash": primary_phash,
            "all_phone_hashes": all_phashes,
            "csv_ewid": u["csv_ewid"] if u else "",
            "in_user_csv": 1 if u else 0,
            "vehicle_count": vcnt if otype != "test_drive" else len(tvins),
            "active_vehicle_count": vcnt,
            "test_drive_vehicle_count": len(tvins),
            "owner_type": otype,
            "customer_type": ctype,
            "gender": ci.get("gender", ""),
            "customer_attr": ci.get("customer_attr", ""),
            "id_type": ci.get("id_type", ""),
            "address": ci.get("address", ""),
            "city_region": ci.get("city_region", ""),
            "relation_roles": roles_sorted,
            "first_delivery_date": deliv_dates[0] if deliv_dates else "",
            "latest_delivery_date": deliv_dates[-1] if deliv_dates else "",
            "abnormal_tags": abnormal_tags,
            "data_source": data_source,
            "vip_level": person_vip_level.get(pid, ""),
            "vip_attr": person_vip_attr.get(pid, ""),
            "series": series_list,
            "channels": channel_list,
            "vins": linked_all_vins,
        }

    linked_person_ids = set(person_cust_vins.keys()) | set(person_td_vins.keys())
    matched_user_ids = set(users.keys()) & linked_person_ids
    matched_ci_ids = set(customer_info.keys()) & linked_person_ids
    stats = {
        "data_source": data_source,
        "reset_from_dms": bool(reset_from_dms),
        "vehicle_files_rows_read": vf_rows_read,
        "customer_info_rows_read": ci_rows_read,
        "customer_info_unique": len(customer_info),
        "customer_info_matched_vehicles": len(matched_ci_ids),
        "relations_rows_read": rel_rows_read,
        "relations_data_types": dict(rel_data_types),
        "relations_vip_levels": dict(rel_vip_levels),
        "vehicle_rows_read": veh_rows_read,
        "vehicles_unique": len(vehicles),
        "vehicles_delivered": sum(1 for v in vehicles.values() if v["delivery_date"]),
        "vehicles_test_drive": sum(1 for v in vehicles.values() if v["data_type"] in NON_CUSTOMER_DATA_TYPES),
        "vehicles_vip": sum(1 for v in vehicles.values() if v["vip_level"]),
        "vehicles_abnormal": sum(1 for v in vehicles.values() if v["abnormal_tag"]),
        "vehicles_split_owner_user": split_owner_user_vehicles,
        "owner_vehicle_links": len(owner_vehicles_map),
        "user_rows_read": user_rows_read,
        "users_unique": len(users),
        "owners_total": len(profiles),
        "owners_matched_both": len(matched_user_ids),
        "owners_only_in_vehicles": len(linked_person_ids - set(users.keys())),
        "owners_only_in_users": len(set(users.keys()) - linked_person_ids),
        "owners_only_in_customer_info": len(set(customer_info.keys()) - linked_person_ids),
        "vehicles_without_owner_id": sum(1 for v in vehicles.values() if not v["owner_id"] and not v["user_id"]),
        "owner_type_counts": dict(owner_type_counts),
        "customer_type_counts": dict(customer_type_counts),
        "vehicle_files_xlsx": str(vf_path) if has_vf and vf_path else "",
        "customer_info_xlsx": str(ci_path) if has_ci and ci_path else "",
        "relations_xlsx": str(r_path) if has_rel and r_path else "",
        "vehicles_csv": str(v_path) if v_path and v_path.is_file() else "",
        "users_csv": str(u_path) if u_path and u_path.is_file() else "",
    }
    return {
        "vehicles": vehicles,
        "profiles": profiles,
        "owner_vehicles": list(owner_vehicles_map.values()),
        "phone_hash_to_owners": dict(phone_hash_to_owners),
        "owner_extra_phone_hashes": {k: sorted(v) for k, v in owner_extra_phone_hashes.items()},
        "csv_ewid_to_owner": csv_ewid_to_owner,
        "delivery_transitions": {k: dict(v) for k, v in delivery_transitions.items()},
        "delivery_name_transitions": {k: dict(v) for k, v in delivery_name_transitions.items()},
        "store_code_names": store_code_names,
        "stats": stats,
    }


def _clean_id_cell(value: Any) -> str:
    """将 Excel/CSV 中的长数字或文本标识规范化为字符串（避免出现 .0 后缀）。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return clean_cell(value)
    text = clean_cell(value)
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _normalize_datetime_str(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    text = clean_cell(value)
    if not text:
        return ""
    m = re.match(
        r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[\sT]+(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?)?",
        text,
    )
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is not None:
            hh, mm, ss = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
            return f"{y:04d}-{mo:02d}-{d:02d} {hh:02d}:{mm:02d}:{ss:02d}"
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return text


def parse_order_group_links_file(path: str | Path) -> dict[str, Any]:
    """解析订单-车架号-车主-企微客户群关联表（支持 .xlsx 与 .csv）。"""
    p = Path(path)
    if not p.is_file():
        raise ValueError("导入文件不存在")
    suffix = p.suffix.lower()

    raw_rows: list[tuple[Any, ...]] = []
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
        try:
            ws = wb.active
            ws.reset_dimensions()
            for row in ws.iter_rows(values_only=True):
                raw_rows.append(tuple(row))
        finally:
            wb.close()
    elif suffix == ".csv":
        with _open_csv_reader(p) as fh:
            for row in csv.reader(fh):
                raw_rows.append(tuple(row))
    else:
        raise ValueError("仅支持上传 Excel（.xlsx）或 CSV（.csv）文件")

    if not raw_rows:
        raise ValueError("文件内容为空")

    header_raw = raw_rows[0]
    norm_idx: dict[str, int] = {}
    for idx, cell_val in enumerate(header_raw):
        key = re.sub(r"\s+", "", clean_cell(cell_val)).lower()
        if key and key not in norm_idx:
            norm_idx[key] = idx

    def find_col(*aliases: str) -> int | None:
        for alias in aliases:
            k = re.sub(r"\s+", "", alias).lower()
            if k in norm_idx:
                return norm_idx[k]
        return None

    col_order = find_col("订单号", "订单编号", "order_no", "orderno", "order_id")
    col_vin = find_col("订单vin", "vin", "车架号", "车辆vin", "vin码")
    col_owner = find_col("车主id", "客户编号", "客户id", "owner_id", "customer_id")
    col_room = find_col("群id", "客户群id", "企微群id", "room_id", "chat_id")
    col_group_name = find_col("群名称", "群名", "客户群名称", "group_name")
    col_union = find_col("客户微信unionid", "微信unionid", "unionid", "wechat_unionid")
    col_ctime = find_col("群创建时间", "创建时间", "create_time", "group_create_time")

    if col_room is None or (col_vin is None and col_owner is None):
        raise ValueError("文件缺少必要列：需包含「群id」以及「订单vin（或车架号）」或「车主id」列")

    def cell_at(row: tuple[Any, ...], pos: int | None) -> Any:
        if pos is None or pos >= len(row):
            return None
        return row[pos]

    if col_vin is not None:
        dedup: dict[tuple[str, str], dict[str, str]] = {}
        rows_read = 0
        rows_skipped = 0
        for row in raw_rows[1:]:
            if not any(clean_cell(c) for c in row):
                continue
            rows_read += 1
            vin = _clean_id_cell(cell_at(row, col_vin)).upper()
            room_id = _clean_id_cell(cell_at(row, col_room))
            if not vin or not room_id:
                rows_skipped += 1
                continue
            order_no = _clean_id_cell(cell_at(row, col_order))
            owner_id = _clean_id_cell(cell_at(row, col_owner))
            unionid = _clean_id_cell(cell_at(row, col_union))
            ctime = _normalize_datetime_str(cell_at(row, col_ctime))

            key = (room_id, vin)
            prev = dedup.get(key)
            if prev is None:
                dedup[key] = {
                    "order_no": order_no,
                    "vin": vin,
                    "owner_id": owner_id,
                    "room_id": room_id,
                    "unionid": unionid,
                    "group_create_time": ctime,
                }
            else:
                if order_no and not prev["order_no"]:
                    prev["order_no"] = order_no
                if owner_id and not prev["owner_id"]:
                    prev["owner_id"] = owner_id
                if unionid and not prev["unionid"]:
                    prev["unionid"] = unionid
                if ctime and not prev["group_create_time"]:
                    prev["group_create_time"] = ctime

        if not dedup:
            raise ValueError("文件中未解析到有效的车架号与客户群记录")

        return {
            "mode": "order_group",
            "rows": list(dedup.values()),
            "rows_read": rows_read,
            "rows_skipped": rows_skipped,
        }

    # 无车架号列但含「群id + 车主id」：企微群成员-车主ID关联表
    dedup_mo: dict[tuple[str, str], dict[str, str]] = {}
    rows_read = 0
    rows_skipped = 0
    for row in raw_rows[1:]:
        if not any(clean_cell(c) for c in row):
            continue
        rows_read += 1
        room_id = _clean_id_cell(cell_at(row, col_room))
        owner_id = _clean_id_cell(cell_at(row, col_owner))
        if not room_id or not owner_id:
            rows_skipped += 1
            continue
        group_name = clean_cell(cell_at(row, col_group_name))
        key = (room_id, owner_id)
        prev = dedup_mo.get(key)
        if prev is None:
            dedup_mo[key] = {
                "room_id": room_id,
                "owner_id": owner_id,
                "group_name": group_name,
            }
        elif group_name and not prev["group_name"]:
            prev["group_name"] = group_name

    if not dedup_mo:
        raise ValueError("文件中未解析到有效的客户群与车主编号记录")

    return {
        "mode": "group_member_owner",
        "rows": list(dedup_mo.values()),
        "rows_read": rows_read,
        "rows_skipped": rows_skipped,
    }
