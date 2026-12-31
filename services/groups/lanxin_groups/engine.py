"""核心清洗引擎：联系人 110 家在网门店同步 + 车辆归属归集 + 原始门店映射 + 客户群归属分群。

设计原则：
1. 兰芯联络人（lanxin-contacts）在网门店为唯一标准门店池（当前 110 家、6 个售后区域）。
2. 人工确认（source='manual' / method='manual'）永远优先且不被自动同步覆盖；
   仅当目标门店在联系人系统退网时，自动降级为 pending 提醒重新分配。
3. 客户群归属遵循：人工指派 > 非门店/内部群识别 > 车辆归属门店（最新活跃售后店）> 原始门店映射 > 待人工分配池。
4. 所在城市无在网售后店且无车辆证据的群不强行跨城归店，统一进入「待人工分配」池并给出候选建议。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import config, db, owners

log = logging.getLogger(__name__)

# 常见县级市 / 区县 -> 所属地级市，用于准确做同城匹配
COUNTY_TO_CITY: dict[str, str] = {
    "义乌": "金华",
    "昆山": "苏州",
    "张家港": "苏州",
    "常熟": "苏州",
    "太仓": "苏州",
    "慈溪": "宁波",
    "余姚": "宁波",
    "鄞州": "宁波",
    "江阴": "无锡",
    "宜兴": "无锡",
    "锡山": "无锡",
    "晋江": "泉州",
    "石狮": "泉州",
    "顺德": "佛山",
    "南海": "佛山",
    "禅城": "佛山",
    "萧山": "杭州",
    "余杭": "杭州",
    "塘厦": "东莞",
    "寮步": "东莞",
    "番禺": "广州",
    "白云": "广州",
    "天河": "广州",
    "南山": "深圳",
    "福田": "深圳",
    "龙华": "深圳",
    "龙岗": "深圳",
    "宝安": "深圳",
    "普陀": "上海",
    "闵行": "上海",
    "浦东": "上海",
    "前滩": "上海",
    "朝阳": "北京",
    "五棵松": "北京",
    "海淀": "北京",
    "崂山": "青岛",
    "黄岛": "青岛",
    "江宁": "南京",
    "建邺": "南京",
    "空港": "天津",
    "北辰": "天津",
    "浐灞": "西安",
    "未央": "西安",
    "天府新区": "成都",
    "金牛": "成都",
    "武侯": "成都",
    "海峡路": "重庆",
    "九龙坡": "重庆",
    "渝北": "重庆",
    "汽博": "重庆",
    "道外": "哈尔滨",
    "香坊": "哈尔滨",
    "高坪": "南充",
    "汇川": "遵义",
    "河东": "临沂",
    "开平": "唐山",
    "邗江": "扬州",
    "安宁": "兰州",
    "西山": "昆明",
}

# 多店城市中的精确地标/片区关键词 -> 同城标准门店匹配关键词
DISTRICT_LANDMARKS: dict[str, list[tuple[str, str]]] = {
    "北京": [
        ("五方桥", "五方桥"),
        ("亮马", "亮马"),
    ],
    "上海": [
        ("闵行", "闵行"),
        ("浦东", "浦东"),
        ("前滩", "浦东"),
    ],
    "西安": [
        ("浐灞", "浐灞"),
        ("未央", "未央"),
        ("经开", "经开"),
    ],
    "成都": [
        ("天府新区", "天府新区"),
        ("机场路", "机场路"),
        ("金牛", "金牛"),
    ],
    "重庆": [
        ("海峡路", "海峡路"),
        ("九龙坡", "九龙坡"),
        ("汽博", "汽博"),
    ],
    "郑州": [
        ("经开", "经开"),
        ("郑东", "郑东"),
        ("北汽贸", "北汽贸"),
    ],
    "广州": [
        ("番禺", "番禺"),
        ("龙洞", "龙洞"),
    ],
    "杭州": [
        ("西溪", "西溪"),
        ("余杭", "余杭"),
    ],
    "武汉": [
        ("光谷", "光谷"),
        ("龙阳", "龙阳"),
        ("001", "001"),
        ("旗舰", "001"),
    ],
    "合肥": [
        ("庐阳", "庐阳"),
        ("包河", "包河"),
    ],
    "宁波": [
        ("海曙", "海曙"),
        ("江北", "江北"),
    ],
    "石家庄": [
        ("桥西", "桥西"),
        ("新华", "新华"),
    ],
    "贵阳": [
        ("观山湖", "观山湖"),
        ("花溪", "花溪"),
    ],
    "长沙": [
        ("中南", "中南"),
        ("麓谷", "麓谷"),
    ],
    "青岛": [
        ("市北", "市北"),
        ("长沙路", "长沙路"),
    ],
    "佛山": [
        ("禅城", "禅城"),
        ("海八路", "海八路"),
    ],
    "金华": [
        ("义乌", "义乌"),
        ("金东", "金东"),
    ],
    "乌鲁木齐": [
        ("喀什西路", "喀什西路"),
    ],
}

NON_STORE_KEYWORDS = (
    "测试体验门店",
    "虚拟店",
    "联名店",
    "工厂自提",
    "测试门店",
)

NON_STORE_DEPT_KEYWORDS = (
    "卓联信息科技",
    "企微运营组",
    "企微顾问组",
    "微盛",
    "测试体验门店",
    "工厂自提虚拟店",
    "罗伦士联名店",
)

NON_STORE_GROUP_KEYWORDS = (
    "懂车帝智能DCC",
    "掩码对接客服群",
    "掩码试点对接群",
    "测试群",
)

PLATE_RE = re.compile(
    r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
    r"[A-HJ-NP-Z][A-HJ-NP-Z0-9]{5,6}[挂学警港澳]?"
)
PHONE_RE = re.compile(r"1[3-9]\d{9}")


def normalize_store_name(name: str | None) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(]\s*[Tt]\s*[）)]$", "", text).strip()
    text = re.sub(r"[（(][^）)]*预约[^）)]*[）)]$", "", text).strip()
    text = re.sub(r"\s+", "", text)
    return text


def strip_brand_prefix(name: str) -> str:
    text = normalize_store_name(name)
    for prefix in ("云驰汽车", "云驰"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


def is_non_store_name(name: str | None) -> bool:
    text = str(name or "").strip()
    return bool(text) and any(kw in text for kw in NON_STORE_KEYWORDS)


def is_non_store_group(owner_dept: str | None, group_name: str | None, raw_store: str | None) -> bool:
    dept = str(owner_dept or "").strip()
    gname = str(group_name or "").strip()
    rst = str(raw_store or "").strip()
    if rst and is_non_store_name(rst):
        return True
    if any(kw in gname for kw in NON_STORE_GROUP_KEYWORDS):
        return True
    if not rst:
        if any(kw in dept for kw in NON_STORE_DEPT_KEYWORDS):
            return True
        # 仅在公司根节点且无门店路径的内部对接群
        if dept == "云驰汽车集团股份有限公司云驰汽车科技公司":
            return True
    return False


def _clean_city(city: str | None, store_name: str = "") -> str:
    c = str(city or "").strip().rstrip("市")
    if not c:
        return ""
    # 防护：联系人库里偶发把外市门店的 city 错填为其它城市（如 长治潞州 填成了 保定市）
    # 若门店名里不包含该城市名，但门店名包含另一个已知城市，优先相信门店名
    if store_name and c not in store_name:
        return ""
    return c


def _infer_city_from_name(name: str, known_cities: list[str]) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    for city in known_cities:
        if city and city in text:
            return city
    for county, city in COUNTY_TO_CITY.items():
        if county in text:
            return city
    return ""


# ------------------------------------------------------------------ 1. Contacts sync

def _clean_contact_person_name(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if _normalize_mobile_str(text):
        return ""
    return text


def _normalize_contact_record(raw: dict[str, Any], *, seq_default: int = 0) -> dict[str, Any]:
    """统一规整来自 contacts.sqlite3 / store_directory.json / HTTP 目录的门店记录（兼容 v1 与 v2）。"""
    sup = raw.get("supervisor")
    sup_name = _clean_contact_person_name(raw.get("supervisor_name"))
    sup_oid = ""
    if isinstance(sup, dict):
        if not sup_name:
            sup_name = _clean_contact_person_name(sup.get("name"))
        sup_oid = str(sup.get("open_id") or "").strip()
    elif isinstance(sup, str) and not sup_name:
        sup_name = _clean_contact_person_name(sup)

    mgr_names: list[str] = []
    mgr_oid_ready = False
    raw_mgrs = raw.get("service_managers")
    if isinstance(raw_mgrs, str) and raw_mgrs.strip():
        try:
            raw_mgrs = json.loads(raw_mgrs)
        except ValueError:
            raw_mgrs = [x.strip() for x in raw_mgrs.split(",") if x.strip()]
    if isinstance(raw_mgrs, list):
        for item in raw_mgrs:
            if isinstance(item, dict):
                nm = _clean_contact_person_name(item.get("name"))
                if nm and nm not in mgr_names:
                    mgr_names.append(nm)
                if str(item.get("open_id") or "").strip():
                    mgr_oid_ready = True
            elif isinstance(item, str):
                nm = _clean_contact_person_name(item)
                if nm and nm not in mgr_names:
                    mgr_names.append(nm)

    feishu_ready = 1 if (bool(raw.get("feishu_ready")) or bool(sup_oid) or mgr_oid_ready) else 0
    return {
        "code": str(raw.get("code") or "").strip().upper(),
        "name": str(raw.get("name") or "").strip(),
        "region": str(raw.get("region") or "").strip(),
        "province": str(raw.get("province") or "").strip(),
        "city": str(raw.get("city") or "").strip(),
        "district": str(raw.get("district") or "").strip(),
        "status": "retired" if str(raw.get("status") or "active").strip() == "retired" else "active",
        "seq": int(raw.get("seq") or seq_default or 0),
        "full_name": str(raw.get("full_name") or "").strip(),
        "legacy_code": str(raw.get("legacy_code") or "").strip().upper(),
        "legacy_name": str(raw.get("legacy_name") or "").strip(),
        "store_type": str(raw.get("store_type") or "").strip(),
        "store_func": str(raw.get("store_func") or "").strip(),
        "address": str(raw.get("address") or "").strip(),
        "email": str(raw.get("email") or "").strip(),
        "joined_at": str(raw.get("joined_at") or "").strip(),
        "supervisor_name": sup_name,
        "service_managers": mgr_names,
        "feishu_ready": feishu_ready,
        "tech_support": str(raw.get("tech_support") or "").strip(),
        "tech_director": str(raw.get("tech_director") or "").strip(),
        "tech_region": str(raw.get("tech_region") or "").strip(),
        "note": str(raw.get("note") or "").strip(),
        "retired_at": str(raw.get("retired_at") or "").strip(),
        "retired_reason": str(raw.get("retired_reason") or "").strip(),
    }


def load_contacts_records(
    *,
    contacts_export: str | Path | None = None,
    contacts_db: str | Path | None = None,
    contacts_url: str | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """从兰芯联络人加载全部门店（在网+退网，含 v2 全量扩展字段与服务团队），返回 (records, version_str)。"""
    # 1) 优先读 contacts.sqlite3（同时含在网与退网门店，信息最全）
    cdb = Path(contacts_db) if contacts_db else config.contacts_db_path()
    if cdb and cdb.is_file():
        conn = db.connect_ro(cdb)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stores)")}
            want_cols = [
                "code", "name", "region", "province", "city", "district", "status", "seq",
                "full_name", "legacy_code", "legacy_name", "store_type", "store_func",
                "address", "email", "joined_at", "tech_support", "tech_director",
                "tech_region", "note", "retired_at", "retired_reason",
            ]
            select_exprs = [c if c in cols else f"'' AS {c}" for c in want_cols]
            raw_stores = [
                dict(r)
                for r in conn.execute(
                    f"SELECT {', '.join(select_exprs)} FROM stores ORDER BY status, seq, code"
                )
            ]

            # 同步读取门店联络人（服务督导 + 售后负责人姓名及飞书 open_id 就绪状态，绝不导出手机号）
            sup_by_store: dict[str, tuple[str, bool]] = {}
            mgrs_by_store: dict[str, list[tuple[str, bool]]] = defaultdict(list)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "store_contacts" in tables:
                sc_cols = {r[1] for r in conn.execute("PRAGMA table_info(store_contacts)")}
                oid_expr = "open_id" if "open_id" in sc_cols else "'' AS open_id"
                for cr in conn.execute(
                    f"SELECT store_code, role, slot, name, {oid_expr} "
                    "FROM store_contacts ORDER BY store_code, role, slot"
                ):
                    scode = str(cr["store_code"] or "").strip().upper()
                    role = str(cr["role"] or "").strip()
                    cname = _clean_contact_person_name(cr["name"])
                    has_oid = bool(str(cr["open_id"] or "").strip())
                    if not scode:
                        continue
                    if role == "supervisor":
                        if cname or has_oid:
                            prev_n, prev_o = sup_by_store.get(scode, ("", False))
                            sup_by_store[scode] = (cname or prev_n, prev_o or has_oid)
                    elif role == "service_manager":
                        if cname or has_oid:
                            mgrs_by_store[scode].append((cname, has_oid))

            region_sup: dict[str, tuple[str, bool]] = {}
            if "supervisors" in tables and "supervisor_regions" in tables:
                s_cols = {r[1] for r in conn.execute("PRAGMA table_info(supervisors)")}
                oid_expr = "s.open_id" if "open_id" in s_cols else "'' AS open_id"
                for sr in conn.execute(
                    f"SELECT sr.region, s.name, {oid_expr} "
                    "FROM supervisor_regions sr JOIN supervisors s ON s.id = sr.supervisor_id"
                ):
                    reg_k = config.normalize_region(sr["region"])
                    sname = _clean_contact_person_name(sr["name"])
                    soid = bool(str(sr["open_id"] or "").strip())
                    if reg_k and (sname or soid):
                        region_sup[reg_k] = (sname, soid)

            records: list[dict[str, Any]] = []
            for idx, r in enumerate(raw_stores, 1):
                code = str(r.get("code") or "").strip().upper()
                if not code:
                    continue
                reg_k = config.normalize_region(r.get("region"))
                s_name, s_oid = sup_by_store.get(code, ("", False))
                if not s_name and reg_k in region_sup:
                    s_name, reg_oid = region_sup[reg_k]
                    s_oid = s_oid or reg_oid
                mgr_items = mgrs_by_store.get(code, [])
                mgr_names: list[str] = []
                mgr_oid = False
                for nm, has_oid in mgr_items:
                    if nm and nm not in mgr_names:
                        mgr_names.append(nm)
                    if has_oid:
                        mgr_oid = True
                r["supervisor_name"] = s_name
                r["service_managers"] = mgr_names
                r["feishu_ready"] = 1 if (s_oid or mgr_oid) else 0
                records.append(_normalize_contact_record(r, seq_default=idx))

            ver = ""
            if "meta" in tables:
                m = conn.execute("SELECT value FROM meta WHERE key='export_version'").fetchone()
                if m:
                    ver = str(m["value"])
            return records, ver
        finally:
            conn.close()

    # 2) 次选 store_directory.json
    cexp = Path(contacts_export) if contacts_export else config.contacts_export_path()
    if cexp and cexp.is_file():
        payload = json.loads(cexp.read_text(encoding="utf-8"))
        stores = payload.get("stores") or []
        return [
            _normalize_contact_record(s, seq_default=idx)
            for idx, s in enumerate(stores, 1)
            if isinstance(s, dict) and str(s.get("code") or "").strip()
        ], str(payload.get("version") or "")

    # 3) HTTP /api/v1/directory?include_retired=1
    curl = (contacts_url or config.contacts_url()).strip().rstrip("/")
    if curl:
        endpoint = curl if "/api/v1/directory" in curl else f"{curl}/api/v1/directory?include_retired=1"
        req = urllib.request.Request(endpoint, method="GET")
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        stores = payload.get("stores") or []
        return [
            _normalize_contact_record(s, seq_default=idx)
            for idx, s in enumerate(stores, 1)
            if isinstance(s, dict) and str(s.get("code") or "").strip()
        ], str(payload.get("version") or "")

    raise RuntimeError("未找到兰芯联络人数据源（contacts.sqlite3 / store_directory.json / LANXIN_CONTACTS_URL）")


def _func_segment_slug(store_func: str) -> str:
    clean = str(store_func or "").strip()
    if clean in config.STORE_FUNC_SLUGS:
        return config.STORE_FUNC_SLUGS[clean]
    digest = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:8]
    return f"func-{digest}"


def sync_contacts(
    conn: sqlite3.Connection,
    *,
    records: list[dict[str, Any]] | None = None,
    contacts_version: str = "",
    contacts_export: str | Path | None = None,
    contacts_db: str | Path | None = None,
    contacts_url: str | None = None,
    reportdb_path: str | Path | None = None,
) -> dict[str, int]:
    """同步联系人门店主表（含 20+ 扩展字段），自动补入原门店映射，维护内置分群，并降级已退网旧映射。"""
    if records is None:
        records, contacts_version = load_contacts_records(
            contacts_export=contacts_export,
            contacts_db=contacts_db,
            contacts_url=contacts_url,
        )
    now = config.now_beijing()
    seen_codes: set[str] = set()
    active_codes: set[str] = set()
    by_region: dict[str, list[str]] = defaultdict(list)
    direct_codes: list[str] = []
    agency_codes: list[str] = []
    has_store_type_data = False
    by_func: dict[str, list[str]] = defaultdict(list)
    legacy_entries: list[tuple[str, str, str]] = []  # (code, legacy_code, legacy_name)

    with conn:
        for idx, raw_rec in enumerate(records, 1):
            rec = _normalize_contact_record(raw_rec, seq_default=idx)
            code = rec["code"]
            name = rec["name"]
            if not code or not name:
                continue
            status = rec["status"]
            region = config.normalize_region(rec["region"])
            province = rec["province"]
            city = rec["city"]
            district = rec["district"]
            seq = int(rec["seq"] or idx)
            store_type = rec["store_type"]
            store_func = rec["store_func"]
            legacy_code = rec["legacy_code"]
            legacy_name = rec["legacy_name"]
            mgrs_json = json.dumps(rec["service_managers"], ensure_ascii=False)

            seen_codes.add(code)
            if status == "active":
                active_codes.add(code)
                if region:
                    by_region[region].append(code)
                if store_type:
                    has_store_type_data = True
                    if store_type == "直营店" or "直营" in store_type:
                        direct_codes.append(code)
                    elif store_type == "代理店" or "代理" in store_type:
                        agency_codes.append(code)
                if store_func:
                    by_func[store_func].append(code)
                if legacy_name or (legacy_code and legacy_code != code):
                    legacy_entries.append((code, legacy_code, legacy_name))

            conn.execute(
                """
                INSERT INTO canonical_stores(
                    code, name, region, province, city, district, status, seq,
                    full_name, legacy_code, legacy_name, store_type, store_func,
                    address, email, joined_at, supervisor_name, service_managers_json,
                    feishu_ready, tech_support, tech_director, tech_region,
                    note, retired_at, retired_reason, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    region = excluded.region,
                    province = excluded.province,
                    city = excluded.city,
                    district = excluded.district,
                    status = excluded.status,
                    seq = excluded.seq,
                    full_name = excluded.full_name,
                    legacy_code = excluded.legacy_code,
                    legacy_name = excluded.legacy_name,
                    store_type = excluded.store_type,
                    store_func = excluded.store_func,
                    address = excluded.address,
                    email = excluded.email,
                    joined_at = excluded.joined_at,
                    supervisor_name = excluded.supervisor_name,
                    service_managers_json = excluded.service_managers_json,
                    feishu_ready = excluded.feishu_ready,
                    tech_support = excluded.tech_support,
                    tech_director = excluded.tech_director,
                    tech_region = excluded.tech_region,
                    note = excluded.note,
                    retired_at = excluded.retired_at,
                    retired_reason = excluded.retired_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    code, name, region, province, city, district, status, seq,
                    rec["full_name"], legacy_code, legacy_name, store_type, store_func,
                    rec["address"], rec["email"], rec["joined_at"], rec["supervisor_name"],
                    mgrs_json, int(rec["feishu_ready"]), rec["tech_support"],
                    rec["tech_director"], rec["tech_region"], rec["note"],
                    rec["retired_at"], rec["retired_reason"], now,
                ),
            )

        # 不再存在于联系人库的门店标记为 retired（不硬删，以免破坏历史审计）
        if seen_codes:
            placeholders = ",".join("?" for _ in seen_codes)
            conn.execute(
                f"UPDATE canonical_stores SET status='retired', updated_at=? WHERE code NOT IN ({placeholders})",
                [now, *sorted(seen_codes)],
            )

        # 退网门店不再作为有效目标：指向退网门店的映射/群自动降级为 pending 提醒人工重指派
        if active_codes:
            placeholders = ",".join("?" for _ in active_codes)
            conn.execute(
                f"""
                UPDATE store_mappings
                SET target_code = NULL, status = 'pending',
                    note = CASE WHEN note = '' THEN '原目标门店已退网，请重新分配' ELSE note END,
                    updated_at = ?
                WHERE target_code IS NOT NULL AND target_code NOT IN ({placeholders})
                """,
                [now, *sorted(active_codes)],
            )
            conn.execute(
                f"""
                UPDATE group_assignments
                SET target_code = NULL, target_name = '', target_region = '',
                    status = 'pending', method = 'pending_retired_target',
                    note = CASE WHEN note = '' THEN '原目标门店已退网，请重新分配' ELSE note END,
                    updated_at = ?
                WHERE target_code IS NOT NULL AND target_code NOT IN ({placeholders})
                """,
                [now, *sorted(active_codes)],
            )

        # 自动联动 1：将源表原门店名称 / 原代码自动补入「门店关联」（绝不覆盖人工确认 source='manual'）
        for code, legacy_code, legacy_name in legacy_entries:
            key_name = legacy_name or legacy_code
            if not key_name:
                continue
            existing_mp = conn.execute(
                "SELECT source FROM store_mappings WHERE raw_name = ?",
                (key_name,),
            ).fetchone()
            if existing_mp is not None and str(existing_mp["source"] or "") == "manual":
                continue
            conn.execute(
                """
                INSERT INTO store_mappings(
                    raw_name, raw_code, target_code, status, source, confidence,
                    group_count, robot_group_count, evidence_json, note, updated_at, updated_by
                ) VALUES (?, ?, ?, 'mapped', 'contacts_legacy', 'high', 0, 0, ?, '', ?, 'system')
                ON CONFLICT(raw_name) DO UPDATE SET
                    raw_code = CASE WHEN excluded.raw_code != '' THEN excluded.raw_code ELSE store_mappings.raw_code END,
                    target_code = excluded.target_code,
                    status = 'mapped',
                    source = 'contacts_legacy',
                    confidence = 'high',
                    evidence_json = excluded.evidence_json,
                    updated_at = excluded.updated_at,
                    updated_by = 'system'
                WHERE store_mappings.source != 'manual'
                """,
                (
                    key_name,
                    legacy_code,
                    code,
                    json.dumps({"legacy_code": legacy_code, "legacy_name": legacy_name}, ensure_ascii=False),
                    now,
                ),
            )

        # 自动联动 2：维护系统分群（全部在网 + 6 大售后区域 + 权威直营/代理 + 常用门店功能）
        _upsert_system_segment(
            conn,
            slug="all-active",
            name="全部在网售后门店",
            category="system",
            description="当前全部在网考核售后门店",
            color="blue",
            sort_order=1,
            store_codes=sorted(active_codes),
            now=now,
        )
        for order_idx, reg in enumerate(config.STANDARD_REGIONS, 10):
            slug = config.REGION_SLUGS[reg]
            _upsert_system_segment(
                conn,
                slug=slug,
                name=f"{reg}门店",
                category="region",
                description="",
                color="geekblue",
                sort_order=order_idx,
                store_codes=sorted(by_region.get(reg, [])),
                now=now,
            )

        if has_store_type_data:
            _upsert_system_segment(
                conn,
                slug="direct-stores",
                name="直营门店",
                category="system",
                description="直营体系在网售后门店",
                color="purple",
                sort_order=20,
                store_codes=sorted(set(direct_codes)),
                now=now,
            )
            if agency_codes:
                _upsert_system_segment(
                    conn,
                    slug="agency-stores",
                    name="代理门店",
                    category="system",
                    description="代理体系在网售后门店",
                    color="blue",
                    sort_order=21,
                    store_codes=sorted(set(agency_codes)),
                    now=now,
                )
            else:
                conn.execute("DELETE FROM segments WHERE slug = 'agency-stores' AND is_system = 1")
        else:
            # 兼容旧版未含门店类型的数据源：保留 reportdb 播种逻辑
            _seed_direct_segment_if_missing(conn, active_codes, reportdb_path=reportdb_path, now=now)

        active_func_slugs: set[str] = set()
        func_order = 30
        for fn_name, fn_codes in sorted(by_func.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            uniq_codes = sorted(set(fn_codes))
            if fn_name not in config.STORE_FUNC_SLUGS and len(uniq_codes) < 3:
                continue
            fslug = _func_segment_slug(fn_name)
            active_func_slugs.add(fslug)
            display_name = fn_name if fn_name.endswith(("店", "中心", "展厅")) else f"{fn_name}门店"
            _upsert_system_segment(
                conn,
                slug=fslug,
                name=display_name,
                category="system",
                description="",
                color="geekblue",
                sort_order=func_order,
                store_codes=uniq_codes,
                now=now,
            )
            func_order += 1
        # 清理失效的旧功能分群
        for old_fn in list(conn.execute("SELECT slug FROM segments WHERE slug LIKE 'func-%' AND is_system = 1")):
            if str(old_fn["slug"]) not in active_func_slugs:
                conn.execute("DELETE FROM segments WHERE slug = ?", (old_fn["slug"],))

        db.clean_legacy_segment_descriptions(conn)

        # 同步已归属群的 target_name / target_region 与联系人最新名称/区域一致
        conn.execute(
            """
            UPDATE group_assignments
            SET target_name = (SELECT name FROM canonical_stores WHERE code = group_assignments.target_code),
                target_region = (SELECT region FROM canonical_stores WHERE code = group_assignments.target_code)
            WHERE target_code IS NOT NULL AND status = 'assigned'
            """
        )
        if contacts_version:
            db.set_meta(conn, "contacts_version", contacts_version)
        db.set_meta(conn, "contacts_synced_at", now)

    return {
        "active": len(active_codes),
        "retired": len(seen_codes) - len(active_codes),
        "regions": len(by_region),
    }


def _upsert_system_segment(
    conn: sqlite3.Connection,
    *,
    slug: str,
    name: str,
    category: str,
    description: str,
    color: str,
    sort_order: int,
    store_codes: list[str],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT INTO segments(slug, name, category, description, color, is_system, sort_order, created_at, updated_at, created_by, updated_by)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 'system', 'system')
        ON CONFLICT(slug) DO UPDATE SET
            name = excluded.name,
            category = excluded.category,
            description = excluded.description,
            color = excluded.color,
            is_system = 1,
            sort_order = excluded.sort_order,
            updated_at = excluded.updated_at,
            updated_by = 'system'
        """,
        (slug, name, category, description, color, sort_order, now, now),
    )
    conn.execute("DELETE FROM segment_stores WHERE segment_slug = ?", (slug,))
    conn.executemany(
        "INSERT OR IGNORE INTO segment_stores(segment_slug, store_code, added_at, added_by) VALUES (?, ?, ?, 'system')",
        [(slug, code, now) for code in store_codes],
    )
    # 清理与系统门店分群重名的旧 manual/影子 user_cohorts 行（含明细），避免遮蔽内置实时解析
    shadow = conn.execute(
        "SELECT id FROM user_cohorts WHERE id = ? AND entity_type = 'store' AND cohort_mode IN ('manual', 'builtin', 'base')",
        (slug,),
    ).fetchone()
    if shadow is not None:
        conn.execute("DELETE FROM user_cohort_records WHERE cohort_id = ?", (slug,))
        conn.execute(
            "DELETE FROM user_cohorts WHERE id = ? AND entity_type = 'store' AND cohort_mode IN ('manual', 'builtin', 'base')",
            (slug,),
        )


def _seed_direct_segment_if_missing(
    conn: sqlite3.Connection,
    active_codes: set[str],
    *,
    reportdb_path: str | Path | None = None,
    now: str,
) -> None:
    if conn.execute("SELECT 1 FROM segments WHERE slug = 'direct-stores'").fetchone():
        # 若已有该分群，只剔除已退网门店，不覆盖人工编辑
        if active_codes:
            ph = ",".join("?" for _ in active_codes)
            conn.execute(
                f"DELETE FROM segment_stores WHERE segment_slug='direct-stores' AND store_code NOT IN ({ph})",
                sorted(active_codes),
            )
        return
    rdb_p = Path(reportdb_path) if reportdb_path else config.source_db_paths().get("reportdb")
    if not rdb_p or not rdb_p.is_file():
        return
    try:
        rdb = db.connect_ro(rdb_p)
        try:
            direct_codes = [
                str(r["code"]).strip()
                for r in rdb.execute(
                    "SELECT code FROM stores WHERE direct_order IS NOT NULL ORDER BY direct_order"
                )
                if str(r["code"]).strip() in active_codes
            ]
        finally:
            rdb.close()
    except sqlite3.Error:
        return
    if not direct_codes:
        return
    conn.execute(
        """
        INSERT INTO segments(slug, name, category, description, color, is_system, sort_order, created_at, updated_at, created_by, updated_by)
        VALUES ('direct-stores', '直营门店', 'custom', '直营体系在网售后门店', 'purple', 0, 50, ?, ?, 'system', 'system')
        """,
        (now, now),
    )
    conn.executemany(
        "INSERT OR IGNORE INTO segment_stores(segment_slug, store_code, added_at, added_by) VALUES ('direct-stores', ?, ?, 'system')",
        [(code, now) for code in direct_codes],
    )


# ------------------------------------------------------------------ 2. Vehicle & Owner attribution sync

def sync_vehicles(
    conn: sqlite3.Connection,
    *,
    reportdb_path: str | Path | None = None,
    stores_db_path: str | Path | None = None,
    ykyd_db_path: str | Path | None = None,
    vehicle_files_xlsx_path: str | Path | None = None,
    customer_info_xlsx_path: str | Path | None = None,
    relations_xlsx_path: str | Path | None = None,
    vehicles_csv_path: str | Path | None = None,
    users_csv_path: str | Path | None = None,
    reset_from_dms: bool = False,
) -> dict[str, Any]:
    """归集车辆归属门店（VIN -> 在网标准门店）与车主档案（DMS 三表基准 + 多对多角色关系）。

    当启用 `reset_from_dms=True` 或检测到 DMS 车辆档案/客户信息工作簿且未显式传入历史 CSV 时，
    严格以 DMS 权威三表作为基准源执行全量重刷，彻底清除历史 CSV 遗留脏数据。
    """
    active_rows = list(conn.execute("SELECT code, name, full_name, legacy_name, legacy_code FROM canonical_stores WHERE status='active'"))
    active = {r["code"] for r in active_rows}
    if not active:
        return {"total": 0, "resolved": 0, "owners": 0, "owner_csv_stats": {}}
    active_by_name: dict[str, str] = {}
    active_by_norm: dict[str, str] = {}
    active_by_legacy_code: dict[str, str] = {}
    for r in active_rows:
        code_v = str(r["code"]).strip()
        leg_code = str(r["legacy_code"] or "").strip()
        if leg_code:
            active_by_legacy_code.setdefault(leg_code, code_v)
            active_by_legacy_code.setdefault(leg_code.upper(), code_v)
        for nm_field in ("name", "full_name", "legacy_name"):
            nm_v = str(r[nm_field] or "").strip()
            if nm_v:
                active_by_name.setdefault(nm_v, code_v)
                active_by_norm.setdefault(normalize_store_name(nm_v), code_v)
    # 加载已映射的 store_mappings（仅指向 110 家在网标准门店），确保 DMS 同步向标准门店对齐
    for mp in conn.execute(
        "SELECT raw_name, raw_code, target_code FROM store_mappings WHERE status = 'mapped' AND target_code IS NOT NULL"
    ):
        tc_m = str(mp["target_code"] or "").strip()
        if tc_m not in active:
            continue
        rn_m = str(mp["raw_name"] or "").strip()
        rc_m = str(mp["raw_code"] or "").strip()
        if rc_m:
            active_by_legacy_code.setdefault(rc_m, tc_m)
            active_by_legacy_code.setdefault(rc_m.upper(), tc_m)
        if rn_m:
            active_by_name.setdefault(rn_m, tc_m)
            active_by_norm.setdefault(normalize_store_name(rn_m), tc_m)

    paths = config.source_db_paths()
    rdb_p = Path(reportdb_path) if reportdb_path else paths.get("reportdb")
    sdb_p = Path(stores_db_path) if stores_db_path else paths.get("stores")
    ydb_p = Path(ykyd_db_path) if ykyd_db_path else paths.get("ykyd")

    csv_paths = config.owner_csv_paths()
    vf_xlsx = Path(vehicle_files_xlsx_path) if vehicle_files_xlsx_path else csv_paths.get("vehicle_files_xlsx")
    ci_xlsx = Path(customer_info_xlsx_path) if customer_info_xlsx_path else csv_paths.get("customer_info_xlsx")
    r_xlsx = Path(relations_xlsx_path) if relations_xlsx_path else csv_paths.get("relations_xlsx")

    has_dms_3table_anchor = bool(
        (vf_xlsx and vf_xlsx.is_file()) or (ci_xlsx and ci_xlsx.is_file())
    )
    explicit_legacy_csv = bool(vehicles_csv_path or users_csv_path)
    effective_reset = bool(reset_from_dms) or (has_dms_3table_anchor and not explicit_legacy_csv)

    v_csv = None if effective_reset else (Path(vehicles_csv_path) if vehicles_csv_path else csv_paths.get("vehicles_csv"))
    u_csv = None if effective_reset else (Path(users_csv_path) if users_csv_path else csv_paths.get("users_csv"))

    owner_bundle = owners.load_owner_csvs(
        vehicle_files_xlsx=vf_xlsx,
        customer_info_xlsx=ci_xlsx,
        relations_xlsx=r_xlsx,
        vehicles_csv=v_csv,
        users_csv=u_csv,
        reset_from_dms=effective_reset,
    )
    strict_dms_vins = effective_reset and bool(owner_bundle["vehicles"])

    vehicles: dict[str, dict[str, str]] = {}

    def touch(vin: str) -> dict[str, str]:
        v = vehicles.get(vin)
        if v is None:
            v = {
                "vin": vin,
                "plate": "",
                "user_phone_hash": "",
                "owner_phone_hash": "",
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
                "target_code": "",
                "source": "",
            }
            vehicles[vin] = v
        return v

    def _match_active_by_name(name: str) -> str:
        nm = str(name or "").strip()
        if not nm:
            return ""
        return active_by_name.get(nm) or active_by_norm.get(normalize_store_name(nm)) or ""

    # 在 DMS 全量重刷模式下，先以 DMS 三表车辆清单作为唯一全集，后续仅补齐归属店/车牌而不注入库外脏 VIN
    if strict_dms_vins:
        for vin in owner_bundle["vehicles"]:
            touch(vin)

    # 1) reportdb latest snapshot (freshest DMS aftersales store)
    if rdb_p and rdb_p.is_file():
        try:
            rdb = db.connect_ro(rdb_p)
            try:
                snap_row = rdb.execute("SELECT MAX(snapshot_date) FROM snapshots").fetchone()
                snap = snap_row[0] if snap_row else None
                if snap:
                    for tbl in ("task_items", "first_service", "second_service", "new_policy", "renewal"):
                        try:
                            for r in rdb.execute(
                                f"SELECT vin, store_code FROM {tbl} "
                                "WHERE snapshot_date = ? AND trim(ifnull(vin,'')) != ''",
                                (snap,),
                            ):
                                vin = str(r["vin"]).strip().upper()
                                code = str(r["store_code"] or "").strip()
                                if not vin or (strict_dms_vins and vin not in vehicles):
                                    continue
                                rec = touch(vin)
                                if code in active and not rec["target_code"]:
                                    rec["target_code"] = code
                                    rec["source"] = f"reportdb:{tbl}"
                                if code and not rec["own_store_code"]:
                                    rec["own_store_code"] = code
                        except sqlite3.Error:
                            continue
            finally:
                rdb.close()
        except sqlite3.Error as exc:
            log.warning("读取 reportdb 失败：%s", exc)

    # 2) DMS 三表融合结果（车辆档案 + 客户信息 + 客户车辆关系，或历史 CSV）
    for vin, cv in owner_bundle["vehicles"].items():
        rec = touch(vin)
        for fld in (
            "owner_id",
            "user_id",
            "brand",
            "aftersales_series",
            "series",
            "model",
            "base_model",
            "sale_model",
            "body_color",
            "production_date",
            "sales_channel",
            "plate",
            "user_phone_hash",
            "owner_phone_hash",
            "data_type",
            "vip_level",
            "vip_attr",
            "abnormal_tag",
            "delivery_date",
            "relation_created_at",
            "owner_name",
            "user_name",
            "owner_phone",
            "user_phone",
            "owner_name_masked",
            "user_name_masked",
            "own_store_name",
            "delivery_store_name",
        ):
            val = cv.get(fld)
            if val:
                rec[fld] = val
        own_code = cv["own_store_code"]
        deliv_code = cv["delivery_store_code"] or cv["store_code"]
        if own_code:
            rec["own_store_code"] = own_code
        elif deliv_code and not rec["own_store_code"]:
            rec["own_store_code"] = deliv_code
        if deliv_code:
            rec["delivery_store_code"] = deliv_code
        if not rec["target_code"]:
            if own_code in active:
                rec["target_code"] = own_code
                rec["source"] = "dms_relations_own"
            elif own_code and own_code not in owners.VIRTUAL_STORE_CODES and (
                own_code in active_by_legacy_code or own_code.upper() in active_by_legacy_code
            ):
                rec["target_code"] = active_by_legacy_code.get(own_code) or active_by_legacy_code[own_code.upper()]
                rec["source"] = "dms_relations_own_mapped"
            else:
                matched_own = _match_active_by_name(rec["own_store_name"]) if own_code not in owners.VIRTUAL_STORE_CODES else ""
                if matched_own:
                    rec["target_code"] = matched_own
                    rec["source"] = "dms_relations_own_name"

    # 3) stores.sqlite3 vehicle_attr
    if sdb_p and sdb_p.is_file():
        try:
            sdb = db.connect_ro(sdb_p)
            try:
                for r in sdb.execute(
                    "SELECT vin, sale_store_code, own_store_code, as_store_code, as_source FROM vehicle_attr"
                ):
                    vin = str(r["vin"] or "").strip().upper()
                    if not vin or (strict_dms_vins and vin not in vehicles):
                        continue
                    rec = touch(vin)
                    as_code = str(r["as_store_code"] or "").strip()
                    own_code = str(r["own_store_code"] or "").strip()
                    if own_code and not rec["own_store_code"]:
                        rec["own_store_code"] = own_code
                    if not rec["target_code"]:
                        if as_code in active:
                            rec["target_code"] = as_code
                            rec["source"] = f"stores_as:{r['as_source'] or ''}"
                        elif own_code in active:
                            rec["target_code"] = own_code
                            rec["source"] = "stores_own"
            finally:
                sdb.close()
        except sqlite3.Error as exc:
            log.warning("读取 stores.sqlite3 失败：%s", exc)

    # 4) 交付门店编码 / 名称兜底（仅当命中 110 家标准门店或已确认映射时）
    for vin, cv in owner_bundle["vehicles"].items():
        rec = vehicles[vin]
        if not rec["target_code"]:
            fallback_code = cv["delivery_store_code"] or cv["store_code"]
            if fallback_code in active:
                rec["target_code"] = fallback_code
                rec["source"] = "owner_csv_store"
            elif fallback_code and fallback_code not in owners.VIRTUAL_STORE_CODES and (
                fallback_code in active_by_legacy_code or fallback_code.upper() in active_by_legacy_code
            ):
                rec["target_code"] = active_by_legacy_code.get(fallback_code) or active_by_legacy_code[fallback_code.upper()]
                rec["source"] = "owner_csv_store_mapped"
            else:
                matched_deliv = _match_active_by_name(rec["delivery_store_name"]) if fallback_code not in owners.VIRTUAL_STORE_CODES else ""
                if matched_deliv:
                    rec["target_code"] = matched_deliv
                    rec["source"] = "dms_delivery_store_name"

    # 5) ykyd.sqlite3 vehicle (历史车牌、own_store_code 兜底)
    if ydb_p and ydb_p.is_file():
        try:
            ydb = db.connect_ro(ydb_p)
            try:
                for r in ydb.execute(
                    "SELECT vin, plate, plate_norm, user_phone, own_store_code FROM vehicle"
                ):
                    vin = str(r["vin"] or "").strip().upper()
                    if not vin or (strict_dms_vins and vin not in vehicles):
                        continue
                    rec = touch(vin)
                    plate = owners.normalize_plate(r["plate_norm"] or r["plate"] or "")
                    if plate and not rec["plate"]:
                        rec["plate"] = plate
                    phash = owners.hash_phone(r["user_phone"] or "")
                    if phash and not rec["user_phone_hash"]:
                        rec["user_phone_hash"] = phash
                    own_code = str(r["own_store_code"] or "").strip()
                    if own_code and not rec["own_store_code"]:
                        rec["own_store_code"] = own_code
                    if not rec["target_code"] and own_code in active:
                        rec["target_code"] = own_code
                        rec["source"] = "ykyd_own"
            finally:
                ydb.close()
        except sqlite3.Error as exc:
            log.warning("读取 ykyd.sqlite3 vehicle 失败：%s", exc)

    now = config.now_beijing()
    with conn:
        conn.execute("DELETE FROM owner_vehicles")
        conn.execute("DELETE FROM vehicle_attribution")
        conn.executemany(
            """
            INSERT INTO vehicle_attribution(
                vin, plate, user_phone_hash, owner_phone_hash, owner_id, user_id,
                brand, aftersales_series, series, model, base_model, sale_model,
                body_color, production_date, sales_channel,
                own_store_code, own_store_name, delivery_store_code, delivery_store_name,
                data_type, vip_level, vip_attr, abnormal_tag, delivery_date, relation_created_at,
                owner_name, user_name, owner_phone, user_phone,
                owner_name_masked, user_name_masked, target_code, source, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    v["vin"],
                    v["plate"],
                    v["user_phone_hash"],
                    v["owner_phone_hash"],
                    v["owner_id"],
                    v["user_id"],
                    v["brand"],
                    v["aftersales_series"],
                    v["series"],
                    v["model"],
                    v["base_model"],
                    v["sale_model"],
                    v["body_color"],
                    v["production_date"],
                    v["sales_channel"],
                    v["own_store_code"],
                    v["own_store_name"],
                    v["delivery_store_code"],
                    v["delivery_store_name"],
                    v["data_type"],
                    v["vip_level"],
                    v["vip_attr"],
                    v["abnormal_tag"],
                    v["delivery_date"],
                    v["relation_created_at"],
                    v["owner_name"],
                    v["user_name"],
                    v["owner_phone"],
                    v["user_phone"],
                    v["owner_name_masked"],
                    v["user_name_masked"],
                    v["target_code"] or None,
                    v["source"],
                    now,
                )
                for v in vehicles.values()
            ],
        )

        # 写入 owner_profiles 初始快照（企微反查、主归属门店与服务群明细在 sync_mappings_and_groups 中补全）
        conn.execute("DELETE FROM owner_profiles")
        if owner_bundle["profiles"]:
            conn.executemany(
                """
                INSERT INTO owner_profiles(
                    owner_id, customer_name, phone, address,
                    name_masked, phone_masked, phone_hash, csv_ewid,
                    external_userids_json, ewid_source, in_user_csv, vehicle_count,
                    owner_type, vip_level, vip_attr, series_json, channels_json,
                    primary_store_code, primary_store_name, primary_region,
                    linked_group_count,
                    customer_type, gender, customer_attr, id_type, city_region,
                    relation_roles_json, linked_groups_json,
                    first_delivery_date, latest_delivery_date,
                    active_vehicle_count, test_drive_vehicle_count,
                    abnormal_tags_json, data_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, '', '', 0, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        p["owner_id"],
                        p["customer_name"],
                        p["phone"],
                        p["address"],
                        p["name_masked"],
                        p["phone_masked"],
                        p["phone_hash"],
                        p["csv_ewid"],
                        json.dumps([p["csv_ewid"]] if p["csv_ewid"] else [], ensure_ascii=False),
                        "csv" if p["csv_ewid"] else "none",
                        p["in_user_csv"],
                        p["vehicle_count"],
                        p["owner_type"],
                        p["vip_level"],
                        p["vip_attr"],
                        json.dumps(p["series"], ensure_ascii=False),
                        json.dumps(p["channels"], ensure_ascii=False),
                        p["customer_type"],
                        p["gender"],
                        p["customer_attr"],
                        p["id_type"],
                        p["city_region"],
                        json.dumps(p["relation_roles"], ensure_ascii=False),
                        p["first_delivery_date"],
                        p["latest_delivery_date"],
                        p["active_vehicle_count"],
                        p["test_drive_vehicle_count"],
                        json.dumps(p["abnormal_tags"], ensure_ascii=False),
                        p["data_source"],
                        now,
                    )
                    for p in owner_bundle["profiles"].values()
                ],
            )
        if owner_bundle.get("owner_vehicles"):
            conn.executemany(
                """
                INSERT OR REPLACE INTO owner_vehicles(owner_id, vin, role, is_non_customer, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (ov["owner_id"], ov["vin"], ov["role"], ov["is_non_customer"], now)
                    for ov in owner_bundle["owner_vehicles"]
                ],
            )
        db.set_meta(conn, "owner_csv_stats", json.dumps(owner_bundle["stats"], ensure_ascii=False))
        if has_dms_3table_anchor or (r_xlsx and r_xlsx.is_file()):
            db.set_meta(conn, "owners_dms_synced_at", now)
        db.set_meta(
            conn,
            "dms_delivery_transitions",
            json.dumps(
                {
                    "by_code": owner_bundle["delivery_transitions"],
                    "by_name": owner_bundle["delivery_name_transitions"],
                    "code_names": owner_bundle["store_code_names"],
                },
                ensure_ascii=False,
            ),
        )

    resolved = sum(1 for v in vehicles.values() if v["target_code"])
    return {
        "total": len(vehicles),
        "resolved": resolved,
        "owners": len(owner_bundle["profiles"]),
        "owner_vehicle_links": len(owner_bundle.get("owner_vehicles") or []),
        "reset_from_dms": effective_reset,
        "owner_csv_stats": owner_bundle["stats"],
    }


# ------------------------------------------------------------------ 3. Store mappings & Group assignments

def _load_external_evidence(
    *,
    timeout_db_path: str | Path | None = None,
    stores_db_path: str | Path | None = None,
    ykyd_db_path: str | Path | None = None,
    scrm_cache_path: str | Path | None = None,
) -> dict[str, Any]:
    paths = config.source_db_paths()
    tdb_p = Path(timeout_db_path) if timeout_db_path else paths.get("timeout")
    sdb_p = Path(stores_db_path) if stores_db_path else paths.get("stores")
    ydb_p = Path(ykyd_db_path) if ykyd_db_path else paths.get("ykyd")
    cdb_p = Path(scrm_cache_path) if scrm_cache_path else paths.get("scrm_cache")

    chat_rows: dict[str, dict[str, Any]] = {}
    extra_raw_stores: set[str] = set()
    employee_names: set[str] = set()
    if tdb_p and tdb_p.is_file():
        tdb = db.connect_ro(tdb_p)
        try:
            cols = {r[1] for r in tdb.execute("PRAGMA table_info(chat_store)")}
            sel = [
                "room_id",
                "store",
                "raw_store" if "raw_store" in cols else "'' AS raw_store",
                "theater",
                "group_name",
                "in_robot",
                "create_time" if "create_time" in cols else "'' AS create_time",
                "owner_id" if "owner_id" in cols else "'' AS owner_id",
                "owner_name" if "owner_name" in cols else "'' AS owner_name",
                "owner_dept" if "owner_dept" in cols else "'' AS owner_dept",
                "member_count" if "member_count" in cols else "0 AS member_count",
            ]
            for r in tdb.execute(f"SELECT {', '.join(sel)} FROM chat_store"):
                rid = str(r["room_id"] or "").strip()
                if not rid:
                    continue
                owner_dept = str(r["owner_dept"] or "").strip()
                raw_store = str(r["raw_store"] or "").strip() or str(r["store"] or "").strip()
                if not raw_store and owner_dept:
                    for part in reversed([p.strip() for p in owner_dept.split("/") if p.strip()]):
                        if part.startswith("云驰"):
                            raw_store = part
                            break
                chat_rows[rid] = {
                    "room_id": rid,
                    "raw_store": raw_store,
                    "raw_theater": str(r["theater"] or "").strip(),
                    "group_name": str(r["group_name"] or "").strip(),
                    "in_robot": int(r["in_robot"] or 0),
                    "create_time": str(r["create_time"] or "").strip(),
                    "owner_id": str(r["owner_id"] or "").strip(),
                    "owner_name": str(r["owner_name"] or "").strip(),
                    "owner_dept": owner_dept,
                    "member_count": int(r["member_count"] or 0),
                }
            for r in tdb.execute("SELECT DISTINCT store FROM timeout_event WHERE trim(ifnull(store,'')) != ''"):
                extra_raw_stores.add(str(r["store"]).strip())
            try:
                emp_cols = {r[1] for r in tdb.execute("PRAGMA table_info(employee)")}
                if "name" in emp_cols:
                    for r in tdb.execute("SELECT name FROM employee WHERE trim(ifnull(name,'')) != ''"):
                        nm = str(r["name"] or "").strip()
                        if nm:
                            employee_names.add(nm)
            except sqlite3.Error:
                pass
        finally:
            tdb.close()

    # stores.sqlite3 metadata + link_candidate
    legacy_stores: dict[str, dict[str, Any]] = {}
    legacy_by_name: dict[str, str] = {}
    link_cands: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if sdb_p and sdb_p.is_file():
        try:
            sdb = db.connect_ro(sdb_p)
            try:
                for r in sdb.execute("SELECT code, name, kind, province, city FROM store"):
                    code = str(r["code"] or "").strip()
                    name = str(r["name"] or "").strip()
                    if code:
                        legacy_stores[code] = {
                            "code": code,
                            "name": name,
                            "kind": str(r["kind"] or ""),
                            "province": str(r["province"] or "").strip(),
                            "city": str(r["city"] or "").strip().rstrip("市"),
                        }
                    if name and code:
                        legacy_by_name[name] = code
                        legacy_by_name[normalize_store_name(name)] = code
                for r in sdb.execute(
                    "SELECT sales_code, aftersales_code, rank, vehicles, share, same_city, recommended "
                    "FROM link_candidate ORDER BY rank"
                ):
                    link_cands[str(r["sales_code"] or "").strip()].append(dict(r))
            finally:
                sdb.close()
        except sqlite3.Error as exc:
            log.warning("读取 stores.sqlite3 映射候选失败：%s", exc)

    # ykyd aliases + group_vehicle_link + contact_phone (hashed)
    aliases: dict[str, str] = {}
    gvl: dict[str, list[dict[str, Any]]] = defaultdict(list)
    phone_hash_to_ewids: dict[str, set[str]] = defaultdict(set)
    ewid_to_phone_hashes: dict[str, set[str]] = defaultdict(set)
    if ydb_p and ydb_p.is_file():
        try:
            ydb = db.connect_ro(ydb_p)
            try:
                for r in ydb.execute("SELECT alias, store_code FROM store_alias"):
                    a = str(r["alias"] or "").strip()
                    c = str(r["store_code"] or "").strip()
                    if a and c:
                        aliases[a] = c
                        aliases[normalize_store_name(a)] = c
                for r in ydb.execute(
                    "SELECT chat_id, vin, level, method, status FROM group_vehicle_link WHERE status != 'rejected'"
                ):
                    cid = str(r["chat_id"] or "").strip()
                    vin = str(r["vin"] or "").strip().upper()
                    if cid and vin:
                        gvl[cid].append(
                            {
                                "vin": vin,
                                "level": str(r["level"] or ""),
                                "method": str(r["method"] or ""),
                                "status": str(r["status"] or ""),
                            }
                        )
                try:
                    for r in ydb.execute("SELECT external_userid, phone FROM contact_phone WHERE active = 1"):
                        uid = str(r["external_userid"] or "").strip()
                        phash = owners.hash_phone(r["phone"] or "")
                        if uid and phash:
                            phone_hash_to_ewids[phash].add(uid)
                            ewid_to_phone_hashes[uid].add(phash)
                except sqlite3.Error:
                    pass
            finally:
                ydb.close()
        except sqlite3.Error as exc:
            log.warning("读取 ykyd.sqlite3 失败：%s", exc)

    # scrm_cache: map room_id -> external_userids & phone_hashes (covers groups newer than ykyd snapshot!)
    room_ewids: dict[str, set[str]] = defaultdict(set)
    room_phone_hashes: dict[str, set[str]] = defaultdict(set)
    unionid_to_ewids: dict[str, set[str]] = defaultdict(set)
    ewid_to_wx_names: dict[str, set[str]] = defaultdict(set)
    ewid_group_counts: Counter[str] = Counter()
    if cdb_p and cdb_p.is_file():
        try:
            cdb = db.connect_ro(cdb_p)
            try:
                fcols = {r[1] for r in cdb.execute("PRAGMA table_info(scrm_follow)")}
                has_unionid = "unionid" in fcols
                has_name = "name" in fcols
                sel_f = [
                    "external_userid",
                    "remark_mobiles" if "remark_mobiles" in fcols else "'' AS remark_mobiles",
                    "remark" if "remark" in fcols else "'' AS remark",
                    "unionid" if has_unionid else "'' AS unionid",
                    "name" if has_name else "'' AS name",
                ]
                for r in cdb.execute(
                    f"SELECT {', '.join(sel_f)} FROM scrm_follow WHERE ifnull(is_del, 0) = 0"
                ):
                    uid = str(r["external_userid"] or "").strip()
                    if not uid:
                        continue
                    blob = f"{r['remark_mobiles'] or ''} {r['remark'] or ''}"
                    if blob.strip():
                        for ph in PHONE_RE.findall(blob):
                            phash = owners.hash_phone(ph)
                            if phash:
                                phone_hash_to_ewids[phash].add(uid)
                                ewid_to_phone_hashes[uid].add(phash)
                    if has_unionid:
                        unid = str(r["unionid"] or "").strip()
                        if unid:
                            unionid_to_ewids[unid].add(uid)
                    if has_name:
                        wnm = str(r["name"] or "").strip()
                        if wnm:
                            ewid_to_wx_names[uid].add(wnm)
                seen_ewid_rooms: dict[str, set[str]] = defaultdict(set)
                for r in cdb.execute("SELECT chat_id, userid, type FROM scrm_group_member WHERE type = 2"):
                    cid = str(r["chat_id"] or "").strip()
                    uid = str(r["userid"] or "").strip()
                    if not cid or not uid:
                        continue
                    seen_ewid_rooms[uid].add(cid)
                    if chat_rows and cid in chat_rows:
                        room_ewids[cid].add(uid)
                        if uid in ewid_to_phone_hashes:
                            room_phone_hashes[cid].update(ewid_to_phone_hashes[uid])
                for uid, cids in seen_ewid_rooms.items():
                    ewid_group_counts[uid] = len(cids)
            finally:
                cdb.close()
        except sqlite3.Error as exc:
            log.warning("读取 scrm_cache.sqlite3 失败：%s", exc)

    return {
        "chat_rows": chat_rows,
        "extra_raw_stores": extra_raw_stores,
        "employee_names": employee_names,
        "legacy_stores": legacy_stores,
        "legacy_by_name": legacy_by_name,
        "link_cands": link_cands,
        "aliases": aliases,
        "gvl": gvl,
        "room_ewids": room_ewids,
        "room_phone_hashes": room_phone_hashes,
        "phone_hash_to_ewids": phone_hash_to_ewids,
        "unionid_to_ewids": unionid_to_ewids,
        "ewid_to_wx_names": ewid_to_wx_names,
        "ewid_group_counts": ewid_group_counts,
    }


def _match_rule_for_raw_store(
    raw_name: str,
    *,
    active: dict[str, dict[str, Any]],
    active_by_exact: dict[str, str],
    active_by_norm: dict[str, str],
    active_by_stripped: dict[str, str],
    active_by_city: dict[str, list[str]],
    known_cities: list[str],
    legacy_stores: dict[str, dict[str, Any]],
    legacy_by_name: dict[str, str],
    aliases: dict[str, str],
    link_cands: dict[str, list[dict[str, Any]]],
    vin_votes: Counter[str],
    dms_trans_by_code: dict[str, dict[str, int]] | None = None,
    dms_trans_by_name: dict[str, dict[str, int]] | None = None,
    dms_name_to_code: dict[str, str] | None = None,
) -> tuple[str | None, str, str, str, dict[str, Any]]:
    """返回 (target_code, status, source, confidence, evidence)。"""
    norm = normalize_store_name(raw_name)
    stripped = strip_brand_prefix(raw_name)
    dms_n2c = dms_name_to_code or {}
    raw_code = (
        aliases.get(raw_name)
        or aliases.get(norm)
        or legacy_by_name.get(raw_name)
        or legacy_by_name.get(norm)
        or dms_n2c.get(raw_name)
        or dms_n2c.get(norm)
        or ""
    )

    # Rule 0: 非门店 / 测试 / 虚拟
    if is_non_store_name(raw_name):
        return None, "non_store", "non_store_rule", "high", {"raw_code": raw_code, "reason": "内部/测试/虚拟门店"}

    # Rule 1: 精确命中 110 家在网门店
    if raw_name in active_by_exact:
        return active_by_exact[raw_name], "mapped", "exact", "high", {"raw_code": active_by_exact[raw_name]}
    if norm in active_by_norm:
        return active_by_norm[norm], "mapped", "exact", "high", {"raw_code": active_by_norm[norm], "normalized": norm}
    if stripped and stripped in active_by_stripped:
        return active_by_stripped[stripped], "mapped", "exact", "high", {"raw_code": active_by_stripped[stripped], "stripped": stripped}

    # Rule 2: 别名/旧编码直接命中 110 家在网门店
    if raw_code and raw_code in active:
        return raw_code, "mapped", "alias", "high", {"raw_code": raw_code}

    # 汇总 DMS 官方「交付门店 -> 所属门店」迁移计数（按编码 + 店名去重取最大）
    dms_votes: Counter[str] = Counter()
    if dms_trans_by_code and raw_code and raw_code in dms_trans_by_code:
        for ac, cnt in dms_trans_by_code[raw_code].items():
            if ac in active and cnt > 0:
                dms_votes[ac] = max(dms_votes[ac], int(cnt))
    if dms_trans_by_name:
        for key in (raw_name, norm):
            if key in dms_trans_by_name:
                for ac, cnt in dms_trans_by_name[key].items():
                    if ac in active and cnt > 0:
                        dms_votes[ac] = max(dms_votes[ac], int(cnt))

    # 推断城市
    city = ""
    if raw_code and raw_code in legacy_stores and legacy_stores[raw_code]["city"]:
        c_leg = legacy_stores[raw_code]["city"]
        # 校验旧表城市与店名是否一致
        if c_leg in raw_name or not _infer_city_from_name(raw_name, known_cities):
            city = c_leg
    if not city:
        city = _infer_city_from_name(raw_name, known_cities)

    same_city_stores = active_by_city.get(city, []) if city else []

    # Rule 3: 同城仅有唯一 1 家在网售后门店
    if len(same_city_stores) == 1:
        target = same_city_stores[0]
        return target, "mapped", "single_city", "high", {
            "raw_code": raw_code,
            "city": city,
            "vin_votes": [{"code": k, "name": active[k]["name"], "votes": v} for k, v in vin_votes.most_common(3)],
        }

    # Rule 4: 多店城市 — 精确地标/片区关键词唯一匹配
    if len(same_city_stores) > 1 and city in DISTRICT_LANDMARKS:
        for raw_kw, target_kw in DISTRICT_LANDMARKS[city]:
            if raw_kw in raw_name:
                hits = [c for c in same_city_stores if target_kw in active[c]["name"]]
                if len(hits) == 1:
                    return hits[0], "mapped", "district_match", "high", {
                        "raw_code": raw_code,
                        "city": city,
                        "landmark": raw_kw,
                        "vin_votes": [{"code": k, "name": active[k]["name"], "votes": v} for k, v in vin_votes.most_common(3)],
                    }

    # Rule 5: 多店城市 — DMS 交付→所属官方迁移 + 车辆投票 + link_candidate 同城高置信度证据
    if len(same_city_stores) > 1:
        city_set = set(same_city_stores)
        combined: Counter[str] = Counter()
        for k, v in dms_votes.items():
            if k in city_set:
                combined[k] += v
        for k, v in vin_votes.items():
            if k in city_set:
                combined[k] += v
        for cand in link_cands.get(raw_code, []):
            ac = str(cand.get("aftersales_code") or "").strip()
            if ac in city_set and int(cand.get("vehicles") or 0) > 0:
                combined[ac] += int(cand["vehicles"])
        total_city_votes = sum(combined.values())
        if total_city_votes > 0:
            top_code, top_votes = combined.most_common(1)[0]
            share = top_votes / total_city_votes
            if (top_votes >= 3 and share >= 0.60) or (top_votes >= 2 and len(combined) == 1):
                src_tag = "dms_transition" if dms_votes.get(top_code, 0) > 0 else "vehicle_vote"
                return top_code, "mapped", src_tag, "medium" if top_votes < 5 else "high", {
                    "raw_code": raw_code,
                    "city": city,
                    "share": round(share, 3),
                    "total_votes": total_city_votes,
                    "dms_votes": dms_votes.get(top_code, 0),
                    "candidates": [
                        {"code": k, "name": active[k]["name"], "votes": v}
                        for k, v in combined.most_common(5)
                    ],
                }

    # Rule 6: 兜底进入「待人工分配」池（携带排序候选，绝不强行跨城归店）
    cand_scores: Counter[str] = Counter()
    for k, v in dms_votes.items():
        if k in active:
            cand_scores[k] += v
    for k, v in vin_votes.items():
        if k in active:
            cand_scores[k] += v
    for cand in link_cands.get(raw_code, []):
        ac = str(cand.get("aftersales_code") or "").strip()
        if ac in active and int(cand.get("vehicles") or 0) > 0:
            cand_scores[ac] += int(cand["vehicles"])
    ranked_cands = [
        {"code": k, "name": active[k]["name"], "region": active[k]["region"], "votes": v}
        for k, v in cand_scores.most_common(5)
    ]
    for c in same_city_stores:
        if all(x["code"] != c for x in ranked_cands):
            ranked_cands.append({"code": c, "name": active[c]["name"], "region": active[c]["region"], "votes": 0})

    reason = (
        f"多店城市（{city}）缺少高置信度唯一证据，待人工确认"
        if len(same_city_stores) > 1
        else (f"所在城市（{city}）当前无在网售后门店，待人工分配" if city else "无法自动推断目标售后门店，待人工分配")
    )
    return None, "pending", "auto_pending", "low", {
        "raw_code": raw_code,
        "city": city,
        "reason": reason,
        "candidates": ranked_cands[:5],
    }


def sync_mappings_and_groups(
    conn: sqlite3.Connection,
    *,
    timeout_db_path: str | Path | None = None,
    stores_db_path: str | Path | None = None,
    ykyd_db_path: str | Path | None = None,
    scrm_cache_path: str | Path | None = None,
) -> dict[str, Any]:
    """根据联系人 110 家在网门店与车辆证据，同步 store_mappings 与 group_assignments。"""
    active = {
        r["code"]: dict(r)
        for r in conn.execute("SELECT * FROM canonical_stores WHERE status='active'")
    }
    if not active:
        return {"raw_stores": 0, "groups": 0}

    active_by_exact = {r["name"]: c for c, r in active.items()}
    active_by_norm = {normalize_store_name(r["name"]): c for c, r in active.items()}
    active_by_stripped = {}
    for c, r in active.items():
        st = strip_brand_prefix(r["name"])
        if st:
            active_by_stripped[st] = c

    active_by_city: dict[str, list[str]] = defaultdict(list)
    for c, r in active.items():
        city = _clean_city(r["city"], r["name"])
        if not city:
            # 从店名中补猜地级市（避免像 MSCSHX006 长治潞州 因脏 city 字段被错分到保定）
            for known in COUNTY_TO_CITY.values():
                if known in r["name"]:
                    city = known
                    break
            if not city:
                m = re.match(r"^(?:云驰汽车|云驰)(?:001)?([\u4e00-\u9fa5]{2,4})", r["name"])
                if m and r["city"] and r["city"].rstrip("市") in r["name"]:
                    city = r["city"].rstrip("市")
        if city:
            active_by_city[city].append(c)

    # 补齐联系人表自身有效城市名
    for c, r in active.items():
        raw_c = str(r["city"] or "").strip().rstrip("市")
        if raw_c and raw_c in r["name"] and c not in active_by_city[raw_c]:
            active_by_city[raw_c].append(c)
    # 针对少数名称未含城市名但 city 准确的门店（如 义乌后宅汽车城用户中心 -> 金华市），只有在店名也不含其他城市时才保留原 city
    all_city_names = sorted(set(active_by_city.keys()) | set(COUNTY_TO_CITY.values()), key=len, reverse=True)
    for c, r in active.items():
        raw_c = str(r["city"] or "").strip().rstrip("市")
        if not raw_c or any(c in lst for lst in active_by_city.values()):
            continue
        inferred = _infer_city_from_name(r["name"], all_city_names)
        target_city = inferred or raw_c
        if target_city and c not in active_by_city[target_city]:
            active_by_city[target_city].append(c)

    known_cities = sorted(set(active_by_city.keys()) | set(COUNTY_TO_CITY.values()), key=len, reverse=True)

    # 读取 DMS 交付->所属门店迁移证据
    dms_trans_by_code: dict[str, dict[str, int]] = {}
    dms_trans_by_name: dict[str, dict[str, int]] = {}
    dms_name_to_code: dict[str, str] = {}
    raw_dms_meta = db.get_meta(conn, "dms_delivery_transitions", "")
    if raw_dms_meta:
        try:
            dms_meta = json.loads(raw_dms_meta)
            dms_trans_by_code = dms_meta.get("by_code") or {}
            for k, v in (dms_meta.get("by_name") or {}).items():
                dms_trans_by_name[k] = v
                dms_trans_by_name[normalize_store_name(k)] = v
            for code, nm in (dms_meta.get("code_names") or {}).items():
                if nm and code:
                    dms_name_to_code[nm] = code
                    dms_name_to_code[normalize_store_name(nm)] = code
        except ValueError:
            pass

    # 加载车主/用车人档案与车辆索引（排除试驾车与 >=5 台大客户账号的盲目手机/企微跨群投票污染）
    owner_types: dict[str, str] = {}
    owner_names: dict[str, str] = {}
    owner_csv_ewid: dict[str, str] = {}
    owner_phone_hashes: dict[str, set[str]] = defaultdict(set)
    phone_hash_to_owners: dict[str, set[str]] = defaultdict(set)
    csv_ewid_to_owners: dict[str, set[str]] = defaultdict(set)
    for r in conn.execute("SELECT owner_id, customer_name, owner_type, csv_ewid, phone_hash FROM owner_profiles"):
        oid = str(r["owner_id"] or "").strip()
        if not oid:
            continue
        owner_types[oid] = str(r["owner_type"] or "personal")
        cname = str(r["customer_name"] or "").strip()
        if cname:
            owner_names[oid] = cname
        ew = str(r["csv_ewid"] or "").strip()
        ph = str(r["phone_hash"] or "").strip()
        owner_csv_ewid[oid] = ew
        if ew:
            csv_ewid_to_owners[ew].add(oid)
        if ph:
            owner_phone_hashes[oid].add(ph)
            phone_hash_to_owners[ph].add(oid)

    vin_to_store: dict[str, str] = {}
    vin_to_owners: dict[str, list[str]] = defaultdict(list)
    vin_to_series: dict[str, str] = {}
    vin_to_data_type: dict[str, str] = {}
    vin_own_code: dict[str, str] = {}
    vin_own_name: dict[str, str] = {}
    vin_deliv_code: dict[str, str] = {}
    vin_deliv_name: dict[str, str] = {}
    plate_to_vins: dict[str, list[str]] = defaultdict(list)
    owner_to_vins: dict[str, list[str]] = defaultdict(list)
    owner_to_cust_vins: dict[str, list[str]] = defaultdict(list)
    phone_hash_to_personal_vins: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute(
        "SELECT vin, plate, user_phone_hash, owner_phone_hash, owner_id, user_id, "
        "series, own_store_code, own_store_name, delivery_store_code, delivery_store_name, "
        "data_type, target_code FROM vehicle_attribution"
    ):
        vin = str(r["vin"] or "").strip().upper()
        if not vin:
            continue
        dt = str(r["data_type"] or "").strip()
        vin_to_data_type[vin] = dt
        is_non_cust = dt in owners.NON_CUSTOMER_DATA_TYPES
        tc = str(r["target_code"] or "").strip()
        if tc in active:
            vin_to_store[vin] = tc
        uid = str(r["user_id"] or "").strip()
        oid = str(r["owner_id"] or "").strip()
        linked_ids = list(dict.fromkeys([x for x in (uid, oid) if x]))
        for pid in linked_ids:
            vin_to_owners[vin].append(pid)
            owner_to_vins[pid].append(vin)
            if not is_non_cust:
                owner_to_cust_vins[pid].append(vin)
        ser = str(r["series"] or "").strip()
        if ser:
            vin_to_series[vin] = ser
        oc = str(r["own_store_code"] or "").strip()
        if oc:
            vin_own_code[vin] = oc
        onm = str(r["own_store_name"] or "").strip()
        if onm:
            vin_own_name[vin] = onm
        dc = str(r["delivery_store_code"] or "").strip()
        if dc:
            vin_deliv_code[vin] = dc
        dnm = str(r["delivery_store_name"] or "").strip()
        if dnm:
            vin_deliv_name[vin] = dnm
        pl = str(r["plate"] or "").strip().upper()
        if pl and not is_non_cust:
            plate_to_vins[pl].append(vin)

        # 收集双手机号哈希（用车人手机 + 关系表车主手机）
        uph = str(r["user_phone_hash"] or "").strip()
        oph = str(r["owner_phone_hash"] or "").strip()
        if oid and oph:
            owner_phone_hashes[oid].add(oph)
            phone_hash_to_owners[oph].add(oid)
        if uid and uph:
            owner_phone_hashes[uid].add(uph)
            phone_hash_to_owners[uph].add(uid)
        # 仅非试驾车且关联个人/复购车主（非集团大客户/试驾车账号）参与按手机号反查客户群归属
        if not is_non_cust:
            blocked_ids = any(owner_types.get(pid) in ("fleet", "test_drive") for pid in linked_ids)
            if not blocked_ids:
                for ph in dict.fromkeys([x for x in (uph, oph) if x]):
                    if vin not in phone_hash_to_personal_vins[ph]:
                        phone_hash_to_personal_vins[ph].append(vin)

    ext = _load_external_evidence(
        timeout_db_path=timeout_db_path,
        stores_db_path=stores_db_path,
        ykyd_db_path=ykyd_db_path,
        scrm_cache_path=scrm_cache_path,
    )
    chat_rows = ext["chat_rows"]
    gvl = ext["gvl"]
    room_ewids = ext["room_ewids"]
    room_phone_hashes = ext["room_phone_hashes"]
    phone_hash_to_ewids = ext["phone_hash_to_ewids"]
    unionid_to_ewids = ext["unionid_to_ewids"]
    ewid_to_wx_names = ext["ewid_to_wx_names"]
    ewid_group_counts = ext["ewid_group_counts"]
    employee_names = ext["employee_names"]

    # 读取持久化的订单-车架号-客户群直连数据（支持按批次增量导入，全量同步不丢失）
    ogl_rows: list[dict[str, str]] = []
    ogl_by_room: dict[str, list[dict[str, str]]] = defaultdict(list)
    ogl_unionid_rooms: dict[str, set[str]] = defaultdict(set)
    ogl_unionid_owners: dict[str, set[str]] = defaultdict(set)
    try:
        for r in conn.execute(
            "SELECT order_no, vin, owner_id, room_id, unionid, group_create_time FROM order_group_links"
        ):
            rec_ogl = {
                "order_no": str(r["order_no"] or "").strip(),
                "vin": str(r["vin"] or "").strip().upper(),
                "owner_id": str(r["owner_id"] or "").strip(),
                "room_id": str(r["room_id"] or "").strip(),
                "unionid": str(r["unionid"] or "").strip(),
                "group_create_time": str(r["group_create_time"] or "").strip(),
            }
            if rec_ogl["room_id"] and rec_ogl["vin"]:
                ogl_rows.append(rec_ogl)
                ogl_by_room[rec_ogl["room_id"]].append(rec_ogl)
                if rec_ogl["unionid"]:
                    ogl_unionid_rooms[rec_ogl["unionid"]].add(rec_ogl["room_id"])
                    owner_key = rec_ogl["owner_id"] or rec_ogl["vin"]
                    ogl_unionid_owners[rec_ogl["unionid"]].add(owner_key)
    except sqlite3.Error:
        pass

    # 对订单直连中的 unionid 做防污染过滤：仅当归属单一客户（不跨多客户、在对应群内、全库入群<=2、非门店/金融/员工微信号）才补齐企微账号
    _staff_wx_keywords = (
        "云驰", "直营", "零售", "用户中心", "服务中心", "交付", "售后",
        "金融", "专员", "销售", "卖车", "4S", "4s", "标致", "雪铁龙", "捷途", "顾问",
    )
    owner_ogl_ewids: dict[str, set[str]] = defaultdict(set)
    for rec_ogl in ogl_rows:
        unid = rec_ogl["unionid"]
        rid = rec_ogl["room_id"]
        if (
            not unid
            or len(ogl_unionid_owners.get(unid, set())) > 1
            or len(ogl_unionid_rooms.get(unid, set())) > 2
        ):
            continue
        cand_ewids = unionid_to_ewids.get(unid, set())
        if not cand_ewids:
            continue
        rm_members = room_ewids.get(rid, set())
        safe_ewids: list[str] = []
        for u in sorted(cand_ewids):
            if u not in rm_members:
                continue
            if int(ewid_group_counts.get(u, 0)) > 2:
                continue
            wx_names = ewid_to_wx_names.get(u, set())
            if any(
                (nm in employee_names) or any(kw in nm for kw in _staff_wx_keywords)
                for nm in wx_names
            ):
                continue
            safe_ewids.append(u)
        if not safe_ewids:
            continue
        target_oid = rec_ogl["owner_id"] if rec_ogl["owner_id"] in owner_types else ""
        if not target_oid:
            for pid in vin_to_owners.get(rec_ogl["vin"], ()):
                if pid in owner_types:
                    target_oid = pid
                    break
        if target_oid:
            owner_ogl_ewids[target_oid].update(safe_ewids)

    # 构建 企微客户ID -> 个人车主车辆索引（合并 CSV 原生企微客户ID、双手机号反查与订单直连安全 unionid）
    ewid_to_personal_vins: dict[str, list[str]] = defaultdict(list)
    ewid_to_all_owners: dict[str, set[str]] = defaultdict(set)
    owner_enriched_ewids: dict[str, tuple[list[str], str]] = {}
    for oid, otype in owner_types.items():
        ew_csv = owner_csv_ewid.get(oid, "")
        ew_phone_set: set[str] = set()
        for ph in owner_phone_hashes.get(oid, ()):
            ew_phone_set.update(phone_hash_to_ewids.get(ph, set()))
        ew_phone = sorted(ew_phone_set)
        ew_ogl = sorted(owner_ogl_ewids.get(oid, set()))
        merged: list[str] = []
        if ew_csv:
            merged.append(ew_csv)
        for u in ew_phone:
            if u not in merged:
                merged.append(u)
        for u in ew_ogl:
            if u not in merged:
                merged.append(u)
        sources_hit = [
            tag
            for tag, vals in (("csv", [ew_csv] if ew_csv else []), ("phone_match", ew_phone), ("order_group", ew_ogl))
            if vals
        ]
        if len(sources_hit) >= 2:
            src = "both"
        elif len(sources_hit) == 1:
            src = sources_hit[0]
        else:
            src = "none"
        owner_enriched_ewids[oid] = (merged, src)
        for u in merged:
            ewid_to_all_owners[u].add(oid)
            if otype not in ("fleet", "test_drive"):
                for v in owner_to_cust_vins.get(oid, ()):
                    if v not in ewid_to_personal_vins[u]:
                        ewid_to_personal_vins[u].append(v)

    # 读取持久化的企微群成员-车主ID关联数据（带防跨群员工污染过滤，全量同步不丢失）
    gmol_by_room: dict[str, list[dict[str, str]]] = defaultdict(list)
    gmol_owner_rooms: dict[str, set[str]] = defaultdict(set)
    try:
        for r in conn.execute(
            "SELECT room_id, owner_id, group_name FROM group_member_owner_links"
        ):
            rid_m = str(r["room_id"] or "").strip()
            oid_m = str(r["owner_id"] or "").strip()
            gn_m = str(r["group_name"] or "").strip()
            if rid_m and oid_m:
                gmol_by_room[rid_m].append({"room_id": rid_m, "owner_id": oid_m, "group_name": gn_m})
                gmol_owner_rooms[oid_m].add(rid_m)
    except sqlite3.Error:
        pass
    _vin8_tail_re = re.compile(r"(?<![A-Z0-9])([PRST][MR]\d{6})(?![0-9])")

    # 为每个群归集 linked_vins / linked_owners（订单直连 > 群成员车主ID直连 > ykyd gvl > 群名车牌 > 企微客户ID/手机号哈希）
    group_vins: dict[str, list[dict[str, str]]] = {}
    group_owners: dict[str, list[str]] = {}
    owner_group_counts: Counter[str] = Counter()
    store_vin_votes: dict[str, Counter[str]] = defaultdict(Counter)
    raw_store_counts: Counter[str] = Counter()
    raw_store_robot_counts: Counter[str] = Counter()

    for rid, crow in chat_rows.items():
        rst = crow["raw_store"]
        if rst:
            raw_store_counts[rst] += 1
            if crow["in_robot"]:
                raw_store_robot_counts[rst] += 1
        seen_vins: dict[str, dict[str, str]] = {}
        seen_owners: set[str] = set()

        for rec_ogl in ogl_by_room.get(rid, ()):
            vin = rec_ogl["vin"]
            if vin_to_data_type.get(vin) in owners.NON_CUSTOMER_DATA_TYPES:
                continue
            seen_vins.setdefault(vin, {"vin": vin, "via": "order_group"})
            for pid in vin_to_owners.get(vin, ()):
                if pid in owner_types:
                    seen_owners.add(pid)
            ogl_oid = rec_ogl["owner_id"]
            if ogl_oid and ogl_oid in owner_types:
                seen_owners.add(ogl_oid)

        gname_for_match = crow["group_name"] or ""
        for rec_gmol in gmol_by_room.get(rid, ()):
            oid_m = rec_gmol["owner_id"]
            if oid_m not in owner_types:
                continue
            gname_eff = gname_for_match or rec_gmol["group_name"] or ""
            gname_up = gname_eff.upper()
            all_v = owner_to_vins.get(oid_m, ())
            cust_v = owner_to_cust_vins.get(oid_m, ())
            found_v8 = _vin8_tail_re.findall(gname_up)
            # 1) 群名显式包含 8 位 VIN 尾号（如 TR037971 / SM003866）但与该车主名下任何车辆均不匹配 -> 跳过，避免跨群工作人员/亲友污染
            if found_v8 and not any(len(v) >= 8 and v[-8:] in found_v8 for v in all_v):
                continue
            matched_v8 = [v for v in cust_v if len(v) >= 8 and v[-8:] in gname_up]
            matched_v6 = matched_v8 or [v for v in cust_v if len(v) >= 6 and v[-6:] in gname_up]
            cname_m = owner_names.get(oid_m, "")
            name_in_gname = bool(cname_m and not cname_m.isdigit() and len(cname_m) >= 2 and cname_m in gname_eff)
            # 2) 同一车主编号出现在 >=3 个导入群中时，仅当群名精确命中其车架号尾号或客户姓名才关联（过滤销售/工作人员兼车主）
            if len(gmol_owner_rooms.get(oid_m, set())) >= 3 and not (matched_v6 or name_in_gname):
                continue
            # 3) 集团大客户与试驾车账号：禁止批量倒入名下全部车辆，仅当群名精确命中单台客户车架号才挂车
            if owner_types.get(oid_m) in ("fleet", "test_drive"):
                if matched_v6:
                    seen_owners.add(oid_m)
                    for vin in matched_v6:
                        seen_vins.setdefault(vin, {"vin": vin, "via": "group_member_owner"})
                        for pid in vin_to_owners.get(vin, ()):
                            if pid in owner_types:
                                seen_owners.add(pid)
                elif name_in_gname:
                    seen_owners.add(oid_m)
                continue
            seen_owners.add(oid_m)
            cand_vins_m = matched_v6 if matched_v6 else cust_v
            for vin in cand_vins_m:
                seen_vins.setdefault(vin, {"vin": vin, "via": "group_member_owner"})
                for pid in vin_to_owners.get(vin, ()):
                    if pid in owner_types:
                        seen_owners.add(pid)

        for item in gvl.get(rid, []):
            vin = item["vin"]
            if vin_to_data_type.get(vin) in owners.NON_CUSTOMER_DATA_TYPES:
                continue
            seen_vins.setdefault(vin, {"vin": vin, "via": f"ykyd:{item['level'] or 'link'}"})
            for pid in vin_to_owners.get(vin, ()):
                seen_owners.add(pid)

        for plate in PLATE_RE.findall(crow["group_name"].upper()):
            for vin in plate_to_vins.get(plate, []):
                seen_vins.setdefault(vin, {"vin": vin, "via": f"plate:{plate}"})
                for pid in vin_to_owners.get(vin, ()):
                    seen_owners.add(pid)

        for uid in room_ewids.get(rid, ()):
            for oid in ewid_to_all_owners.get(uid, ()):
                seen_owners.add(oid)
            for vin in ewid_to_personal_vins.get(uid, ()):
                via = "owner_ewid" if uid in csv_ewid_to_owners else "owner_phone_ewid"
                seen_vins.setdefault(vin, {"vin": vin, "via": via})

        for ph in room_phone_hashes.get(rid, ()):
            for oid in phone_hash_to_owners.get(ph, ()):
                seen_owners.add(oid)
            for vin in phone_hash_to_personal_vins.get(ph, ()):
                seen_vins.setdefault(vin, {"vin": vin, "via": "owner_phone"})

        vlist = list(seen_vins.values())
        olist = sorted(seen_owners)
        group_vins[rid] = vlist
        group_owners[rid] = olist
        for oid in olist:
            owner_group_counts[oid] += 1
        if rst:
            for v in vlist:
                tc = vin_to_store.get(v["vin"])
                if tc:
                    store_vin_votes[rst][tc] += 1

    # 收集全部原始门店名（含企微客户群、超时事件，以及 DMS 车辆/客户档案中尚未直接命中 110 家标准门店的原始门店名）
    dms_raw_store_codes: dict[str, str] = {}
    canonical_direct_names: set[str] = set()
    canonical_direct_norms: set[str] = set()
    for st in active.values():
        for fld in ("name", "full_name", "legacy_name"):
            v = str(st.get(fld) or "").strip()
            if v:
                canonical_direct_names.add(v)
                canonical_direct_norms.add(normalize_store_name(v))

    dms_extra_raw_stores: set[str] = set()
    for vin in set(vin_own_name.keys()) | set(vin_deliv_name.keys()):
        for raw_nm, raw_cd in (
            (vin_own_name.get(vin, ""), vin_own_code.get(vin, "")),
            (vin_deliv_name.get(vin, ""), vin_deliv_code.get(vin, "")),
        ):
            nm = str(raw_nm or "").strip()
            cd = str(raw_cd or "").strip()
            if not nm or cd in owners.VIRTUAL_STORE_CODES or cd in active:
                continue
            if is_non_store_name(nm):
                continue
            if nm in canonical_direct_names or normalize_store_name(nm) in canonical_direct_norms:
                continue
            dms_extra_raw_stores.add(nm)
            if cd and nm not in dms_raw_store_codes:
                dms_raw_store_codes[nm] = cd

    all_raw_stores = set(raw_store_counts.keys()) | ext["extra_raw_stores"] | dms_extra_raw_stores
    existing_mappings = {
        r["raw_name"]: dict(r)
        for r in conn.execute("SELECT * FROM store_mappings")
    }
    now = config.now_beijing()

    resolved_mappings: dict[str, dict[str, Any]] = {}
    raw_code_to_target: dict[str, str] = {}
    raw_name_to_target: dict[str, str] = {}
    for code, st in active.items():
        nm = st["name"]
        raw_name_to_target[nm] = code
        raw_name_to_target[normalize_store_name(nm)] = code
        st_stripped = strip_brand_prefix(nm)
        if st_stripped:
            raw_name_to_target.setdefault(st_stripped, code)
        if st.get("full_name"):
            raw_name_to_target.setdefault(st["full_name"], code)
            raw_name_to_target.setdefault(normalize_store_name(st["full_name"]), code)
        if st.get("legacy_name"):
            raw_name_to_target.setdefault(st["legacy_name"], code)
            raw_name_to_target.setdefault(normalize_store_name(st["legacy_name"]), code)
        if st.get("legacy_code"):
            raw_code_to_target.setdefault(st["legacy_code"], code)
    # 预先加载既有人工/已映射门店关系（包括无微信群记录的门店关联）
    for rn, mp in existing_mappings.items():
        if mp.get("status") == "mapped" and mp.get("target_code") in active:
            tc_ex = mp["target_code"]
            if mp.get("raw_code"):
                raw_code_to_target.setdefault(mp["raw_code"], tc_ex)
            raw_name_to_target.setdefault(rn, tc_ex)
            raw_name_to_target.setdefault(normalize_store_name(rn), tc_ex)
    with conn:
        for raw_name in sorted(all_raw_stores):
            if not raw_name:
                continue
            prev = existing_mappings.get(raw_name)
            gcnt = int(raw_store_counts.get(raw_name, 0))
            rcnt = int(raw_store_robot_counts.get(raw_name, 0))
            # 保留人工映射及权威源表原店名映射（前提：目标仍为 active，或人工明确标记为 non_store / pending）
            if prev and prev["source"] in ("manual", "contacts_legacy") and (
                (prev["source"] == "manual" and prev["status"] in ("non_store", "pending"))
                or (prev["target_code"] and prev["target_code"] in active)
            ):
                conn.execute(
                    "UPDATE store_mappings SET group_count=?, robot_group_count=? WHERE raw_name=?",
                    (gcnt, rcnt, raw_name),
                )
                resolved_mappings[raw_name] = {**prev, "group_count": gcnt, "robot_group_count": rcnt}
                if prev["status"] == "mapped" and prev["target_code"] in active:
                    if prev.get("raw_code"):
                        raw_code_to_target[prev["raw_code"]] = prev["target_code"]
                    raw_name_to_target[raw_name] = prev["target_code"]
                    raw_name_to_target[normalize_store_name(raw_name)] = prev["target_code"]
                continue

            target_code, status, source, confidence, evidence = _match_rule_for_raw_store(
                raw_name,
                active=active,
                active_by_exact=active_by_exact,
                active_by_norm=active_by_norm,
                active_by_stripped=active_by_stripped,
                active_by_city=active_by_city,
                known_cities=known_cities,
                legacy_stores=ext["legacy_stores"],
                legacy_by_name=ext["legacy_by_name"],
                aliases=ext["aliases"],
                link_cands=ext["link_cands"],
                vin_votes=store_vin_votes.get(raw_name, Counter()),
                dms_trans_by_code=dms_trans_by_code,
                dms_trans_by_name=dms_trans_by_name,
                dms_name_to_code=dms_name_to_code,
            )
            raw_code = str(evidence.get("raw_code") or dms_raw_store_codes.get(raw_name, "") or "")
            note = str(evidence.get("reason") or "")
            conn.execute(
                """
                INSERT INTO store_mappings(
                    raw_name, raw_code, target_code, status, source, confidence,
                    group_count, robot_group_count, evidence_json, note, updated_at, updated_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'system')
                ON CONFLICT(raw_name) DO UPDATE SET
                    raw_code = excluded.raw_code,
                    target_code = excluded.target_code,
                    status = excluded.status,
                    source = excluded.source,
                    confidence = excluded.confidence,
                    group_count = excluded.group_count,
                    robot_group_count = excluded.robot_group_count,
                    evidence_json = excluded.evidence_json,
                    note = excluded.note,
                    updated_at = excluded.updated_at,
                    updated_by = 'system'
                """,
                (
                    raw_name,
                    raw_code,
                    target_code,
                    status,
                    source,
                    confidence,
                    gcnt,
                    rcnt,
                    json.dumps(evidence, ensure_ascii=False),
                    note,
                    now,
                ),
            )
            resolved_mappings[raw_name] = {
                "raw_name": raw_name,
                "raw_code": raw_code,
                "target_code": target_code,
                "status": status,
                "source": source,
                "confidence": confidence,
                "evidence_json": json.dumps(evidence, ensure_ascii=False),
                "note": note,
            }
            if status == "mapped" and target_code in active:
                if raw_code:
                    raw_code_to_target[raw_code] = target_code
                raw_name_to_target[raw_name] = target_code
                raw_name_to_target[normalize_store_name(raw_name)] = target_code

        # 把已映射的销售/旧门店编码与名称反补到尚未归店的车辆（含标准规则推演，跳过虚拟店与非门店）
        dms_store_rule_cache: dict[str, str] = {}

        def _resolve_veh_store_name(raw_nm: str) -> str:
            nm = str(raw_nm or "").strip()
            if not nm or is_non_store_name(nm):
                return ""
            norm_nm = normalize_store_name(nm)
            direct = raw_name_to_target.get(nm) or raw_name_to_target.get(norm_nm) or ""
            if direct:
                return direct
            if norm_nm in dms_store_rule_cache:
                return dms_store_rule_cache[norm_nm]
            tc_rule, st_rule, _, _, _ = _match_rule_for_raw_store(
                nm,
                active=active,
                active_by_exact=active_by_exact,
                active_by_norm=active_by_norm,
                active_by_stripped=active_by_stripped,
                active_by_city=active_by_city,
                known_cities=known_cities,
                legacy_stores=ext["legacy_stores"],
                legacy_by_name=ext["legacy_by_name"],
                aliases=ext["aliases"],
                link_cands=ext["link_cands"],
                vin_votes=Counter(),
                dms_trans_by_code=dms_trans_by_code,
                dms_trans_by_name=dms_trans_by_name,
                dms_name_to_code=dms_name_to_code,
            )
            resolved_tc = tc_rule if (st_rule == "mapped" and tc_rule in active) else ""
            dms_store_rule_cache[norm_nm] = resolved_tc
            return resolved_tc

        veh_updates: list[tuple[str, str, str, str]] = []
        all_unmapped_vins = (
            set(vin_own_code.keys())
            | set(vin_own_name.keys())
            | set(vin_deliv_code.keys())
            | set(vin_deliv_name.keys())
        )
        for vin in all_unmapped_vins:
            if vin in vin_to_store:
                continue
            oc = vin_own_code.get(vin, "")
            onm = vin_own_name.get(vin, "")
            dc = vin_deliv_code.get(vin, "")
            dnm = vin_deliv_name.get(vin, "")
            tc = ""
            if oc and oc not in owners.VIRTUAL_STORE_CODES:
                tc = raw_code_to_target.get(oc, "")
            if not tc and onm and oc not in owners.VIRTUAL_STORE_CODES:
                tc = _resolve_veh_store_name(onm)
            if not tc and dc and dc not in owners.VIRTUAL_STORE_CODES:
                tc = raw_code_to_target.get(dc, "")
            if not tc and dnm and dc not in owners.VIRTUAL_STORE_CODES:
                tc = _resolve_veh_store_name(dnm)
            if tc:
                vin_to_store[vin] = tc
                veh_updates.append((tc, "store_mapping_backfill", now, vin))
        if veh_updates:
            conn.executemany(
                "UPDATE vehicle_attribution SET target_code=?, source=?, updated_at=? WHERE vin=? AND target_code IS NULL",
                veh_updates,
            )

        # 同步全部客户群归属（车辆归属优先，其次门店映射，否则待人工分配）
        existing_groups = {
            r["room_id"]: dict(r)
            for r in conn.execute("SELECT * FROM group_assignments")
        }
        owner_linked_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for rid, crow in chat_rows.items():
            prev = existing_groups.get(rid)
            vlist = group_vins.get(rid, [])
            olist = group_owners.get(rid, [])
            slist = sorted({vin_to_series[v["vin"]] for v in vlist if v["vin"] in vin_to_series})
            vins_json = json.dumps(vlist, ensure_ascii=False)
            owners_json = json.dumps(olist, ensure_ascii=False)
            series_json = json.dumps(slist, ensure_ascii=False)

            # 保留人工指派
            if prev and prev["method"] == "manual" and (
                prev["status"] in ("non_store", "pending")
                or (prev["target_code"] and prev["target_code"] in active)
            ):
                tc = prev["target_code"]
                tname = active[tc]["name"] if tc and tc in active else ""
                treg = active[tc]["region"] if tc and tc in active else ""
                conn.execute(
                    """
                    UPDATE group_assignments
                    SET group_name=?, in_robot=?, owner_id=?, owner_name=?, owner_dept=?,
                        raw_store=?, raw_theater=?, create_time=?, member_count=?,
                        linked_vins_json=?, linked_owners_json=?, series_json=?,
                        target_name=?, target_region=?
                    WHERE room_id=?
                    """,
                    (
                        crow["group_name"],
                        crow["in_robot"],
                        crow["owner_id"],
                        crow["owner_name"],
                        crow["owner_dept"],
                        crow["raw_store"],
                        crow["raw_theater"],
                        crow["create_time"],
                        crow["member_count"],
                        vins_json,
                        owners_json,
                        series_json,
                        tname,
                        treg,
                        rid,
                    ),
                )
                for oid in olist:
                    owner_linked_groups[oid].append({
                        "room_id": rid,
                        "group_name": crow["group_name"] or "未命名客户群",
                        "target_name": tname,
                        "in_robot": int(crow["in_robot"] or 0),
                    })
                continue

            # 自动归属判定
            target_code: str | None = None
            status = "pending"
            method = "pending"
            evidence: dict[str, Any] = {}
            note = ""

            # 1) 车辆归属优先（订单直连 > 群成员车主直连 > 手机号/历史快照推断）
            order_vin_store_votes: Counter[str] = Counter()
            member_owner_vin_store_votes: Counter[str] = Counter()
            vin_store_votes: Counter[str] = Counter()
            matched_vins = []
            for v in vlist:
                tc = vin_to_store.get(v["vin"])
                if tc and tc in active:
                    vin_store_votes[tc] += 1
                    if v.get("via") == "order_group":
                        order_vin_store_votes[tc] += 1
                    elif v.get("via") == "group_member_owner":
                        member_owner_vin_store_votes[tc] += 1
                    matched_vins.append({"vin": v["vin"], "via": v["via"], "store_code": tc})
            effective_vin_votes = order_vin_store_votes or member_owner_vin_store_votes or vin_store_votes

            # 2) 非门店 / 内部测试群（无关联车辆时直接标 non_store）
            if not effective_vin_votes and is_non_store_group(crow["owner_dept"], crow["group_name"], crow["raw_store"]):
                status = "non_store"
                method = "non_store_dept"
                note = "内部/运营/测试非门店客户群"
                evidence = {"owner_dept": crow["owner_dept"], "raw_store": crow["raw_store"]}
            elif effective_vin_votes:
                top_code, top_cnt = effective_vin_votes.most_common(1)[0]
                target_code = top_code
                status = "assigned"
                method = "vehicle_attr"
                evidence = {
                    "matched_vins": matched_vins[:5],
                    "votes": [{"code": k, "name": active[k]["name"], "count": v} for k, v in effective_vin_votes.most_common(3)],
                }
            else:
                # 3) 回退原始门店映射
                rst = crow["raw_store"]
                mp = resolved_mappings.get(rst) if rst else None
                if mp and mp["status"] == "mapped" and mp["target_code"] in active:
                    target_code = mp["target_code"]
                    status = "assigned"
                    method = "store_exact" if mp["source"] == "exact" else "store_mapping"
                    evidence = {"raw_store": rst, "mapping_source": mp["source"]}
                elif mp and mp["status"] == "non_store":
                    status = "non_store"
                    method = "non_store_rule"
                    note = mp.get("note") or "非门店规则"
                    evidence = {"raw_store": rst}
                else:
                    status = "pending"
                    if not rst:
                        method = "pending_empty_store"
                        note = "群主部门未归店且无车辆关联，待人工分配"
                    else:
                        method = "pending_store_unmapped"
                        note = (mp.get("note") if mp else "") or "原始门店待人工分配且本群无车辆关联"
                        if mp and mp.get("evidence_json"):
                            try:
                                evidence = json.loads(mp["evidence_json"])
                            except ValueError:
                                evidence = {}

            tname = active[target_code]["name"] if target_code and target_code in active else ""
            treg = active[target_code]["region"] if target_code and target_code in active else ""
            conn.execute(
                """
                INSERT INTO group_assignments(
                    room_id, group_name, in_robot, owner_id, owner_name, owner_dept,
                    raw_store, raw_theater, create_time, member_count, linked_vins_json,
                    linked_owners_json, series_json,
                    target_code, target_name, target_region, status, method, evidence_json,
                    note, updated_at, updated_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'system')
                ON CONFLICT(room_id) DO UPDATE SET
                    group_name = excluded.group_name,
                    in_robot = excluded.in_robot,
                    owner_id = excluded.owner_id,
                    owner_name = excluded.owner_name,
                    owner_dept = excluded.owner_dept,
                    raw_store = excluded.raw_store,
                    raw_theater = excluded.raw_theater,
                    create_time = excluded.create_time,
                    member_count = excluded.member_count,
                    linked_vins_json = excluded.linked_vins_json,
                    linked_owners_json = excluded.linked_owners_json,
                    series_json = excluded.series_json,
                    target_code = excluded.target_code,
                    target_name = excluded.target_name,
                    target_region = excluded.target_region,
                    status = excluded.status,
                    method = excluded.method,
                    evidence_json = excluded.evidence_json,
                    note = excluded.note,
                    updated_at = excluded.updated_at,
                    updated_by = 'system'
                """,
                (
                    rid,
                    crow["group_name"],
                    crow["in_robot"],
                    crow["owner_id"],
                    crow["owner_name"],
                    crow["owner_dept"],
                    crow["raw_store"],
                    crow["raw_theater"],
                    crow["create_time"],
                    crow["member_count"],
                    vins_json,
                    owners_json,
                    series_json,
                    target_code,
                    tname,
                    treg,
                    status,
                    method,
                    json.dumps(evidence, ensure_ascii=False),
                    note,
                    now,
                ),
            )
            for oid in olist:
                owner_linked_groups[oid].append({
                    "room_id": rid,
                    "group_name": crow["group_name"] or "未命名客户群",
                    "target_name": tname,
                    "in_robot": int(crow["in_robot"] or 0),
                })

        # 更新 owner_profiles（补齐企微反查 ID、主归属门店、关联客户群数与群列表）
        if owner_types:
            owner_updates: list[tuple[Any, ...]] = []
            for oid in owner_types:
                ew_list, ew_src = owner_enriched_ewids.get(oid, ([], "none"))
                store_votes: Counter[str] = Counter()
                # 优先以正式客户车辆定主门店；试驾车账号兜底取试驾车门店
                candidate_vins = owner_to_cust_vins.get(oid) or owner_to_vins.get(oid) or ()
                for v in candidate_vins:
                    tc = vin_to_store.get(v)
                    if tc and tc in active:
                        store_votes[tc] += 1
                pcode = store_votes.most_common(1)[0][0] if store_votes else None
                pname = active[pcode]["name"] if pcode and pcode in active else ""
                preg = active[pcode]["region"] if pcode and pcode in active else ""
                lg_items = sorted(
                    owner_linked_groups.get(oid, []),
                    key=lambda item: (-int(item.get("in_robot") or 0), str(item.get("group_name") or "")),
                )
                owner_updates.append((
                    json.dumps(ew_list, ensure_ascii=False),
                    ew_src,
                    pcode,
                    pname,
                    preg,
                    int(owner_group_counts.get(oid, 0)),
                    json.dumps(lg_items[:20], ensure_ascii=False),
                    now,
                    oid,
                ))
            conn.executemany(
                """
                UPDATE owner_profiles
                SET external_userids_json=?, ewid_source=?, primary_store_code=?,
                    primary_store_name=?, primary_region=?, linked_group_count=?,
                    linked_groups_json=?, updated_at=?
                WHERE owner_id=?
                """,
                owner_updates,
            )

    summary = summarize(conn)
    with conn:
        db.set_meta(conn, "last_sync_at", now)
        db.set_meta(conn, "last_sync_summary", json.dumps(summary, ensure_ascii=False))
    return summary


def summarize(conn: sqlite3.Connection) -> dict[str, int]:
    stores_active = conn.execute("SELECT COUNT(*) FROM canonical_stores WHERE status='active'").fetchone()[0]
    stores_retired = conn.execute("SELECT COUNT(*) FROM canonical_stores WHERE status='retired'").fetchone()[0]
    m_counts = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM store_mappings GROUP BY status")}
    g_counts = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM group_assignments GROUP BY status")}
    g_methods = {r[0]: r[1] for r in conn.execute("SELECT method, COUNT(*) FROM group_assignments GROUP BY method")}
    veh_total = conn.execute("SELECT COUNT(*) FROM vehicle_attribution").fetchone()[0]
    veh_resolved = conn.execute("SELECT COUNT(*) FROM vehicle_attribution WHERE target_code IS NOT NULL").fetchone()[0]
    veh_delivered = conn.execute("SELECT COUNT(*) FROM vehicle_attribution WHERE delivery_date != ''").fetchone()[0]
    veh_test_drive = conn.execute("SELECT COUNT(*) FROM vehicle_attribution WHERE data_type IN ('试驾车', '质检')").fetchone()[0]
    owners_total = conn.execute("SELECT COUNT(*) FROM owner_profiles").fetchone()[0]
    owners_ewid = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE ewid_source != 'none'").fetchone()[0]
    owners_in_group = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE linked_group_count > 0").fetchone()[0]
    owners_fleet = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE owner_type = 'fleet'").fetchone()[0]
    owners_test_drive = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE owner_type = 'test_drive'").fetchone()[0]
    owners_vip = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE vip_level != ''").fetchone()[0]
    owners_enterprise = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE customer_type = '企业'").fetchone()[0]
    owners_personal = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE customer_type = '个人'").fetchone()[0]
    owners_with_store = conn.execute("SELECT COUNT(*) FROM owner_profiles WHERE primary_store_code IS NOT NULL").fetchone()[0]
    seg_total = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
    seg_custom = conn.execute("SELECT COUNT(*) FROM segments WHERE is_system = 0").fetchone()[0]
    return {
        "stores_active": int(stores_active),
        "stores_retired": int(stores_retired),
        "raw_stores_total": sum(m_counts.values()),
        "raw_stores_mapped": int(m_counts.get("mapped", 0)),
        "raw_stores_pending": int(m_counts.get("pending", 0)),
        "raw_stores_non_store": int(m_counts.get("non_store", 0)),
        "groups_total": sum(g_counts.values()),
        "groups_assigned": int(g_counts.get("assigned", 0)),
        "groups_pending": int(g_counts.get("pending", 0)),
        "groups_non_store": int(g_counts.get("non_store", 0)),
        "groups_by_vehicle": int(g_methods.get("vehicle_attr", 0)),
        "groups_by_manual": int(g_methods.get("manual", 0)),
        "vehicles_total": int(veh_total),
        "vehicles_resolved": int(veh_resolved),
        "vehicles_delivered": int(veh_delivered),
        "vehicles_test_drive": int(veh_test_drive),
        "owners_total": int(owners_total),
        "owners_ewid_linked": int(owners_ewid),
        "owners_in_group": int(owners_in_group),
        "owners_fleet": int(owners_fleet),
        "owners_test_drive": int(owners_test_drive),
        "owners_vip": int(owners_vip),
        "owners_enterprise": int(owners_enterprise),
        "owners_personal": int(owners_personal),
        "owners_with_store": int(owners_with_store),
        "segments_total": int(seg_total),
        "segments_custom": int(seg_custom),
    }


def _snapshot_group_link_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """抓取导入前后的客户群、车主与企微关联状态，用于精确计算增量补充数。"""
    groups: dict[str, dict[str, Any]] = {}
    groups_with_vin = 0
    groups_with_owner = 0
    for r in conn.execute(
        "SELECT room_id, group_name, target_code, target_name, status, method, linked_vins_json, linked_owners_json "
        "FROM group_assignments"
    ):
        try:
            lv = [
                str(x.get("vin") if isinstance(x, dict) else x or "").strip().upper()
                for x in json.loads(r["linked_vins_json"] or "[]")
            ]
        except ValueError:
            lv = []
        lv_set = {x for x in lv if x}
        try:
            lo_set = {str(x or "").strip() for x in json.loads(r["linked_owners_json"] or "[]") if str(x or "").strip()}
        except ValueError:
            lo_set = set()
        if lv_set:
            groups_with_vin += 1
        if lo_set:
            groups_with_owner += 1
        groups[str(r["room_id"])] = {
            "group_name": str(r["group_name"] or ""),
            "target_code": str(r["target_code"] or ""),
            "target_name": str(r["target_name"] or ""),
            "status": str(r["status"] or ""),
            "method": str(r["method"] or ""),
            "vins": lv_set,
            "owners": lo_set,
        }

    owners_map: dict[str, dict[str, Any]] = {}
    owners_in_group = 0
    owners_ewid_linked = 0
    for r in conn.execute(
        "SELECT owner_id, customer_name, linked_group_count, linked_groups_json, ewid_source FROM owner_profiles"
    ):
        gcnt = int(r["linked_group_count"] or 0)
        ew_src = str(r["ewid_source"] or "none")
        if gcnt > 0:
            owners_in_group += 1
        if ew_src != "none":
            owners_ewid_linked += 1
        try:
            gids = {
                str(x.get("room_id") or "").strip()
                for x in json.loads(r["linked_groups_json"] or "[]")
                if isinstance(x, dict) and str(x.get("room_id") or "").strip()
            }
        except ValueError:
            gids = set()
        owners_map[str(r["owner_id"])] = {
            "customer_name": str(r["customer_name"] or ""),
            "linked_group_count": gcnt,
            "group_ids": gids,
            "ewid_linked": ew_src != "none",
        }
    return {
        "groups": groups,
        "owners": owners_map,
        "totals": {
            "groups_total": len(groups),
            "groups_with_vin": groups_with_vin,
            "groups_with_owner": groups_with_owner,
            "owners_total": len(owners_map),
            "owners_in_group": owners_in_group,
            "owners_ewid_linked": owners_ewid_linked,
        },
    }


def import_order_group_links(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    source_name: str = "",
    actor: str = "system",
    actor_role: str = "",
    timeout_db_path: str | Path | None = None,
    stores_db_path: str | Path | None = None,
    ykyd_db_path: str | Path | None = None,
    scrm_cache_path: str | Path | None = None,
) -> dict[str, Any]:
    """导入订单-车架号-企微群关联表或企微群成员-车主ID关联表，持久化并重算全量关联，返回精确前后增量统计。"""
    parsed = owners.parse_order_group_links_file(file_path)
    mode = str(parsed.get("mode") or "order_group")
    rows = parsed["rows"]
    now = config.now_beijing()
    src_label = (source_name or Path(file_path).name or "").strip()[:160]

    before = _snapshot_group_link_state(conn)

    # 查询当前车辆与车主-车辆档案，统计批次命中情况
    veh_map: dict[str, tuple[str, str]] = {}
    for r in conn.execute("SELECT vin, owner_id, user_id FROM vehicle_attribution"):
        veh_map[str(r["vin"] or "").strip().upper()] = (
            str(r["owner_id"] or "").strip(),
            str(r["user_id"] or "").strip(),
        )
    ov_pairs = {
        (str(r["owner_id"] or "").strip(), str(r["vin"] or "").strip().upper())
        for r in conn.execute("SELECT owner_id, vin FROM owner_vehicles")
    }

    if mode == "group_member_owner":
        with conn:
            conn.executemany(
                """
                INSERT INTO group_member_owner_links(
                    room_id, owner_id, group_name, source_file, imported_at, imported_by
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, owner_id) DO UPDATE SET
                    group_name = CASE WHEN excluded.group_name != '' THEN excluded.group_name ELSE group_member_owner_links.group_name END,
                    source_file = excluded.source_file,
                    imported_at = excluded.imported_at,
                    imported_by = excluded.imported_by
                """,
                [
                    (
                        r["room_id"],
                        r["owner_id"],
                        r["group_name"],
                        src_label,
                        now,
                        actor or "system",
                    )
                    for r in rows
                ],
            )
    else:
        with conn:
            conn.executemany(
                """
                INSERT INTO order_group_links(
                    order_no, vin, owner_id, room_id, unionid, group_create_time,
                    source_file, imported_at, imported_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(room_id, vin) DO UPDATE SET
                    order_no = CASE WHEN excluded.order_no != '' THEN excluded.order_no ELSE order_group_links.order_no END,
                    owner_id = CASE WHEN excluded.owner_id != '' THEN excluded.owner_id ELSE order_group_links.owner_id END,
                    unionid = CASE WHEN excluded.unionid != '' THEN excluded.unionid ELSE order_group_links.unionid END,
                    group_create_time = CASE WHEN excluded.group_create_time != '' THEN excluded.group_create_time ELSE order_group_links.group_create_time END,
                    source_file = excluded.source_file,
                    imported_at = excluded.imported_at,
                    imported_by = excluded.imported_by
                """,
                [
                    (
                        r["order_no"],
                        r["vin"],
                        r["owner_id"],
                        r["room_id"],
                        r["unionid"],
                        r["group_create_time"],
                        src_label,
                        now,
                        actor or "system",
                    )
                    for r in rows
                ],
            )

    summary = sync_mappings_and_groups(
        conn,
        timeout_db_path=timeout_db_path,
        stores_db_path=stores_db_path,
        ykyd_db_path=ykyd_db_path,
        scrm_cache_path=scrm_cache_path,
    )
    after = _snapshot_group_link_state(conn)

    batch_rids = {r["room_id"] for r in rows}
    matched_groups = sum(1 for rid in batch_rids if rid in after["groups"])

    groups_newly_linked_vin = 0
    groups_vin_updated = 0
    groups_newly_linked_owner = 0
    groups_owner_updated = 0
    store_reassigned: list[dict[str, str]] = []
    for rid in batch_rids:
        bg = before["groups"].get(rid)
        ag = after["groups"].get(rid)
        if not ag:
            continue
        b_vins = bg["vins"] if bg else set()
        a_vins = ag["vins"]
        if not b_vins and a_vins:
            groups_newly_linked_vin += 1
        if a_vins - b_vins:
            groups_vin_updated += 1
        b_owners = bg["owners"] if bg else set()
        a_owners = ag["owners"]
        if not b_owners and a_owners:
            groups_newly_linked_owner += 1
        if a_owners - b_owners:
            groups_owner_updated += 1
        if bg and bg["target_code"] != ag["target_code"]:
            store_reassigned.append({
                "group_name": ag["group_name"] or bg["group_name"],
                "from_store": bg["target_name"] or "未归属",
                "to_store": ag["target_name"] or "未归属",
            })

    batch_matched_owners: set[str] = set()
    matched_vehicles = 0
    unmatched_owner_rows = 0
    order_vin_unlinked_in_dms = 0
    if mode == "group_member_owner":
        batch_matched_vins: set[str] = set()
        owner_vins_idx: dict[str, set[str]] = defaultdict(set)
        for oid_ov, vin_ov in ov_pairs:
            owner_vins_idx[oid_ov].add(vin_ov)
        for r in rows:
            oid = r["owner_id"]
            if oid in after["owners"]:
                batch_matched_owners.add(oid)
                batch_matched_vins.update(owner_vins_idx.get(oid, set()))
            else:
                unmatched_owner_rows += 1
        matched_vehicles = len(batch_matched_vins)
        persisted_total = int(conn.execute("SELECT COUNT(*) FROM group_member_owner_links").fetchone()[0])
    else:
        batch_vins = {r["vin"] for r in rows}
        matched_vehicles = sum(1 for v in batch_vins if v in veh_map)
        for r in rows:
            vin = r["vin"]
            oid = r["owner_id"]
            v_oid, v_uid = veh_map.get(vin, ("", ""))
            row_owners = {
                pid for pid in (oid, v_oid, v_uid) if pid and pid in after["owners"]
            }
            if not row_owners:
                unmatched_owner_rows += 1
            else:
                batch_matched_owners.update(row_owners)
            if oid and oid in after["owners"] and vin in veh_map:
                if (oid, vin) not in ov_pairs and v_oid != oid and v_uid != oid:
                    order_vin_unlinked_in_dms += 1
        persisted_total = int(conn.execute("SELECT COUNT(*) FROM order_group_links").fetchone()[0])

    owners_newly_linked_group = 0
    owners_group_added = 0
    owners_newly_linked_ewid = 0
    for oid, ao in after["owners"].items():
        bo = before["owners"].get(oid)
        b_cnt = bo["linked_group_count"] if bo else 0
        b_gids = bo["group_ids"] if bo else set()
        b_ewid = bo["ewid_linked"] if bo else False
        if b_cnt == 0 and ao["linked_group_count"] > 0:
            owners_newly_linked_group += 1
        if (ao["group_ids"] & batch_rids) - b_gids:
            owners_group_added += 1
        if not b_ewid and ao["ewid_linked"]:
            owners_newly_linked_ewid += 1

    result = {
        "mode": mode,
        "source_file": src_label,
        "rows_read": int(parsed["rows_read"]),
        "rows_imported": len(rows),
        "rows_skipped": int(parsed["rows_skipped"]),
        "persisted_total": persisted_total,
        "matched_groups": matched_groups,
        "matched_vehicles": matched_vehicles,
        "matched_owners": len(batch_matched_owners),
        "groups_newly_linked_vin": groups_newly_linked_vin,
        "groups_vin_updated": groups_vin_updated,
        "groups_newly_linked_owner": groups_newly_linked_owner,
        "groups_owner_updated": groups_owner_updated,
        "owners_newly_linked_group": owners_newly_linked_group,
        "owners_group_added": owners_group_added,
        "owners_newly_linked_ewid": owners_newly_linked_ewid,
        "order_vin_unlinked_in_dms": order_vin_unlinked_in_dms,
        "unmatched_owner_rows": unmatched_owner_rows,
        "groups_store_reassigned": len(store_reassigned),
        "store_reassigned_samples": store_reassigned[:10],
        "before": before["totals"],
        "after": after["totals"],
        "summary": summary,
    }

    with conn:
        label_kind = "企微群成员车主关联" if mode == "group_member_owner" else "订单群关联"
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="import_order_group_links",
            target_type="system",
            target_key="order_group_links",
            summary=(
                f"导入{label_kind} {len(rows)} 条：新增群车架号关联 {groups_newly_linked_vin} 个、"
                f"新增客户用户群关联 {owners_newly_linked_group} 人、新增客户企微关联 {owners_newly_linked_ewid} 人"
            ),
            diff={k: v for k, v in result.items() if k != "summary"},
        )
    return result


def full_sync(
    conn: sqlite3.Connection,
    *,
    contacts_records: list[dict[str, Any]] | None = None,
    contacts_export: str | Path | None = None,
    contacts_db: str | Path | None = None,
    contacts_url: str | None = None,
    timeout_db_path: str | Path | None = None,
    stores_db_path: str | Path | None = None,
    ykyd_db_path: str | Path | None = None,
    reportdb_path: str | Path | None = None,
    scrm_cache_path: str | Path | None = None,
    vehicle_files_xlsx_path: str | Path | None = None,
    customer_info_xlsx_path: str | Path | None = None,
    relations_xlsx_path: str | Path | None = None,
    vehicles_csv_path: str | Path | None = None,
    users_csv_path: str | Path | None = None,
    reset_from_dms: bool = False,
    actor: str = "system",
    actor_role: str = "",
) -> dict[str, Any]:
    c_stats = sync_contacts(
        conn,
        records=contacts_records,
        contacts_export=contacts_export,
        contacts_db=contacts_db,
        contacts_url=contacts_url,
        reportdb_path=reportdb_path,
    )
    v_stats = sync_vehicles(
        conn,
        reportdb_path=reportdb_path,
        stores_db_path=stores_db_path,
        ykyd_db_path=ykyd_db_path,
        vehicle_files_xlsx_path=vehicle_files_xlsx_path,
        customer_info_xlsx_path=customer_info_xlsx_path,
        relations_xlsx_path=relations_xlsx_path,
        vehicles_csv_path=vehicles_csv_path,
        users_csv_path=users_csv_path,
        reset_from_dms=reset_from_dms,
    )
    summary = sync_mappings_and_groups(
        conn,
        timeout_db_path=timeout_db_path,
        stores_db_path=stores_db_path,
        ykyd_db_path=ykyd_db_path,
        scrm_cache_path=scrm_cache_path,
    )
    with conn:
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="sync_all",
            target_type="system",
            target_key="full_sync",
            summary=(
                f"同步在网门店({c_stats['active']})、车辆({summary['vehicles_resolved']}/{summary['vehicles_total']})、"
                f"车主({summary['owners_total']}，已关联企微 {summary['owners_ewid_linked']})、"
                f"门店关联({summary['raw_stores_mapped']}/{summary['raw_stores_total']})、"
                f"客户群归属({summary['groups_assigned']}/{summary['groups_total']}，待分配 {summary['groups_pending']})"
            ),
            diff={"contacts": c_stats, "vehicles": v_stats, "summary": summary},
        )
    _dispatch_sync_notifications(conn, summary)
    return {"contacts": c_stats, "vehicles": v_stats, "summary": summary}


_PHONE_DIGITS_RE = re.compile(r"\D+")


def _normalize_mobile_str(raw: Any) -> str:
    digits = _PHONE_DIGITS_RE.sub("", str(raw or "").strip())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits if (len(digits) == 11 and digits.startswith("1")) else ""


def load_person_directory() -> dict[str, dict[str, str]]:
    """聚合通讯录与认证目录，用于把手机号/登录名/open_id 解析为真实用户姓名。"""
    by_phone: dict[str, str] = {}
    by_open_id: dict[str, str] = {}
    by_username: dict[str, str] = {}
    open_id_by_phone: dict[str, str] = {}
    phone_by_open_id: dict[str, str] = {}

    def _record(name: Any, phone: Any = "", open_id: Any = "", username: Any = "") -> None:
        clean_name = str(name or "").strip()
        if clean_name and _normalize_mobile_str(clean_name):
            clean_name = ""
        ph = _normalize_mobile_str(phone)
        oid = str(open_id or "").strip()
        uname = str(username or "").strip()
        if clean_name:
            if ph and ph not in by_phone:
                by_phone[ph] = clean_name
            if oid and oid not in by_open_id:
                by_open_id[oid] = clean_name
            if uname and uname not in by_username:
                by_username[uname] = clean_name
        if ph and oid:
            open_id_by_phone.setdefault(ph, oid)
            phone_by_open_id.setdefault(oid, ph)

    # 1) store_directory.json
    p = config.contacts_export_path()
    if p and p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        if isinstance(data, dict):
            for st in data.get("stores") or []:
                if not isinstance(st, dict):
                    continue
                sup = st.get("supervisor") or {}
                if isinstance(sup, dict):
                    _record(sup.get("name"), sup.get("phone"), sup.get("open_id"))
                for mgr in st.get("service_managers") or []:
                    if isinstance(mgr, dict):
                        _record(mgr.get("name"), mgr.get("phone"), mgr.get("open_id"))
            for nat in data.get("national_recipients") or []:
                if isinstance(nat, dict):
                    _record(nat.get("name"), nat.get("phone"), nat.get("open_id"))

    # 2) contacts.sqlite3（若存在）
    cdb = config.contacts_db_path()
    if cdb and cdb.is_file():
        try:
            c_conn = db.connect_ro(cdb)
            try:
                for tbl in ("supervisors", "store_contacts"):
                    try:
                        cols = {r[1] for r in c_conn.execute(f"PRAGMA table_info({tbl})")}
                        if "name" in cols:
                            oid_col = "open_id" if "open_id" in cols else "'' AS open_id"
                            ph_col = "phone" if "phone" in cols else "'' AS phone"
                            for row in c_conn.execute(f"SELECT name, {ph_col}, {oid_col} FROM {tbl}"):
                                _record(row["name"], row["phone"], row["open_id"])
                    except sqlite3.Error:
                        continue
            finally:
                c_conn.close()
        except sqlite3.Error:
            pass

    # 3) 只读 casdoor.db（将登录手机号账号映射为真实中文姓名）
    casdoor_raw = os.getenv("LANXIN_CASDOOR_DB_PATH", "").strip()
    casdoor_path = Path(casdoor_raw).expanduser() if casdoor_raw else Path("/var/lib/lanxin-retention/data/casdoor/casdoor.db")
    if casdoor_path.is_file():
        try:
            u_conn = db.connect_ro(casdoor_path)
            try:
                for row in u_conn.execute("SELECT name, display_name, phone FROM user"):
                    uname = str(row["name"] or "").strip()
                    dname = str(row["display_name"] or "").strip()
                    ph = str(row["phone"] or "").strip() or _normalize_mobile_str(uname)
                    _record(dname, ph, "", uname)
            finally:
                u_conn.close()
        except sqlite3.Error:
            pass

    return {
        "by_phone": by_phone,
        "by_open_id": by_open_id,
        "by_username": by_username,
        "open_id_by_phone": open_id_by_phone,
        "phone_by_open_id": phone_by_open_id,
    }


def resolve_actor_name(raw_actor: Any, *, display: Any = "") -> str:
    """将操作人/登录名解析为真实用户姓名，绝不在界面暴露 11 位手机号。"""
    raw = str(raw_actor or "").strip()
    disp = str(display or "").strip()

    if disp and disp.lower() != "system" and not _normalize_mobile_str(disp):
        return disp
    if raw.lower() == "system" or (not raw and not disp):
        return "系统" if raw.lower() == "system" else ""

    directory = load_person_directory()
    ph = _normalize_mobile_str(disp) or _normalize_mobile_str(raw)
    if ph and ph in directory["by_phone"]:
        return directory["by_phone"][ph]
    if raw in directory["by_username"]:
        return directory["by_username"][raw]
    if raw in directory["by_open_id"]:
        return directory["by_open_id"][raw]
    if ph:
        return "管理员"
    return disp or raw


def _load_directory_recipients() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    directory = load_person_directory()
    p = config.contacts_export_path()
    if p and p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            data = {}
        for st in (data.get("stores") or []) if isinstance(data, dict) else []:
            sup = st.get("supervisor") or {}
            key = str(sup.get("open_id") or sup.get("phone") or "").strip()
            if key and ("supervisor", key) not in seen:
                seen.add(("supervisor", key))
                out.append({
                    "name": resolve_actor_name(sup.get("phone"), display=sup.get("name")) or "服务督导",
                    "open_id": str(sup.get("open_id") or ""),
                    "phone": str(sup.get("phone") or ""),
                    "role": "supervisor",
                })
            for mgr in st.get("service_managers") or []:
                m_key = str(mgr.get("open_id") or mgr.get("phone") or "").strip()
                if m_key and ("store", m_key) not in seen:
                    seen.add(("store", m_key))
                    out.append({
                        "name": resolve_actor_name(mgr.get("phone"), display=mgr.get("name")) or "售后负责人",
                        "open_id": str(mgr.get("open_id") or ""),
                        "phone": str(mgr.get("phone") or ""),
                        "role": "store",
                    })
    for raw_oid in (os.getenv("GROUPS_ADMIN_OPEN_IDS") or os.getenv("CONTACTS_ADMIN_REMIND_OPEN_IDS") or "").replace("\n", ",").split(","):
        oid = raw_oid.strip()
        if oid and ("admin", oid) not in seen:
            seen.add(("admin", oid))
            out.append({
                "name": directory["by_open_id"].get(oid) or "系统管理员",
                "open_id": oid,
                "phone": directory["phone_by_open_id"].get(oid, ""),
                "role": "admin",
            })
    for raw_ph in (os.getenv("GROUPS_ADMIN_PHONES") or os.getenv("CONTACTS_ADMIN_REMIND_PHONES") or os.getenv("ADMIN_MOBILE") or "").replace("\n", ",").split(","):
        ph = _normalize_mobile_str(raw_ph)
        if ph and ("admin", ph) not in seen:
            seen.add(("admin", ph))
            out.append({
                "name": directory["by_phone"].get(ph) or "系统管理员",
                "open_id": directory["open_id_by_phone"].get(ph, ""),
                "phone": ph,
                "role": "admin",
            })
    return out


_DEPRECATED_GROUP_NOTIFY_RULE_IDS = frozenset({"groups_unassigned_alert"})
_DEPRECATED_GROUP_NOTIFY_TRIGGERS = frozenset({"unassigned_group_detected", "pending_groups"})
_DEPRECATED_GROUP_NOTIFY_TOKENS = (
    "未归属门店客户群",
    "指派未归属门店客户群",
    "未归属客户群",
    "客户群待指派门店",
    "客户群归属",
)


def _is_deprecated_group_notify_rule(rule: Any) -> bool:
    if not isinstance(rule, dict):
        return False
    rid = str(rule.get("id") or "").strip().lower()
    trig = str(rule.get("trigger_type") or "").strip().lower()
    if rid in _DEPRECATED_GROUP_NOTIFY_RULE_IDS or trig in _DEPRECATED_GROUP_NOTIFY_TRIGGERS:
        return True
    blob = " ".join(
        str(rule.get(k) or "")
        for k in ("name", "title_template", "body_template", "todo_summary_template")
    )
    return any(tok in blob for tok in _DEPRECATED_GROUP_NOTIFY_TOKENS)


def purge_legacy_group_assignment_notify_rules(rules_path: Path | None = None) -> int:
    """幂等清理历史落盘的「客户群归属 / 指派未归属门店客户群」旧通知与待办规则。"""
    target = Path(rules_path) if rules_path is not None else config.notify_rules_path()
    if not target.is_file():
        return 0
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        return 0
    before = doc["rules"]
    kept = [r for r in before if not _is_deprecated_group_notify_rule(r)]
    removed = len(before) - len(kept)
    if removed <= 0:
        return 0
    doc["rules"] = kept
    tmp = target.parent / f".{target.name}.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return removed


class _MultiButtonLanClawProxy:
    """为 LanClawClient 透明注入多按钮交互卡片能力，同时保留全部原始属性与通道配置。"""

    def __init__(self, inner: Any, buttons: list[dict[str, str]]) -> None:
        self._inner = inner
        self._buttons = [
            dict(b) for b in buttons
            if isinstance(b, dict) and str(b.get("label") or "").strip() and str(b.get("url") or "").strip()
        ]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def send(self, **kwargs: Any) -> Any:
        if self._buttons:
            import copy as _copy

            kwargs["buttons"] = list(self._buttons)
            card = kwargs.get("card")
            if isinstance(card, dict):
                cloned = _copy.deepcopy(card)
                target = cloned["card"] if isinstance(cloned.get("card"), dict) else cloned
                elems = target.get("elements")
                if isinstance(elems, list):
                    target["elements"] = [
                        el for el in elems
                        if not (isinstance(el, dict) and str(el.get("tag") or "").strip().lower() == "action")
                    ]
                kwargs["card"] = cloned
        return self._inner.send(**kwargs)


def _dispatch_with_action_link(
    dispatch_fn,
    hc_store,
    rule: dict[str, Any],
    *,
    context: dict[str, Any],
    recipients: list[dict[str, str]],
    biz_key: str,
    action_url: str,
    action_label: str,
    event_type: str = "",
    buttons: list[dict[str, str]] | None = None,
) -> Any:
    import inspect as _inspect

    kwargs: dict[str, Any] = {
        "context": context,
        "recipients": recipients,
        "biz_key": biz_key,
        "origin_url": action_url,
    }
    params = _inspect.signature(dispatch_fn).parameters
    if "action_url" in params:
        kwargs["action_url"] = action_url
    if "action_label" in params:
        kwargs["action_label"] = action_label
    if event_type and "event_type" in params:
        kwargs["event_type"] = event_type
    if buttons:
        if "buttons" in params:
            kwargs["buttons"] = buttons
        elif "client" in params:
            from lanxin_auth.lanclaw import LanClawClient

            kwargs["client"] = _MultiButtonLanClawProxy(LanClawClient(hc_store.system_id), buttons)
    return dispatch_fn(hc_store, rule, **kwargs)


def _dispatch_sync_notifications(conn: sqlite3.Connection, summary: dict[str, Any]) -> None:
    """仅保留「门店关联」层级提醒（绝不再向客户群归属/待指派客户群发送任何通知或待办）。"""
    try:
        from lanxin_auth.lanclaw import NotifyConfigStore, dispatch_rule_to_recipients, is_lanclaw_enabled

        rf = config.notify_rules_path()
        purge_legacy_group_assignment_notify_rules(rf)
        if not is_lanclaw_enabled():
            return
        hc_store = NotifyConfigStore("groups", rf)
        recips = _load_directory_recipients()

        pending_stores = int(summary.get("raw_stores_pending") or 0)
        if pending_stores > 0:
            s_row = conn.execute(
                "SELECT raw_name FROM store_mappings WHERE status = 'pending' ORDER BY group_count DESC LIMIT 1"
            ).fetchone()
            sample_st = str(s_row["raw_name"] if s_row and s_row["raw_name"] else "待关联门店")
            base = config.public_base_url()
            action_url = f"{base}/segments/mappings?status=pending"
            action_label = "前往门店关联"
            card_buttons = [
                {"label": "前往门店关联", "url": action_url, "type": "primary"},
                {"label": "查看实体管理", "url": f"{base}/segments/entities", "type": "default"},
            ]
            seen_rule_ids: set[str] = set()
            for trig_key in ("pending_store_mappings", "unmapped_store_detected"):
                for rule in hc_store.active_rules_for_trigger(trig_key):
                    rid = str(rule.get("id") or "")
                    if rid in seen_rule_ids or _is_deprecated_group_notify_rule(rule):
                        continue
                    seen_rule_ids.add(rid)
                    thr = int((rule.get("trigger_params") or {}).get("threshold") or 1)
                    if pending_stores >= thr:
                        _dispatch_with_action_link(
                            dispatch_rule_to_recipients,
                            hc_store,
                            rule,
                            context={"待归并数": str(pending_stores), "示例门店名称": sample_st},
                            recipients=recips,
                            biz_key=f"stores-pending:{config.now_beijing()[:10]}",
                            action_url=action_url,
                            action_label=action_label,
                            event_type="pending_store_mappings",
                            buttons=card_buttons,
                        )
    except Exception:  # noqa: BLE001
        pass
