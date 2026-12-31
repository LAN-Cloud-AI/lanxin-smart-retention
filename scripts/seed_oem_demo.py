#!/usr/bin/env python3
"""兰芯智能保客 · 全链路确定性 OEM 样板数据生成引擎。

100% 合成数据（零真实个人隐私、零真实车辆 VIN、零真实门店信息），跨全部 12 个业务与中台模块
以及 2 张空间地图保持同一套门店编码、合成 VIN、区域与人员花名册严格对齐。

用法:
  .venv/bin/python scripts/seed_oem_demo.py               # 全量重新生成
  .venv/bin/python scripts/seed_oem_demo.py --if-missing  # 仅在关键库缺失时生成
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import openpyxl

REPO_ROOT = Path(__file__).resolve().parents[1]
BEIJING_TZ = timezone(timedelta(hours=8))

# Make monorepo packages importable (dms-sync first so `app` package resolves to dms-sync/app, not hub/app.py)
for extra_path in (
    REPO_ROOT / "apps" / "wecom",
    REPO_ROOT / "services" / "hub",
    REPO_ROOT / "services" / "lanclaw",
    REPO_ROOT / "services" / "groups",
    REPO_ROOT / "services" / "contacts",
    REPO_ROOT / "packages" / "lanxin-auth",
    REPO_ROOT / "packages" / "lanxin-brand",
    REPO_ROOT / "services" / "dms-sync",
):
    sp = str(extra_path)
    if sp not in sys.path:
        sys.path.insert(0, sp)

from lanxin_brand import get_brand  # noqa: E402

# --------------------------------------------------------------------------- Reference Geography (30 Top Cities + 2 extra)
# (region, province, city, plate_prefix, base_weight, store_count_1st, store_count_2nd)
CITY_CATALOG: list[tuple[str, str, str, str, int, int, int]] = [
    # 华东区 (26 active 1st-tier)
    ("华东区", "上海市", "上海", "沪AD", 125, 7, 4),
    ("华东区", "浙江省", "杭州", "浙AD", 95, 5, 4),
    ("华东区", "浙江省", "宁波", "浙BD", 58, 3, 3),
    ("华东区", "浙江省", "金华", "浙GD", 44, 2, 3),
    ("华东区", "江苏省", "南京", "苏AD", 78, 4, 3),
    ("华东区", "江苏省", "苏州", "苏ED", 82, 4, 4),
    ("华东区", "江苏省", "无锡", "苏BD", 55, 3, 2),
    ("华东区", "安徽省", "合肥", "皖AD", 62, 3, 3),
    ("华东区", "山东省", "青岛", "鲁BD", 60, 3, 3),
    ("华东区", "山东省", "济南", "鲁AD", 56, 3, 3),
    # 华北区 (21 active 1st-tier)
    ("华北区", "北京市", "北京", "京AD", 120, 7, 3),
    ("华北区", "天津市", "天津", "津AD", 64, 3, 3),
    ("华北区", "河北省", "石家庄", "冀AD", 52, 3, 3),
    ("华北区", "山西省", "太原", "晋AD", 46, 2, 3),
    ("华北区", "辽宁省", "沈阳", "辽AD", 50, 3, 3),
    ("华北区", "吉林省", "长春", "吉AD", 42, 2, 2),
    ("华北区", "黑龙江省", "哈尔滨", "黑AD", 44, 2, 3),
    # 华南区 (22 active 1st-tier)
    ("华南区", "广东省", "深圳", "粤BD", 118, 7, 4),
    ("华南区", "广东省", "广州", "粤AD", 104, 6, 4),
    ("华南区", "广东省", "佛山", "粤ED", 62, 3, 3),
    ("华南区", "广东省", "东莞", "粤SD", 66, 4, 3),
    ("华南区", "福建省", "厦门", "闽DD", 54, 3, 2),
    # 华中区 (18 active 1st-tier)
    ("华中区", "湖北省", "武汉", "鄂AD", 108, 7, 4),
    ("华中区", "河南省", "郑州", "豫AD", 74, 5, 4),
    ("华中区", "湖南省", "长沙", "湘AD", 72, 5, 3),
    # 西南区 (17 active 1st-tier)
    ("西南区", "四川省", "成都", "川AD", 112, 8, 5),
    ("西南区", "重庆市", "重庆", "渝AD", 86, 5, 4),
    ("西南区", "贵州省", "贵阳", "贵AD", 48, 3, 3),
    # 西北区 (11 active 1st-tier)
    ("西北区", "陕西省", "西安", "陕AD", 82, 5, 4),
    ("西北区", "新疆维吾尔自治区", "乌鲁木齐", "新AD", 45, 3, 3),
]
# Adjust to exact 120 active 1st-tier stores and 90 2nd-tier stores:
# Sum above 1st-tier: 37 + 22 + 23 + 17 + 16 + 8 = 123 -> trim 3 to hit exact 120!
# Sum above 2nd-tier: 32 + 20 + 16 + 11 + 12 + 7 = 98 -> trim 8 to hit exact 90!

SURNAMES = list("陈林黄周吴徐孙胡朱高林何郭马罗梁宋郑谢韩唐冯于董萧程曹袁邓许傅沈曾彭吕苏卢蒋蔡贾丁魏薛叶阎余潘杜戴夏钟汪田任姜范方石姚谭廖邹熊金陆郝孔白崔康毛邱秦江史顾侯邵孟龙万段雷钱汤尹黎易常武乔贺赖龚文")
GIVEN_1 = list("致明思清语嘉宇子沐星晨博泽浩景承安逸文泽俊彦鸿启瑞锦诚铭轩宇航昊然佳琪婉婷欣怡雅楠诗涵若曦晓彤静姝")
GIVEN_2 = list("远哲远河桐宁辰朗峰毅衡尧川铭涛航泽峰凯博瑞林宇杰磊洋洋辉琳娜瑶菲雪晴岚舒雅萱")
DIST_SUFFIXES = ["高新区", "经开区", "新城区", "中心区", "滨江区", "示范区"]
ROAD_NAMES = ["科创大道", "星河路", "云帆路", "滨海大道", "金融城东路", "高新南路", "锦绣大道", "世纪大道", "腾飞路", "博雅路"]

SPARE_PARTS_CATALOG: list[tuple[str, str, float, str]] = [
    ("YC-SP-1001", "高压电池包冷却液（长效型）", 24.0, "三电维保"),
    ("YC-SP-1002", "前制动摩擦片总成（低噪陶瓷）", 12.0, "制动底盘"),
    ("YC-SP-1003", "后制动摩擦片总成（低噪陶瓷）", 12.0, "制动底盘"),
    ("YC-SP-1004", "空调高效 HEPA 复合滤芯", 36.0, "常规保养"),
    ("YC-SP-1005", "减速器专用合成齿轮油 1L", 30.0, "三电维保"),
    ("YC-SP-1006", "前风挡无骨静音雨刮片（左）", 20.0, "易损外观"),
    ("YC-SP-1007", "前风挡无骨静音雨刮片（右）", 20.0, "易损外观"),
    ("YC-SP-1008", "低压 12V 磷酸铁锂启动蓄电池", 6.0, "电气系统"),
    ("YC-SP-1009", "慢充/快充一体化充电口盖总成", 8.0, "电气系统"),
    ("YC-SP-1010", "热泵空调电子膨胀阀", 6.0, "热管理"),
    ("YC-SP-1011", "空气悬架高度传感器", 8.0, "制动底盘"),
    ("YC-SP-1012", "电驱总成防尘密封圈套装", 16.0, "三电维保"),
    ("YC-SP-1013", "激光雷达前向清洗喷嘴", 10.0, "智驾感知"),
    ("YC-SP-1014", "环视高清摄像头模组（前视）", 6.0, "智驾感知"),
    ("YC-SP-1015", "前保险杠雷达探头（同色）", 14.0, "智驾感知"),
    ("YC-SP-1016", "全合成制动液 DOT4+ 500ml", 30.0, "常规保养"),
    ("YC-SP-1017", "前减震器顶胶轴承", 10.0, "制动底盘"),
    ("YC-SP-1018", "胎压监测传感器（蓝牙版）", 20.0, "制动底盘"),
    ("YC-SP-1019", "电动尾门撑杆（左侧）", 6.0, "车身附件"),
    ("YC-SP-1020", "隐藏式电动门把手执行器", 10.0, "车身附件"),
    ("YC-SP-1021", "车载充电机 OBC 高压保险丝", 12.0, "三电维保"),
    ("YC-SP-1022", "增程器专用全合成机油 0W-20", 36.0, "常规保养"),
    ("YC-SP-1023", "增程器机油滤清器", 36.0, "常规保养"),
    ("YC-SP-1024", "增程器空气滤清器", 24.0, "常规保养"),
    ("YC-SP-1025", "前大灯 LED 矩阵驱动模块", 4.0, "电气系统"),
    ("YC-SP-1026", "转向拉杆球头总成", 8.0, "制动底盘"),
    ("YC-SP-1027", "空调鼓风机调速电阻", 8.0, "热管理"),
    ("YC-SP-1028", "座舱香氛替换芯（雪松晨露）", 18.0, "车身附件"),
    ("YC-SP-1029", "底盘电池护板紧固螺栓包", 25.0, "三电维保"),
    ("YC-SP-1030", "车门静音密封条（前门）", 10.0, "易损外观"),
]

VIN_CHARS = "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"


def make_name(rng: random.Random, used: set[str] | None = None) -> str:
    for _ in range(50):
        s = rng.choice(SURNAMES)
        g = rng.choice(GIVEN_1) + (rng.choice(GIVEN_2) if rng.random() < 0.82 else "")
        cand = s + g
        if used is None or cand not in used:
            if used is not None:
                used.add(cand)
            return cand
    return f"林云{rng.randint(10, 99)}"


def make_phone(rng: random.Random, idx: int) -> str:
    # Deterministic synthetic Chinese mobile format (139/138/186 test space, stored only in backend directory)
    prefixes = ("138", "139", "186", "188", "158", "159")
    return f"{prefixes[idx % len(prefixes)]}{1000 + (idx * 73) % 8999:04d}{1000 + rng.randint(0, 8999):04d}"


def mask_phone_str(p: str) -> str:
    return f"{p[:3]}****{p[-4:]}" if len(p) >= 7 else "***"


def mask_name_str(n: str) -> str:
    return f"{n[0]}*" if len(n) <= 2 else f"{n[0]}*{n[-1]}"


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def make_vin(wmi: str, series_idx: int, serial: int) -> str:
    # Standard 17-char synthetic VIN (no I/O/Q)
    s_code = ("7A", "9B", "9L", "X5")[series_idx % 4]
    year_code = "S" if serial % 2 == 0 else "T"
    plant = "1" if serial % 3 else "2"
    check = VIN_CHARS[(serial * 7 + series_idx * 13) % len(VIN_CHARS)]
    return f"{wmi}{s_code}{check}{year_code}{plant}C{serial:08d}"[:17]


def make_plate(prefix: str, serial: int) -> str:
    # 8-char NEV green plate e.g. 沪AD12345
    return f"{prefix}{10000 + (serial * 37) % 89999:05d}"


def load_city_centers() -> dict[str, tuple[float, float]]:
    p = REPO_ROOT / "maps" / "store-map" / "data" / "geo" / "city-centers.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    centers: dict[str, tuple[float, float]] = {}
    if isinstance(raw, dict):
        items = raw.get("cities") if isinstance(raw.get("cities"), list) else raw
        if isinstance(items, dict):
            for k, v in items.items():
                if isinstance(v, dict) and "lng" in v and "lat" in v:
                    centers[k] = (float(v["lng"]), float(v["lat"]))
                elif isinstance(v, list) and len(v) >= 2:
                    centers[k] = (float(v[0]), float(v[1]))
        elif isinstance(items, list):
            for it in items:
                if isinstance(it, dict) and "lng" in it and "lat" in it:
                    name = str(it.get("city") or it.get("name") or "").strip()
                    if name:
                        centers[name] = (float(it["lng"]), float(it["lat"]))
                        centers[name.rstrip("市")] = (float(it["lng"]), float(it["lat"]))
    return centers


def load_top30_districts() -> dict[str, list[tuple[str, float, float]]]:
    gdir = REPO_ROOT / "maps" / "top30-heatmap" / "geojson"
    out: dict[str, list[tuple[str, float, float]]] = {}
    for fp in sorted(gdir.glob("*.geojson")):
        city = fp.stem
        gj = json.loads(fp.read_text(encoding="utf-8"))
        dists: list[tuple[str, float, float]] = []
        for feat in gj.get("features", []):
            props = feat.get("properties") or {}
            name = str(props.get("name") or "").strip()
            center = props.get("center") or [116.4, 39.9]
            if name:
                dists.append((name, float(center[0]), float(center[1])))
        if dists:
            out[city] = dists
    return out


def vacuum_sqlite(db_path: Path) -> None:
    if not db_path.is_file():
        return
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("VACUUM")
    finally:
        conn.close()
    for suf in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suf)
        if sidecar.exists():
            sidecar.unlink()


# --------------------------------------------------------------------------- Main Seed Builder
def build_all(seed: int = 2026) -> None:
    t0 = time.time()
    rng = random.Random(seed)
    brand = get_brand()
    oem = brand["oem"]
    short_pfx = oem["short_prefix"]        # 云驰
    oem_brand = oem["brand_zh"]            # 云驰汽车
    wmi = oem["vin_wmi"]                   # LYC
    code_pfx = oem["store_code_prefix"]    # YC
    series_list = list(oem["vehicle_series"])  # ["全新YC-7", "YC-9", "YC-9L", "YC-X5"]
    nss_series = oem["nss_eligible_series"][0]
    bot_name = oem["wecom_bot_name"]

    today = date(2026, 12, 31)
    now_str = "2026-12-31 11:30:00"
    now_iso = "2026-12-31T11:30:00+08:00"

    city_centers = load_city_centers()
    top30_districts = load_top30_districts()
    used_person_names: set[str] = {"林致远", "苏清河", "周明哲", "陈思远", "赵语桐", bot_name}

    # 1. Build 24 Regional Supervisors (4 per region, 周明哲 leads 华东区)
    regions = ["华北区", "华东区", "华南区", "华中区", "西南区", "西北区"]
    supervisors_by_region: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_supervisors: list[dict[str, Any]] = []
    sup_idx = 1
    for reg in regions:
        for slot in range(4):
            if reg == "华东区" and slot == 0:
                sname = "周明哲"
            else:
                sname = make_name(rng, used_person_names)
            phone = make_phone(rng, 100 + sup_idx)
            sup = {
                "id": sup_idx,
                "name": sname,
                "region": reg,
                "phone": phone,
                "open_id": "ou_demo_" + sha256_hex(phone)[:16],
            }
            supervisors_by_region[reg].append(sup)
            all_supervisors.append(sup)
            sup_idx += 1

    # 2. Build exactly 120 active 1st-tier stores + 8 retired 1st-tier + 90 2nd-tier stores
    # Adjust city quotas to exact totals
    city_rows = [list(r) for r in CITY_CATALOG]
    # Trim 3 from 1st-tier (123 -> 120) and 8 from 2nd-tier (98 -> 90)
    for trim_city in ("上海", "深圳", "成都"):
        for r in city_rows:
            if r[2] == trim_city:
                r[5] -= 1
    for trim_city in ("杭州", "苏州", "青岛", "北京", "深圳", "广州", "武汉", "成都"):
        for r in city_rows:
            if r[2] == trim_city:
                r[6] -= 1

    active_stores: list[dict[str, Any]] = []
    retired_stores: list[dict[str, Any]] = []
    second_tier_stores: list[dict[str, Any]] = []

    city_abbr = {
        "上海": "SH", "杭州": "HZ", "宁波": "NB", "金华": "JH", "南京": "NJ", "苏州": "SZ",
        "无锡": "WX", "合肥": "HF", "青岛": "QD", "济南": "JN", "北京": "BJ", "天津": "TJ",
        "石家庄": "SJ", "太原": "TY", "沈阳": "SY", "长春": "CC", "哈尔滨": "HB", "深圳": "GD",
        "广州": "GZ", "佛山": "FS", "东莞": "DG", "厦门": "XM", "武汉": "WH", "郑州": "ZZ",
        "长沙": "CS", "成都": "CD", "重庆": "CQ", "贵阳": "GY", "西安": "XA", "乌鲁木齐": "XJ",
    }

    direct_counter = 0
    seq = 1
    mgr_counter = 500
    used_store_names: set[str] = set()
    branch_tags = ["东区", "西区", "南区", "北区", "新港", "中心"]
    for reg, prov, city, plate_pfx, weight, n1, n2 in city_rows:
        abbr = city_abbr[city]
        dists = top30_districts.get(city) or [(f"{city}高新区", 116.4, 39.9)]
        cc_lng, cc_lat = city_centers.get(city) or city_centers.get(city + "市") or (dists[0][1], dists[0][2])
        reg_sups = supervisors_by_region[reg]

        for i in range(n1):
            dist_name, dlng, dlat = dists[i % len(dists)]
            code = f"{code_pfx}-{abbr}{i + 1:02d}"
            is_direct = (i == 0 and direct_counter < 18)
            if is_direct:
                direct_counter += 1
            if code == "YC-SH01":
                dist_name = "浦东新区"
                for dn, x, y in dists:
                    if "浦东" in dn:
                        dist_name, dlng, dlat = dn, x, y
                        break
                store_name = f"{short_pfx}上海浦东旗舰服务中心"
                sup = supervisors_by_region["华东区"][0]  # 周明哲
                mgr1_name = "陈思远"
            else:
                short_dist = dist_name.rstrip("区县市")
                kind_label = "旗舰服务中心" if is_direct else "特约服务中心"
                store_name = f"{short_pfx}{city}{short_dist}{kind_label}"
                if store_name in used_store_names:
                    store_name = f"{short_pfx}{city}{short_dist}{branch_tags[i % len(branch_tags)]}{kind_label}"
                sup = reg_sups[seq % len(reg_sups)]
                mgr1_name = make_name(rng, used_person_names)
            used_store_names.add(store_name)

            mgrs = []
            n_mgrs = 3 if is_direct else (2 if seq % 3 != 0 else 1)
            for slot in range(1, n_mgrs + 1):
                mgr_counter += 1
                mname = mgr1_name if slot == 1 else make_name(rng, used_person_names)
                mphone = make_phone(rng, mgr_counter)
                mgrs.append({
                    "slot": slot,
                    "name": mname,
                    "phone": mphone,
                    "open_id": "ou_demo_" + sha256_hex(mphone)[:16],
                })

            road = rng.choice(ROAD_NAMES)
            addr = f"{prov}{city if city not in prov else ''}{dist_name}{road}{rng.randint(18, 688)}号"
            active_stores.append({
                "seq": seq,
                "code": code,
                "name": store_name,
                "full_name": f"{oem_brand}{city}{dist_name.rstrip('区县市')}汽车销售服务有限公司",
                "region": reg,
                "province": prov,
                "city": city if city.endswith("市") else f"{city}市",
                "city_short": city,
                "district": dist_name,
                "plate_prefix": plate_pfx,
                "weight": max(10, weight // max(1, n1)),
                "status": "active",
                "is_direct": is_direct,
                "direct_order": direct_counter if is_direct else None,
                "store_type": "直营店" if is_direct else "授权特约店",
                "store_func": "销服一体中心" if is_direct else "售后服务中心",
                "address": addr,
                "lng": round(dlng + rng.uniform(-0.02, 0.02), 6),
                "lat": round(dlat + rng.uniform(-0.02, 0.02), 6),
                "supervisor": sup,
                "managers": mgrs,
                "joined_at": (today - timedelta(days=rng.randint(180, 900))).isoformat(),
                "rating": "五星标杆" if is_direct else ("四星认证" if seq % 2 == 0 else "三星认证"),
            })
            seq += 1

        # 2nd-tier authorized stations
        for j in range(n2):
            dist_name, dlng, dlat = dists[(n1 + j) % len(dists)]
            short_dist = dist_name.rstrip("区县市")
            code2 = f"{code_pfx}2-{abbr}{j + 1:02d}"
            road = rng.choice(ROAD_NAMES)
            second_tier_stores.append({
                "id": f"second:{code2}",
                "recordId": f"rec_demo_{code2}",
                "code": code2,
                "network": "二网",
                "name": f"{short_pfx}{city}{short_dist}授权服务站",
                "originalName": f"{city}{short_dist}综合维保服务站",
                "fullName": f"{city}{short_dist}云驰授权维保服务有限公司",
                "region": reg,
                "province": prov,
                "city": city if city.endswith("市") else f"{city}市",
                "district": dist_name,
                "address": f"{prov}{dist_name}{road}{rng.randint(10, 499)}号",
                "storeType": "二网授权站",
                "functionType": "快修与保养站",
                "level": "二网",
                "rating": "认证站",
                "status": "营业中",
                "lng": round(cc_lng + rng.uniform(-0.06, 0.06), 6),
                "lat": round(cc_lat + rng.uniform(-0.06, 0.06), 6),
            })

    # Add 8 retired historical stores
    retired_cities = [("华东区", "江苏省", "南京", "NJ"), ("华北区", "河北省", "石家庄", "SJ"),
                      ("华南区", "广东省", "佛山", "FS"), ("华中区", "河南省", "郑州", "ZZ"),
                      ("西南区", "四川省", "成都", "CD"), ("西北区", "陕西省", "西安", "XA"),
                      ("华东区", "浙江省", "宁波", "NB"), ("华南区", "广东省", "东莞", "DG")]
    for idx_r, (reg, prov, city, abbr) in enumerate(retired_cities, 1):
        retired_stores.append({
            "seq": seq,
            "code": f"{code_pfx}-{abbr}9{idx_r}",
            "name": f"{short_pfx}{city}旧城历史服务中心",
            "full_name": f"{oem_brand}{city}原特约服务有限公司",
            "region": reg,
            "province": prov,
            "city": f"{city}市",
            "city_short": city,
            "district": "老城区",
            "status": "retired",
            "retired_at": (today - timedelta(days=30 * idx_r)).isoformat(),
            "retired_reason": "网点升级迁址并入同城旗舰中心",
            "supervisor": supervisors_by_region[reg][0],
            "managers": [],
            "store_type": "授权特约店",
            "store_func": "售后服务中心",
            "address": f"{prov}{city}市老城区示范路{idx_r * 10}号",
            "joined_at": "2024-03-15",
        })
        seq += 1

    assert len(active_stores) == 120, f"Expected 120 active stores, got {len(active_stores)}"
    assert len(second_tier_stores) == 90, f"Expected 90 2nd-tier stores, got {len(second_tier_stores)}"
    store_by_code = {s["code"]: s for s in active_stores}

    # =========================================================================
    # STEP A: Seed services/contacts (contacts.sqlite3 + store_directory.json)
    # =========================================================================
    import lanxin_contacts.db as cdb
    import lanxin_contacts.export as cexp

    contacts_dir = REPO_ROOT / "services" / "contacts" / "data"
    contacts_dir.mkdir(parents=True, exist_ok=True)
    contacts_db_path = contacts_dir / "contacts.sqlite3"
    if contacts_db_path.exists():
        contacts_db_path.unlink()
    cconn = cdb.connect(contacts_db_path)
    with cconn:
        for sup in all_supervisors:
            cconn.execute(
                "INSERT INTO supervisors(name, phone, open_id, open_id_resolved_at, note, created_at, updated_at, created_by, updated_by) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (sup["name"], sup["phone"], sup["open_id"], now_str, f"{sup['region']}区域督导", now_str, now_str, "linzhiyuan", "linzhiyuan"),
            )
        # Map canonical region -> primary supervisor
        for reg in regions:
            prim = supervisors_by_region[reg][0]["name"]
            sup_row = cconn.execute("SELECT id FROM supervisors WHERE name=?", (prim,)).fetchone()
            if sup_row:
                cconn.execute("INSERT OR REPLACE INTO supervisor_regions(region, supervisor_id) VALUES (?,?)", (reg, sup_row["id"]))

        for st in [*active_stores, *retired_stores]:
            cconn.execute(
                """INSERT INTO stores(
                    code, name, region, province, city, district, status,
                    retired_at, retired_reason, retired_by, note, seq,
                    created_at, updated_at, created_by, updated_by,
                    full_name, store_type, store_func, address, joined_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    st["code"], st["name"], st["region"], st["province"], st["city"], st["district"], st["status"],
                    st.get("retired_at", ""), st.get("retired_reason", ""), "linzhiyuan" if st["status"] == "retired" else "",
                    "OEM 示范网点" if st["status"] == "active" else "历史退网门店", st["seq"],
                    now_str, now_str, "linzhiyuan", "linzhiyuan",
                    st["full_name"], st["store_type"], st["store_func"], st["address"], st["joined_at"],
                ),
            )
            sup = st["supervisor"]
            cconn.execute(
                "INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at) VALUES (?,?,?,?,?,?,?)",
                (st["code"], "supervisor", 1, sup["name"], sup["phone"], sup["open_id"], now_str),
            )
            for m in st["managers"]:
                cconn.execute(
                    "INSERT INTO store_contacts(store_code, role, slot, name, phone, open_id, open_id_resolved_at) VALUES (?,?,?,?,?,?,?)",
                    (st["code"], "service_manager", m["slot"], m["name"], m["phone"], m["open_id"], now_str),
                )

        # Sample audit trail in contacts
        for idx_a, st in enumerate(active_stores[:12], 1):
            cconn.execute(
                "INSERT INTO audit_log(ts, actor, actor_role, action, store_code, store_name, summary, diff_json) VALUES (?,?,?,?,?,?,?,?)",
                (
                    (datetime(2026, 12, 31, 9, 0, tzinfo=BEIJING_TZ) - timedelta(days=idx_a)).strftime("%Y-%m-%d %H:%M:%S"),
                    "林致远" if idx_a % 2 else "周明哲", "admin" if idx_a % 2 else "supervisor",
                    "store.update", st["code"], st["name"], "更新服务经理在岗状态与通讯录信息", "{}",
                ),
            )
    store_dir_path = contacts_dir / "store_directory.json"
    cexp.export_directory(cconn, store_dir_path)
    cconn.close()
    vacuum_sqlite(contacts_db_path)
    print(f"[seed] contacts: 120 active + 8 retired stores, {len(all_supervisors)} supervisors")

    # =========================================================================
    # STEP B: Synthesize 18,000 Vehicles & 16,500 Owners (shared across Groups, NSS, VIP, Heatmap)
    # =========================================================================
    weights = [s["weight"] for s in active_stores]
    series_weights = [42, 31, 15, 12]
    colors = ["星云银", "极夜黑", "冰川白", "苍穹蓝", "云雾灰", "松影绿"]
    channels = ["直营体验中心", "授权销服中心", "线上官方订购", "集团大客户集采"]
    vip_attrs = ["科技行业高管", "创始车主", "复购推荐官", "越野俱乐部理事", "企业决策人"]

    owners: list[dict[str, Any]] = []
    vehicles: list[dict[str, Any]] = []
    fleet_count = 45
    multi_car_count = 1150
    total_owners = 16500
    total_vehicles = 18000

    # Assign how many vehicles each owner holds (sums exactly to 18,000)
    owner_vcounts = [1] * total_owners
    # 45 fleet accounts get 5..8 vehicles
    extra_needed = total_vehicles - total_owners  # 1,500 extra vehicles
    for i in range(fleet_count):
        add = 5 if i < 30 else 6
        owner_vcounts[i] = 1 + add
        extra_needed -= add
    # Multi-car owners get 2 vehicles
    for i in range(fleet_count, fleet_count + min(multi_car_count, extra_needed)):
        owner_vcounts[i] = 2
        extra_needed -= 1
    idx_extra = fleet_count
    while extra_needed > 0:
        owner_vcounts[idx_extra] += 1
        extra_needed -= 1
        idx_extra += 1

    # Pick store for each owner weighted by city scale
    owner_stores = rng.choices(active_stores, weights=weights, k=total_owners)
    veh_serial = 100001
    for oi in range(total_owners):
        st = owner_stores[oi]
        oid = f"UID{202600000 + oi}"
        oname = make_name(rng)
        ophone = make_phone(rng, 2000 + oi)
        vc = owner_vcounts[oi]
        otype = "fleet" if vc >= 5 else ("multi_car" if vc >= 2 else "personal")
        vip_lv = ""
        vip_at = ""
        if oi < 120:
            vip_lv = "S级"
            vip_at = rng.choice(vip_attrs)
        elif oi < 340:
            vip_lv = "A级"
            vip_at = rng.choice(vip_attrs)
        elif oi < 620:
            vip_lv = "B级"
            vip_at = rng.choice(vip_attrs)

        o_series: list[str] = []
        o_dates: list[str] = []
        o_vins: list[str] = []
        for k in range(vc):
            s_idx = rng.choices(range(len(series_list)), weights=series_weights, k=1)[0]
            ser = series_list[s_idx]
            vin = make_vin(wmi, s_idx, veh_serial)
            plate = make_plate(st["plate_prefix"], veh_serial)
            # Ensure rich cohort around delivery + 89 days for NSS (days ago ~80..105)
            if ser == nss_series and len(vehicles) % 5 == 0:
                days_ago = rng.randint(76, 118)
            else:
                days_ago = rng.randint(5, 540)
            deliv = (today - timedelta(days=days_ago)).isoformat()
            ch = "集团大客户集采" if otype == "fleet" else rng.choices(channels[:3], weights=[35, 50, 15], k=1)[0]
            v = {
                "vin": vin,
                "plate": plate,
                "owner_id": oid,
                "owner_name": oname,
                "owner_phone": ophone,
                "owner_phone_hash": sha256_hex(ophone),
                "series": ser,
                "model": f"{ser} 四驱智驾版" if veh_serial % 2 == 0 else f"{ser} 长续航旗舰版",
                "color": rng.choice(colors),
                "channel": ch,
                "store_code": st["code"],
                "store_name": st["name"],
                "region": st["region"],
                "city_short": st["city_short"],
                "district": st["district"],
                "delivery_date": deliv,
                "vip_level": vip_lv,
                "vip_attr": vip_at,
                "data_type": "试驾车" if (veh_serial % 180 == 0) else "客户",
            }
            vehicles.append(v)
            o_vins.append(vin)
            if ser not in o_series:
                o_series.append(ser)
            o_dates.append(deliv)
            veh_serial += 1

        owners.append({
            "owner_id": oid,
            "name": oname,
            "phone": ophone,
            "phone_hash": sha256_hex(ophone),
            "vehicle_count": vc,
            "owner_type": otype,
            "vip_level": vip_lv,
            "vip_attr": vip_at,
            "series": o_series,
            "store_code": st["code"],
            "store_name": st["name"],
            "region": st["region"],
            "city_short": st["city_short"],
            "district": st["district"],
            "first_delivery": min(o_dates),
            "latest_delivery": max(o_dates),
            "vins": o_vins,
        })

    # =========================================================================
    # STEP C: Synthesize 4,260 WeCom Customer Groups + 3,150 Timeout Events
    # =========================================================================
    import timeout_store as ts_mod

    wecom_dir = REPO_ROOT / "apps" / "wecom"
    wecom_db_path = wecom_dir / "timeout.db"
    if wecom_db_path.exists():
        wecom_db_path.unlink()
    wconn = ts_mod.connect(str(wecom_db_path))

    wecom_groups: list[dict[str, Any]] = []
    # Guarantee YC-SH01 and all 120 stores get realistic groups (total 4,260)
    base_per_store = 28
    rem_groups = 4260 - base_per_store * len(active_stores)
    extra_alloc = rng.choices(range(len(active_stores)), weights=weights, k=rem_groups)
    extra_counts = Counter(extra_alloc)

    gid_seq = 1
    for si, st in enumerate(active_stores):
        gcount = base_per_store + extra_counts[si]
        # Robot coverage ~91.8% (some stores 100%, a few 80-95%, 2 stores at 0% for "未接入机器人" demo)
        cov_ratio = 0.0 if si in (118, 119) else rng.uniform(0.86, 0.99)
        robot_target = int(round(gcount * cov_ratio))
        mgr_name = st["managers"][0]["name"] if st["managers"] else "服务经理"
        for k in range(gcount):
            rid = f"wr_demo_{gid_seq:06d}"
            in_robot = 1 if k < robot_target else 0
            is_vip_grp = (k % 6 == 0)
            gname = (
                f"{oem['wecom_default_keyword']}-{st['city_short']}-{make_name(rng)}专属尊享群"
                if is_vip_grp
                else f"{short_pfx}{st['city_short']}售后管家服务群-{k + 1:03d}"
            )
            ctime = (datetime(2026, 12, 31, tzinfo=BEIJING_TZ) - timedelta(days=rng.randint(1, 320))).strftime("%Y-%m-%d %H:%M:%S")
            wecom_groups.append({
                "room_id": rid,
                "store_code": st["code"],
                "store": st["name"],
                "region": st["region"],
                "group_name": gname,
                "create_time": ctime,
                "in_robot": in_robot,
                "owner_id": f"emp_{si:03d}_{k % 4}",
                "owner_name": mgr_name,
                "owner_dept": f"售后中心/{st['region']}/{st['name']}",
                "member_count": rng.randint(4, 9),
            })
            gid_seq += 1

    with wconn:
        wconn.execute(
            "INSERT INTO timeout_rule(rule_id, rule_name, chat_time_out, extra, updated_at) VALUES (?,?,?,?,?)",
            ("rule_5m", "客户群 5 分钟未响应超时提醒", 300, "{}", now_str),
        )
        wconn.execute(
            "INSERT INTO timeout_rule(rule_id, rule_name, chat_time_out, extra, updated_at) VALUES (?,?,?,?,?)",
            ("rule_15m", "客户群 15 分钟升级督导提醒", 900, "{}", now_str),
        )
        wconn.execute("INSERT INTO employee(userid, name) VALUES (?,?)", ("80001", bot_name))
        wconn.executemany(
            """INSERT INTO chat_store(room_id, store, raw_store, theater, group_name, create_time, in_robot, owner_id, owner_name, owner_dept, member_count)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (g["room_id"], g["store"], g["store"], g["region"], g["group_name"], g["create_time"],
                 g["in_robot"], g["owner_id"], g["owner_name"], g["owner_dept"], g["member_count"])
                for g in wecom_groups
            ],
        )
        wconn.executemany(
            "INSERT INTO robot_chat(room_id) VALUES (?)",
            [(g["room_id"],) for g in wecom_groups if g["in_robot"]],
        )

        # 3,150 timeout events across Dec 2026 (source='api' so timeout_store keeps them active!)
        robot_groups = [g for g in wecom_groups if g["in_robot"]]
        valid_msgs = [
            "请问我预约的明天上午十点首保能按时交车吗？",
            "车机升级后导航语音没有声音，麻烦技术老师看一下",
            "事故定损配件什么时候能到店？已经等了一周了",
            "请问续保方案报价单能再发我核对一下吗？",
            "冬季胎压报警灯亮了，今天下午可以进店检查吗？",
            "刚才在充电站提示慢充口解锁异常，请协助处理",
        ]
        excluded_msgs = [
            ("好的谢谢", "寒暄/结束语"),
            ("收到，辛苦了", "寒暄/结束语"),
            ("[微笑]", "纯表情"),
            ("明白啦谢谢管家", "语义复核剔除: 礼貌致谢"),
            ("好的周末见", "语义复核剔除: 闲聊结束语"),
        ]
        te_rows = []
        for ei in range(3150):
            g = rng.choice(robot_groups)
            days_back = rng.randint(0, 29)
            evt_dt = datetime(2026, 12, 31, rng.randint(8, 21), rng.randint(0, 59), rng.randint(0, 59)) - timedelta(days=days_back)
            is_excl = rng.random() < 0.34
            if is_excl:
                content, reason = rng.choice(excluded_msgs)
            else:
                content, reason = rng.choice(valid_msgs), None
            te_rows.append((
                f"msg_demo_{ei:06d}",
                "rule_5m" if ei % 4 else "rule_15m",
                "5分钟超时" if ei % 4 else "15分钟超时",
                g["room_id"],
                g["store"],
                g["region"],
                evt_dt.strftime("%Y-%m-%d %H:%M:%S"),
                f"wm_demo_{ei % 900:05d}",
                "api",
                g["group_name"],
                content,
                "text",
                reason,
            ))
        wconn.executemany(
            """INSERT INTO timeout_event(
                msg_id, rule_id, rule_name, room_id, store, theater, created_at, customer_id,
                source, room_name, content, msgtype, exclude_reason
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            te_rows,
        )
        wconn.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES (?,?)", ("last_sync_at", now_str))
        wconn.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES (?,?)", ("robot_name", bot_name))
    wconn.close()
    vacuum_sqlite(wecom_db_path)

    # Write apps/wecom/data.json matching coverage_query.py structure
    all_by_store: Counter[str] = Counter()
    fil_by_store: Counter[str] = Counter()
    all_by_region: Counter[str] = Counter()
    fil_by_region: Counter[str] = Counter()
    monthly_all: dict[str, Counter[str]] = defaultdict(Counter)
    monthly_fil: dict[str, Counter[str]] = defaultdict(Counter)
    for g in wecom_groups:
        all_by_store[g["store"]] += 1
        all_by_region[g["region"]] += 1
        ym = g["create_time"][:7]
        monthly_all[ym][g["store"]] += 1
        if g["in_robot"]:
            fil_by_store[g["store"]] += 1
            fil_by_region[g["region"]] += 1
            monthly_fil[ym][g["store"]] += 1

    def _stat_block(sc: Counter[str], rc: Counter[str]) -> dict[str, Any]:
        return {
            "count": sum(sc.values()),
            "store_count": len(sc),
            "store_stats": dict(sc.most_common()),
            "theater_stats": dict(rc.most_common()),
        }

    months_sorted = sorted(monthly_all.keys())
    years_sorted = sorted({m[:4] for m in months_sorted})
    monthly_data = {}
    for ym in months_sorted:
        monthly_data[ym] = {
            "all": {"count": sum(monthly_all[ym].values()), "store_count": len(monthly_all[ym]), "stores": dict(monthly_all[ym])},
            "filter": {"count": sum(monthly_fil[ym].values()), "store_count": len(monthly_fil[ym]), "stores": dict(monthly_fil[ym])},
        }
    total_all_cnt = sum(all_by_store.values())
    total_fil_cnt = sum(fil_by_store.values())
    wecom_data = {
        "updated_at": now_str,
        "robot_name": bot_name,
        "summary": {
            "all_total": total_all_cnt,
            "all_valid": total_all_cnt,
            "all_invalid": 0,
            "filter_total": total_fil_cnt,
            "filter_valid": total_fil_cnt,
            "filter_invalid": 0,
            "robots": [bot_name],
        },
        "stats": {
            "national": {
                "all": _stat_block(all_by_store, all_by_region),
                "filter": _stat_block(fil_by_store, fil_by_region),
            },
            "after_may1": {
                "all": _stat_block(all_by_store, all_by_region),
                "filter": _stat_block(fil_by_store, fil_by_region),
            },
            "monthly": {
                "months": months_sorted,
                "years": years_sorted,
                "data": monthly_data,
            },
        },
    }
    (wecom_dir / "data.json").write_text(json.dumps(wecom_data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[seed] wecom: {len(wecom_groups)} groups, 3150 timeout events")

    # =========================================================================
    # STEP D: Seed services/groups (groups.sqlite3 + store_groups.json)
    # =========================================================================
    import lanxin_groups.db as gdb
    import lanxin_groups.export as gexp

    groups_dir = REPO_ROOT / "services" / "groups" / "data"
    groups_dir.mkdir(parents=True, exist_ok=True)
    groups_db_path = groups_dir / "groups.sqlite3"
    if groups_db_path.exists():
        groups_db_path.unlink()
    gconn = gdb.connect(groups_db_path)
    with gconn:
        for st in [*active_stores, *retired_stores]:
            gconn.execute(
                """INSERT INTO canonical_stores(
                    code, name, region, province, city, district, status, seq,
                    full_name, store_type, store_func, address, joined_at,
                    supervisor_name, service_managers_json, feishu_ready, note,
                    retired_at, retired_reason, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    st["code"], st["name"], st["region"], st["province"], st["city"], st["district"], st["status"], st["seq"],
                    st["full_name"], st["store_type"], st["store_func"], st["address"], st["joined_at"],
                    st["supervisor"]["name"], json.dumps([m["name"] for m in st["managers"]], ensure_ascii=False),
                    1 if st["managers"] else 0, "", st.get("retired_at", ""), st.get("retired_reason", ""), now_str,
                ),
            )
            if st["status"] == "active":
                gconn.execute(
                    """INSERT INTO store_mappings(raw_name, raw_code, target_code, status, source, confidence, group_count, robot_group_count, note, updated_at, updated_by)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        st["name"], st["code"], st["code"], "mapped", "auto", "high",
                        all_by_store.get(st["name"], 0), fil_by_store.get(st["name"], 0), "", now_str, "system",
                    ),
                )

        # Insert all 16,500 owner_profiles
        gconn.executemany(
            """INSERT INTO owner_profiles(
                owner_id, customer_name, phone, address, name_masked, phone_masked, phone_hash,
                vehicle_count, owner_type, vip_level, vip_attr, series_json, channels_json,
                primary_store_code, primary_store_name, primary_region, linked_group_count,
                city_region, first_delivery_date, latest_delivery_date, active_vehicle_count, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    o["owner_id"], o["name"], o["phone"], f"{o['city_short']}市{o['district']}",
                    mask_name_str(o["name"]), mask_phone_str(o["phone"]), o["phone_hash"],
                    o["vehicle_count"], o["owner_type"], o["vip_level"], o["vip_attr"],
                    json.dumps(o["series"], ensure_ascii=False), json.dumps(["官方直联"], ensure_ascii=False),
                    o["store_code"], o["store_name"], o["region"], 1 if o["vehicle_count"] >= 1 else 0,
                    f"{o['city_short']}·{o['district']}", o["first_delivery"], o["latest_delivery"], o["vehicle_count"], now_str,
                )
                for o in owners
            ],
        )

        # Insert all 18,000 vehicle_attribution + owner_vehicles
        gconn.executemany(
            """INSERT INTO vehicle_attribution(
                vin, plate, user_phone_hash, owner_phone_hash, owner_id, user_id, brand,
                aftersales_series, series, model, body_color, sales_channel,
                own_store_code, own_store_name, delivery_store_code, delivery_store_name,
                data_type, vip_level, vip_attr, delivery_date, relation_created_at,
                owner_name, user_name, owner_phone, user_phone, owner_name_masked, user_name_masked,
                target_code, source, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    v["vin"], v["plate"], v["owner_phone_hash"], v["owner_phone_hash"], v["owner_id"], v["owner_id"],
                    oem_brand, v["series"], v["series"], v["model"], v["color"], v["channel"],
                    v["store_code"], v["store_name"], v["store_code"], v["store_name"],
                    v["data_type"], v["vip_level"], v["vip_attr"], v["delivery_date"], v["delivery_date"],
                    v["owner_name"], v["owner_name"], v["owner_phone"], v["owner_phone"],
                    mask_name_str(v["owner_name"]), mask_name_str(v["owner_name"]),
                    v["store_code"], "demo_seed", now_str,
                )
                for v in vehicles
            ],
        )
        gconn.executemany(
            "INSERT INTO owner_vehicles(owner_id, vin, role, is_non_customer, updated_at) VALUES (?,?,?,?,?)",
            [(v["owner_id"], v["vin"], "owner_user", 1 if v["data_type"] == "试驾车" else 0, now_str) for v in vehicles],
        )

        # Group assignments (4,260 WeCom rooms)
        gconn.executemany(
            """INSERT INTO group_assignments(
                room_id, group_name, in_robot, owner_id, owner_name, owner_dept, raw_store, raw_theater,
                create_time, member_count, target_code, target_name, target_region,
                status, method, updated_at, updated_by
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (
                    g["room_id"], g["group_name"], g["in_robot"], g["owner_id"], g["owner_name"], g["owner_dept"],
                    g["store"], g["region"], g["create_time"], g["member_count"],
                    g["store_code"], g["store"], g["region"], "assigned", "vehicle", now_str, "system",
                )
                for g in wecom_groups
            ],
        )

        # Custom store segments
        segs = [
            ("direct-stores", "直营旗舰门店", "全国直营标杆服务中心", 1, [s["code"] for s in active_stores if s["is_direct"]]),
            ("winter-care", "北方冬季保客专项店", "华北与西北冬季维保关怀试点门店", 0, [s["code"] for s in active_stores if s["region"] in ("华北区", "西北区")][:24]),
            ("pilot-ai", "智能保客标杆试点店", "首批启用 AI 保客同权运营试点门店", 0, [s["code"] for s in active_stores[:20]]),
        ]
        for slug, sname, sdesc, is_sys, codes in segs:
            gconn.execute(
                "INSERT INTO segments(slug, name, description, is_system, created_at, updated_at, created_by, updated_by) VALUES (?,?,?,?,?,?,?,?)",
                (slug, sname, sdesc, is_sys, now_str, now_str, "linzhiyuan", "linzhiyuan"),
            )
            gconn.executemany(
                "INSERT INTO segment_stores(segment_slug, store_code, added_at, added_by) VALUES (?,?,?,?)",
                [(slug, c, now_str, "linzhiyuan") for c in codes],
            )
        gconn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('last_sync_at', ?)", (now_str,))

    store_groups_path = groups_dir / "store_groups.json"
    gexp.export_payload(gconn, store_groups_path)
    gconn.close()
    vacuum_sqlite(groups_db_path)
    print(f"[seed] groups: {len(owners)} owners, {len(vehicles)} vehicles, {len(wecom_groups)} group assignments")

    # =========================================================================
    # STEP E: Seed services/dms-sync (reportdb.sqlite3 + 30 snapshots + exemptions + dms_hub + template)
    # =========================================================================
    import reportdb.calc as rcalc
    import reportdb.db as rdb

    dms_dir = REPO_ROOT / "services" / "dms-sync"
    # 1) Generate clean reportdb/seed_data.json matching reportdb.db.seed_if_empty()
    seed_data = {
        "source": "云驰汽车 OEM 示范模板",
        "spare_threshold": 0.8,
        "regions": list(regions),
        "direct_stores": [s["name"] for s in active_stores if s["is_direct"]],
        "stores": [
            {
                "code": s["code"],
                "name": s["name"],
                "region": s["region"],
                "province": s["province"],
                "city": s["city"],
                "district": s["district"],
                "seq": s["seq"],
                "direct_order": s["direct_order"],
                "active": 1,
                "supervisor": s["supervisor"]["name"],
            }
            for s in active_stores
        ],
        "spare_parts": [
            {"sort_order": i + 1, "code": c, "name": n, "std_qty": q, "group_label": g, "counted": 1}
            for i, (c, n, q, g) in enumerate(SPARE_PARTS_CATALOG)
        ],
    }
    (dms_dir / "reportdb" / "seed_data.json").write_text(json.dumps(seed_data, ensure_ascii=False, indent=2), encoding="utf-8")

    reportdb_path = dms_dir / "data" / "reportdb.sqlite3"
    reportdb_path.parent.mkdir(parents=True, exist_ok=True)
    if reportdb_path.exists():
        reportdb_path.unlink()

    rconn = rdb.connect(reportdb_path)
    rdb.migrate(rconn)
    with rconn:
        # Ensure stores have supervisor names populated
        for s in active_stores:
            rconn.execute(
                "INSERT OR REPLACE INTO stores(code, name, region, province, city, district, seq, direct_order, active, source, in_bitable, updated_at, supervisor) "
                "VALUES (?,?,?,?,?,?,?,?,1,'bitable',1,?,?)",
                (s["code"], s["name"], s["region"], s["province"], s["city"], s["district"], s["seq"], s["direct_order"], now_str, s["supervisor"]["name"]),
            )
        # Seed 5 demo users into reportdb users table
        demo_users = [
            ("linzhiyuan", "林致远", "admin", 1, ""),
            ("suqinghe", "苏清河", "readonly_admin", 1, ""),
            ("zhoumingzhe", "周明哲", "supervisor", 1, "周明哲"),
            ("chensiyuan", "陈思远", "store", 1, ""),
            ("zhaoyutong", "赵语桐", "user", 0, ""),
        ]
        for uname, dname, urole, fd, sname in demo_users:
            rconn.execute(
                "INSERT OR IGNORE INTO users(username, display_name, role, full_detail, auth_source, created_at, created_by, supervisor_name) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (uname, dname, urole, fd, "oidc", now_str, "system", sname or None),
            )

    # Populate detail rows for the latest 3 snapshots (plus fast computed report_results for all 30 days!)
    # That keeps reportdb.sqlite3 compact (~6-8 MB) while giving rich 30-day trend history + thousands of real detail rows!
    sample_vehs_for_report = vehicles[:3600]
    snap_dates = [(today - timedelta(days=d)).isoformat() for d in range(29, -1, -1)]
    detail_dates = set(snap_dates[-2:])  # Full detail rows on latest 2 days; cached computed tables for all 30 days

    latest_cached_payloads: dict[str, str] = {}
    for idx_d, sdate in enumerate(snap_dates):
        is_detail = sdate in detail_dates
        if is_detail:
            with rconn:
                # 1) stock_items (120 stores * 30 parts = 3,600 rows)
                stock_rows = []
                row_no = 1
                for st in active_stores:
                    fill_bias = 0.94 if st["is_direct"] else rng.uniform(0.76, 0.96)
                    for pcode, pname, std_qty, cat in SPARE_PARTS_CATALOG:
                        avail = round(std_qty * rng.uniform(0.5, 1.8), 0) if rng.random() < fill_bias else 0
                        stock_rows.append((
                            sdate, row_no, str(row_no), st["name"], pcode, pname, "云驰全系", "主备件库", f"A-{row_no % 40:02d}",
                            "120", "110", "105", "112", "180", int(avail), "件", str(int(avail)), str(int(avail)), "0",
                            cat, "高频", str(int(avail * 112)), "否", pcode.replace("-", "").upper(), st["code"],
                        ))
                        row_no += 1
                rconn.executemany(
                    """INSERT INTO stock_items(
                        snapshot_date, row_no, seq, store_name, part_no, part_name, model, warehouse, location,
                        purchase_price, cash_cost, rebate_cost, cost_price, sale_price, available_qty, unit,
                        book_qty, theory_qty, defective_qty, category, velocity, stock_amount, is_replacement,
                        part_key, store_code
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    stock_rows,
                )

                # 2) task_items (1,200招揽任务)
                task_rows = []
                for ti, v in enumerate(sample_vehs_for_report[:1200], 1):
                    done_flag = rng.random() < (0.86 if store_by_code[v["store_code"]]["is_direct"] else 0.79)
                    t_status = "已预约进店" if done_flag else rng.choice(["待回访", "跟进中"])
                    task_rows.append((
                        sdate, ti, str(ti), v["region"], v["store_code"], v["store_name"],
                        f"TK{sdate.replace('-', '')}{ti:04d}", "定期保养招揽", t_status, v["series"], v["vin"],
                        v["owner_name"], v["owner_phone"], v["owner_name"], v["owner_phone"],
                        sdate if done_flag else "", f"AP{ti:06d}" if done_flag else "",
                        (today - timedelta(days=rng.randint(3, 25))).isoformat(),
                        (today + timedelta(days=rng.randint(1, 20))).isoformat(),
                        sdate if done_flag else "", "服务管家" if done_flag else "",
                        "有效", sdate if done_flag else "", v["region"], 1,
                    ))
                rconn.executemany(
                    """INSERT INTO task_items(
                        snapshot_date, row_no, seq, src_region, store_code, store_name, task_code, task_type,
                        task_status, series, vin, user_name, user_phone, owner_name, owner_phone, next_appt_time,
                        appt_no, created_at, due_date, first_visit_date, first_visitor, status, closed_at, region, in_scope
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    task_rows,
                )

                # 3) first_service (1,200首保)
                fs_rows = []
                for fi, v in enumerate(sample_vehs_for_report[600:1800], 1):
                    done = rng.random() < (0.91 if store_by_code[v["store_code"]]["is_direct"] else 0.84)
                    fs_rows.append((
                        sdate, fi, v["vin"], v["region"], v["store_code"], v["store_name"],
                        v["delivery_date"], (today - timedelta(days=rng.randint(1, 15))).isoformat(), "2026-12",
                        "是" if done else "否", sdate if done else "",
                        v["store_code"] if done else "", v["store_name"] if done else "",
                        f"WOFS{fi:06d}" if done else "", v["region"], 1,
                    ))
                rconn.executemany(
                    """INSERT INTO first_service(
                        snapshot_date, row_no, vin, src_region, store_code, store_name, deliver_date, due_date,
                        assess_month, done, actual_date, actual_store_code, actual_store_name, work_order_no, region, in_scope
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    fs_rows,
                )

                # 4) second_service (900二保)
                ss_rows = []
                for si_i, v in enumerate(sample_vehs_for_report[1200:2100], 1):
                    done = rng.random() < (0.83 if store_by_code[v["store_code"]]["is_direct"] else 0.74)
                    ss_rows.append((
                        sdate, si_i, v["vin"], v["region"], v["store_code"], v["store_name"],
                        v["delivery_date"], (today - timedelta(days=rng.randint(1, 20))).isoformat(), "2026-12",
                        "是" if done else "否", sdate if done else "",
                        v["store_code"] if done else "", v["store_name"] if done else "",
                        f"WOSS{si_i:06d}" if done else "", v["region"], 1,
                    ))
                rconn.executemany(
                    """INSERT INTO second_service(
                        snapshot_date, row_no, vin, src_region, store_code, store_name, first_date, due_date,
                        assess_month, done, actual_date, actual_store_code, actual_store_name, work_order_no, region, in_scope
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ss_rows,
                )

                # 5) new_policy (900新保)
                np_rows = []
                for ni, v in enumerate(sample_vehs_for_report[1800:2700], 1):
                    done = rng.random() < (0.93 if store_by_code[v["store_code"]]["is_direct"] else 0.88)
                    np_rows.append((
                        sdate, ni, v["vin"], v["region"], v["store_code"], v["store_name"],
                        v["delivery_date"], "2026-12", "是" if done else "否", "",
                        sdate if done else "", v["region"] if done else "",
                        v["store_code"] if done else "", v["store_name"] if done else "",
                        "官保直出" if done else "待跟进", v["region"], 1,
                    ))
                rconn.executemany(
                    """INSERT INTO new_policy(
                        snapshot_date, row_no, vin, src_region, store_code, store_name, deliver_date, assess_month,
                        done, remark, effective_time, insure_region, insure_store_code, insure_store_name,
                        insurance_attr, region, in_scope
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    np_rows,
                )

                # 6) renewal (900续保)
                rn_rows = []
                for ri, v in enumerate(sample_vehs_for_report[2700:3600], 1):
                    done = rng.random() < (0.76 if store_by_code[v["store_code"]]["is_direct"] else 0.68)
                    rn_rows.append((
                        sdate, ri, v["vin"], v["region"], v["store_code"], v["store_name"],
                        "官保续保", (today + timedelta(days=rng.randint(-10, 20))).isoformat(), "2026-12",
                        "是" if done else "否", "", sdate if done else "",
                        v["region"] if done else "", v["store_code"] if done else "", v["store_name"] if done else "",
                        v["region"], 1, "renewal",
                    ))
                rconn.executemany(
                    """INSERT INTO renewal(
                        snapshot_date, row_no, vin, src_region, store_code, store_name, insurance_attr, expire_time,
                        assess_month, done, remark, effective_time, renew_region, renew_store_code, renew_store_name,
                        region, in_scope, origin
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    rn_rows,
                )

                rconn.execute(
                    "INSERT INTO snapshots(snapshot_date, ingested_at, source, files, row_counts, region_mode, calc_ms) VALUES (?,?,?,?,?,?,?)",
                    (
                        sdate, f"{sdate} 08:35:00", "dms_hub",
                        json.dumps(["stock", "task", "first_service", "second_service", "new_policy", "renewal"]),
                        json.dumps({"stock": 3600, "task": 1200, "first-service": 1200, "second-service": 900, "new-policy": 900, "renewal": 900}),
                        "merged", 185,
                    ),
                )
            # Compute genuine report_results using reportdb.calc.compute_and_store
            rcalc.compute_and_store(rconn, sdate, region_mode="merged")
            for row in rconn.execute(
                "SELECT table_key, payload FROM report_results WHERE snapshot_date=? AND region_mode='merged'",
                (sdate,),
            ):
                latest_cached_payloads[row["table_key"]] = row["payload"]
        else:
            # Earlier 28 days: register snapshot metadata (will clone computed payloads once ready below)
            with rconn:
                rconn.execute(
                    "INSERT INTO snapshots(snapshot_date, ingested_at, source, files, row_counts, region_mode, calc_ms) VALUES (?,?,?,?,?,?,?)",
                    (
                        sdate, f"{sdate} 08:35:00", "dms_hub",
                        json.dumps(["stock", "task", "first_service", "second_service", "new_policy", "renewal"]),
                        json.dumps({"stock": 3600, "task": 1150 + idx_d * 2, "first-service": 1120 + idx_d * 3, "second-service": 860 + idx_d, "new-policy": 880 + idx_d, "renewal": 870 + idx_d}),
                        "merged", 160 + idx_d,
                    ),
                )

    # Backfill cached report_results for earlier 28 dates so trend charts span full 30 days
    with rconn:
        for sdate in snap_dates[:-2]:
            for tkey, pjson in latest_cached_payloads.items():
                rconn.execute(
                    "INSERT OR REPLACE INTO report_results(snapshot_date, table_key, region_mode, computed_at, payload) VALUES (?,?,?,?,?)",
                    (sdate, tkey, "merged", f"{sdate} 08:36:00", pjson),
                )

        # Seed 86 realistic exemptions + append-only exemption_log
        indicators = ["first_service", "second_service", "new_policy", "renewal", "task"]
        ex_reasons = [
            ("客户长期异地出差", "车主近期常驻海外，已确认返程后预约入厂"),
            ("车辆在修待件", "事故维修期间跨越首保考核窗口，已附工单凭证"),
            ("集团集采统一投保", "集团大客户由总部统保平台出单，非门店流失"),
            ("出口车挂店", "跨境贸易车辆已离境，不计入国内常规维保考核"),
        ]
        for ex_i in range(86):
            v = sample_vehs_for_report[200 + ex_i * 17]
            ind = indicators[ex_i % len(indicators)]
            cat, rtxt = ex_reasons[ex_i % len(ex_reasons)]
            st_ex = "approved" if ex_i < 54 else ("pending" if ex_i < 74 else "rejected")
            req_at = (datetime(2026, 12, 31, 10, 0) - timedelta(days=rng.randint(1, 22))).strftime("%Y-%m-%d %H:%M:%S")
            rev_at = (datetime(2026, 12, 31, 11, 0) - timedelta(days=rng.randint(0, 10))).strftime("%Y-%m-%d %H:%M:%S") if st_ex != "pending" else None
            cur = rconn.execute(
                """INSERT INTO exemptions(
                    vin, vin_key, indicator, store_code, store_name, region, reason_category, reason,
                    evidence, requested_by, requested_at, request_snapshot, status, reviewed_by, reviewed_at,
                    review_comment, effective_from
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    v["vin"], v["vin"].upper(), ind, v["store_code"], v["store_name"], v["region"],
                    cat, rtxt, "已附回访记录与工单核验截图",
                    store_by_code[v["store_code"]]["supervisor"]["name"], req_at, today.isoformat(),
                    st_ex, "林致远" if rev_at else None, rev_at,
                    "材料齐备，核准豁免" if st_ex == "approved" else ("需补充车主确认记录" if st_ex == "rejected" else None),
                    snap_dates[-2] if st_ex == "approved" else None,
                ),
            )
            eid = cur.lastrowid
            rconn.execute(
                "INSERT INTO exemption_log(exemption_id, at, actor, action, from_status, to_status, comment) VALUES (?,?,?,?,?,?,?)",
                (eid, req_at, store_by_code[v["store_code"]]["supervisor"]["name"], "submit", None, "pending", rtxt),
            )
            if st_ex != "pending":
                rconn.execute(
                    "INSERT INTO exemption_log(exemption_id, at, actor, action, from_status, to_status, comment) VALUES (?,?,?,?,?,?,?)",
                    (eid, rev_at, "林致远", "approve" if st_ex == "approved" else "reject", "pending", st_ex, "已复核"),
                )

    rconn.close()
    vacuum_sqlite(reportdb_path)

    # Create clean DMS hub catalog & clean sample Excel template
    dms_hub_dir = dms_dir / "data" / "dms_hub"
    dms_hub_dir.mkdir(parents=True, exist_ok=True)
    catalog = {
        "updated_at": now_iso,
        "source": "OEM 标准化数据同步中台（云驰汽车样板）",
        "datasets": {
            "district_reports": {"status": "ok", "synced_at": now_iso, "snapshot_date": today.isoformat(), "row_count": 8700},
            "accident_repair_orders": {"status": "ok", "synced_at": now_iso, "snapshot_date": today.isoformat(), "row_count": 430},
            "maintenance_reminders": {"status": "ok", "synced_at": now_iso, "snapshot_date": today.isoformat(), "row_count": 1200},
            "customer_vehicles": {"status": "ok", "synced_at": now_iso, "snapshot_date": today.isoformat(), "row_count": 18000},
        },
    }
    (dms_hub_dir / "catalog.json").write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    # Clean report_template.xlsx for dms-sync/app/assets
    tpl_path = dms_dir / "app" / "assets" / "report_template.xlsx"
    tpl_path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws0 = wb.active
    ws0.title = "总表"
    ws0.append(["区域", "招揽实施率", "首保实施率", "二保实施率", "新保投保率", "续保投保率", "常备件备库率"])
    for reg in regions:
        ws0.append([reg, "83.6%", "87.2%", "78.4%", "90.1%", "72.8%", "91.5%"])
    for sheet_name in ("备件库存明细", "招揽实施率", "首保", "二保", "新保", "续保", "直营店指标", "区域指标排序", "直营店指标排序", "常备件备库率"):
        ws = wb.create_sheet(sheet_name)
        ws.append(["云驰汽车售后运营样板模板", sheet_name, today.isoformat()])
    wb.save(tpl_path)
    print("[seed] reportdb & dms-sync: 30 snapshots, 86 exemptions, clean template")

    # =========================================================================
    # STEP F: Seed apps/accident (430 accident repair orders + .xlsx reports)
    # =========================================================================
    acc_dir = REPO_ROOT / "apps" / "accident" / "data"
    acc_orders_dir = acc_dir / "repair_orders"
    acc_reports_dir = acc_dir / "reports"
    acc_orders_dir.mkdir(parents=True, exist_ok=True)
    acc_reports_dir.mkdir(parents=True, exist_ok=True)

    acc_records = []
    # 68 in-shop (29 >=7d incl 18 >=10d incl 11 >=14d, plus 39 <7d) + 362 completed
    overdue_days_pool = (
        [rng.randint(14, 24) for _ in range(11)]
        + [rng.randint(10, 13) for _ in range(7)]
        + [rng.randint(7, 9) for _ in range(11)]
        + [rng.randint(1, 6) for _ in range(39)]
    )
    in_shop_statuses = ["待派工", "接车", "维修中"]
    # Ensure YC-SH01 has at least 4 in-shop orders (including >=10d and >=14d) for Store role demo!
    sh01_vehs = [v for v in vehicles if v["store_code"] == "YC-SH01"][:12]
    acc_pool = sh01_vehs + vehicles[4000:4000 + (430 - len(sh01_vehs))]
    for ai, v in enumerate(acc_pool):
        if ai < len(overdue_days_pool):
            days_in = overdue_days_pool[ai]
            status = in_shop_statuses[ai % 3]
            stage = status
            done_qc = False
            qc_dt = None
            dep_dt = None
        else:
            days_in = rng.randint(2, 11)
            status = "已结算"
            stage = "维修完成"
            done_qc = True
            qc_dt = (today - timedelta(days=rng.randint(0, 3))).isoformat()
            dep_dt = qc_dt
        entry_dt = (today - timedelta(days=days_in)).isoformat()
        est_dt = (today + timedelta(days=rng.randint(1, 5))).isoformat() if not done_qc else dep_dt
        st_obj = store_by_code[v["store_code"]]
        acc_records.append({
            "repair_order_no": f"RO{today.strftime('%Y%m')}{ai + 1:05d}",
            "store_code": v["store_code"],
            "store_name": v["store_name"],
            "region": v["region"],
            "status": status,
            "current_stage": stage,
            "service_advisor": st_obj["managers"][0]["name"] if st_obj["managers"] else "服务顾问",
            "entry_date": entry_dt,
            "est_delivery_date": est_dt,
            "qc_date": qc_dt,
            "settlement_date": dep_dt,
            "payment_date": dep_dt,
            "departure_date": dep_dt,
            "plate_no": v["plate"],
            "vin": v["vin"],
            "vehicle_model": v["series"],
            "days_in_shop": days_in,
            "is_qc_completed": done_qc,
            "sender_name": mask_name_str(v["owner_name"]),
            "sender_phone": mask_phone_str(v["owner_phone"]),
        })

    acc_snap = {
        "snapshot_date": today.isoformat(),
        "snapshot_start": (today - timedelta(days=30)).isoformat(),
        "snapshot_end": today.isoformat(),
        "source": "dms_hub",
        "source_file": f"accident_orders_{today.isoformat()}.xlsx",
        "generated_at": now_iso,
        "total_records": len(acc_records),
        "accident_records": len(acc_records),
        "skipped_non_accident": 0,
        "records": acc_records,
    }
    (acc_orders_dir / f"repair_orders_{today.isoformat()}.json").write_text(json.dumps(acc_snap, ensure_ascii=False, indent=2), encoding="utf-8")
    (dms_hub_dir / "accident_repair_orders.json").write_text(json.dumps(acc_snap, ensure_ascii=False), encoding="utf-8")

    # Generate sample national accident Excel report
    awb = openpyxl.Workbook()
    aws = awb.active
    aws.title = "全国事故车超期汇总"
    aws.append(["派工单号", "大区", "门店编码", "门店名称", "VIN", "车系", "在修状态", "在修天数"])
    for r in [x for x in acc_records if not x["is_qc_completed"] and x["days_in_shop"] >= 7]:
        aws.append([r["repair_order_no"], r["region"], r["store_code"], r["store_name"], r["vin"], r["vehicle_model"], r["status"], r["days_in_shop"]])
    awb.save(acc_reports_dir / f"national_accident_report_{today.isoformat()}.xlsx")

    # Clean accident config/stores.json
    (REPO_ROOT / "apps" / "accident" / "config" / "stores.json").write_text(
        json.dumps({"national_recipients": [{"name": "林致远", "role": "超级管理员", "open_id": "ou_demo_linzhiyuan"}]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[seed] accident: {len(acc_records)} orders (68 in-shop, 29 >=7d)")

    # =========================================================================
    # STEP G: Seed apps/vip (620 VIPs + 185 maintenance tasks + 132 closed-loop confirmed)
    # =========================================================================
    vip_dir = REPO_ROOT / "apps" / "vip" / "data"
    vip_dir.mkdir(parents=True, exist_ok=True)
    vip_vehs = [v for v in vehicles if v["vip_level"]][:620]
    vip_cache_rows = [
        {
            "vin": v["vin"],
            "name": v["owner_name"],
            "customer_type": "尊享VIP车主",
            "vip_level": v["vip_level"],
            "vip_attr": v["vip_attr"],
            "series": v["series"],
            "store_code": v["store_code"],
            "store_name": v["store_name"],
            "region": v["region"],
        }
        for v in vip_vehs
    ]
    vip_cache_obj = {"synced_at": now_str, "count": len(vip_cache_rows), "by_vin": {r["vin"]: r for r in vip_cache_rows}, "records": vip_cache_rows}
    (vip_dir / "vip_cache.json").write_text(json.dumps(vip_cache_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    vip_recips = [
        {
            "name": sup["name"],
            "open_id": sup["open_id"],
            "regions": [sup["region"]],
            "levels": ["S级", "A级", "B级"],
            "role": "督导",
        }
        for sup in all_supervisors
    ] + [
        {"name": "林致远", "open_id": "ou_demo_linzhiyuan", "regions": regions, "levels": ["S级", "A级"], "role": "管理员"}
    ]
    (vip_dir / "recipients_list.json").write_text(
        json.dumps({"synced_at": now_str, "count": len(vip_recips), "recipients": vip_recips}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    sent_tasks: dict[str, Any] = {}
    vip_dms_tasks: list[dict[str, Any]] = []
    for vi, v in enumerate(vip_vehs[:185], 1):
        tcode = f"VIPTK202612{vi:04d}"
        is_confirmed = vi <= 132
        st_obj = store_by_code[v["store_code"]]
        sup_name = st_obj["supervisor"]["name"]
        sent_at = (datetime(2026, 12, 31, 9, 5) - timedelta(days=rng.randint(0, 18))).strftime("%Y-%m-%d %H:%M:%S")
        due_dt = (today + timedelta(days=rng.randint(1, 14))).isoformat()
        vip_dms_tasks.append({
            "task_code": tcode,
            "vin": v["vin"],
            "store_code": v["store_code"],
            "store_name": v["store_name"],
            "region": v["region"],
            "task_type": "定期保养提醒",
            "task_status": "已预约" if is_confirmed else "待跟进",
            "series": v["series"],
            "owner_name": v["owner_name"],
            "user_name": v["owner_name"],
            "due_date": due_dt,
            "created_at": sent_at[:10],
            "vip_level": v["vip_level"],
            "vip_attr": v["vip_attr"],
        })
        sent_tasks[tcode] = {
            "task_code": tcode,
            "vin": v["vin"],
            "customer_name": v["owner_name"],
            "vip_level": v["vip_level"],
            "store_code": v["store_code"],
            "store_name": v["store_name"],
            "region": v["region"],
            "supervisor": sup_name,
            "sent_at": sent_at,
            "message_id": f"om_demo_vip_{vi:05d}",
            "tracking_status": "已提醒门店" if is_confirmed else "待提醒门店",
            "confirmed_at": sent_at if is_confirmed else "",
            "confirmed_by": sup_name if is_confirmed else "",
        }
    (vip_dir / "sent_tasks.json").write_text(json.dumps({"updated_at": now_str, "tasks": sent_tasks}, ensure_ascii=False, indent=2), encoding="utf-8")
    (vip_dir / "latest_dms_tasks.json").write_text(
        json.dumps({"synced_at": now_str, "snapshot_date": today.isoformat(), "records": vip_dms_tasks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (dms_hub_dir / "maintenance_reminders.json").write_text(
        json.dumps({"synced_at": now_str, "snapshot_date": today.isoformat(), "records": vip_dms_tasks}, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"[seed] vip: {len(vip_cache_rows)} VIPs, {len(vip_dms_tasks)} tasks (132 confirmed)")

    # =========================================================================
    # STEP H: Seed apps/nss (1,560 全新YC-7 vehicles, 1,120 NPS scores, sent_log, 4 weekly reports)
    # =========================================================================
    nss_dir = REPO_ROOT / "apps" / "nss" / "data"
    nss_wr_dir = nss_dir / "weekly_reports"
    nss_dir.mkdir(parents=True, exist_ok=True)
    nss_wr_dir.mkdir(parents=True, exist_ok=True)

    nss_cfg = REPO_ROOT / "apps" / "nss" / "config" / "settings.json"
    if nss_cfg.is_file():
        cfg_obj = json.loads(nss_cfg.read_text(encoding="utf-8"))
        cfg_obj.setdefault("eligibility", {})["series_names"] = [nss_series]
        cfg_obj["eligibility"]["excluded_data_types"] = ["试驾车"]
        cfg_obj["offset_days"] = 89
        nss_cfg.write_text(json.dumps(cfg_obj, ensure_ascii=False, indent=2), encoding="utf-8")

    nss_pool = [v for v in vehicles if v["series"] == nss_series and v["data_type"] != "试驾车"][:1560]
    nss_vehicles = []
    sent_log_entries = []
    participating_vins = []
    nps_scores: dict[str, int] = {}

    for ni, v in enumerate(nss_pool):
        # Guarantee 28 vehicles due TODAY (2026-12-31), 160 due in next 7 days, rest in past 30 days
        if ni < 28:
            due_dt = today
            deliv_dt = today - timedelta(days=89)
        elif ni < 188:
            due_dt = today + timedelta(days=rng.randint(1, 14))
            deliv_dt = due_dt - timedelta(days=89)
        else:
            due_dt = today - timedelta(days=rng.randint(1, 35))
            deliv_dt = due_dt - timedelta(days=89)
        st_obj = store_by_code[v["store_code"]]
        nss_vehicles.append({
            "vin": v["vin"],
            "plate": v["plate"],
            "series": nss_series,
            "series_name": nss_series,
            "aftersales_series": nss_series,
            "model": v["model"],
            "delivery_date": deliv_dt.isoformat(),
            "created_at": deliv_dt.isoformat(),
            "due_date": due_dt.isoformat(),
            "store_code": v["store_code"],
            "store_name": v["store_name"],
            "region": v["region"],
            "data_type": "客户",
        })
        if due_dt <= today:
            recips = [st_obj["supervisor"]["name"]] + [m["name"] for m in st_obj["managers"][:1]]
            sent_log_entries.append({
                "vin": v["vin"],
                "due_date": due_dt.isoformat(),
                "sent_at": f"{due_dt.isoformat()}T09:00:{(ni % 59):02d}+08:00",
                "status": "sent",
                "store_code": v["store_code"],
                "store_name": v["store_name"],
                "region": v["region"],
                "recipients": recips,
                "message_id": f"om_demo_nss_{ni:05d}",
            })
        if ni < 1120 and due_dt <= today:
            participating_vins.append(v["vin"])
            # Realistic high-NPS distribution (mostly 9-10, some 7-8, few 0-6 -> avg ~8.7)
            score = rng.choices([10, 9, 8, 7, 6, 5, 4], weights=[44, 28, 13, 7, 4, 2, 2], k=1)[0]
            nps_scores[v["vin"]] = score

    (nss_dir / "vehicles.json").write_text(
        json.dumps({"imported_at": now_str, "source_file": f"云驰客户车辆关系_{today.isoformat()}.xlsx", "count": len(nss_vehicles), "vehicles": nss_vehicles}, ensure_ascii=False),
        encoding="utf-8",
    )
    (nss_dir / "sent_log.json").write_text(json.dumps({"updated_at": now_str, "entries": sent_log_entries}, ensure_ascii=False), encoding="utf-8")
    (nss_dir / "survey_participation.json").write_text(
        json.dumps({
            "ok": True,
            "synced_at": now_str,
            "last_attempt_at": now_str,
            "last_error": "",
            "source": {"mode": "oem_demo"},
            "participating_vins": participating_vins,
            "participating_vin_count": len(participating_vins),
            "aftersales_nps_scores": nps_scores,
            "aftersales_nps_scored_count": len(nps_scores),
            "diagnostics": {
                "table_row_count": len(participating_vins),
                "empty_vin_count": 0,
                "unique_vin_count": len(participating_vins),
                "duplicate_vin_count": 0,
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    # 4 weekly report Excels + briefs
    for w_idx in range(4):
        monday = date(2026, 12, 28) - timedelta(weeks=w_idx + 1)
        wb_n = openpyxl.Workbook()
        ws_n = wb_n.active
        ws_n.title = "汇总"
        ws_n.append(["大区", "提醒台数", "已填写台数", "填写率", "售后NPS均分"])
        for reg in regions:
            rem_n = rng.randint(42, 78)
            fil_n = int(rem_n * rng.uniform(0.74, 0.89))
            ws_n.append([reg, rem_n, fil_n, f"{fil_n / rem_n * 100:.1f}%", f"{rng.uniform(8.4, 9.3):.2f}"])
        wb_n.create_sheet("提醒明细").append(["VIN", "大区", "门店名称", "提醒日期", "用户是否参与调研", "用户打分（售后 NPS）"])
        wb_n.save(nss_wr_dir / f"{monday.isoformat()}_weekly.xlsx")
        (nss_wr_dir / f"{monday.isoformat()}_brief.txt").write_text(
            f"云驰汽车 NSS 90天满意度周报（{monday.isoformat()} ~ {(monday + timedelta(days=6)).isoformat()}）\n"
            f"本周提醒去重台数：342 台｜已填写：286 台｜填写率：83.6%｜售后 NPS 均分：8.84\n",
            encoding="utf-8",
        )
    print(f"[seed] nss: {len(nss_vehicles)} vehicles, {len(nps_scores)} NPS scores, 4 weekly reports")

    # =========================================================================
    # STEP I: Seed services/lanclaw (5,200+ notify/todo logs over 30 days)
    # =========================================================================
    import lanclaw.db as ldb

    lanclaw_dir = REPO_ROOT / "services" / "lanclaw" / "data"
    lanclaw_dir.mkdir(parents=True, exist_ok=True)
    lanclaw_db_path = lanclaw_dir / "lanclaw.sqlite3"
    if lanclaw_db_path.exists():
        lanclaw_db_path.unlink()
    lconn = ldb.connect(lanclaw_db_path)

    sys_defs = [
        ("accident", "事故车提醒", "事故车在修超期分级提醒", "rule_acc_overdue"),
        ("vip", "VIP 保养提醒", "VIP 客户保养招揽闭环卡片", "rule_vip_maint"),
        ("nss", "NSS 问卷提醒", "交付 89 天满意度前置提醒", "rule_nss_day89"),
        ("report", "区域报表", "区域售后指标日报与豁免通知", "rule_report_daily"),
        ("cleaner", "企业微信管理", "客户群超时评分周报与覆盖提醒", "rule_wecom_score"),
        ("contacts", "兰芯联络人", "门店主数据变更与退网交接待办", "rule_contacts_sync"),
        ("groups", "门店与用户分群", "新增客户群归属确认待办", "rule_groups_assign"),
    ]
    log_rows = []
    for li in range(5280):
        days_ago = li % 30
        dt = datetime(2026, 12, 31, 9 + (li % 9), (li * 7) % 60, (li * 13) % 60) - timedelta(days=days_ago)
        sid, sname, scene, rid = sys_defs[li % len(sys_defs)]
        st = active_stores[li % len(active_stores)]
        is_todo = (li % 4 == 0)
        channel = "todo" if is_todo else "notify"
        sub_type = ("todo_complete" if li % 8 == 0 else "todo_create") if is_todo else ("interactive" if li % 3 else "text")
        status = "completed" if sub_type == "todo_complete" else ("sent" if li % 37 != 0 else "skipped")
        rec_is_sup = (li % 3 == 0)
        rec_obj = st["supervisor"] if rec_is_sup else (st["managers"][0] if st["managers"] else st["supervisor"])
        log_rows.append((
            f"evt_demo_{li:06d}",
            dt.strftime("%Y-%m-%d %H:%M:%S"),
            dt.strftime("%Y-%m-%d"),
            sid, sname, scene, rid, channel, sub_type,
            rec_obj["open_id"], rec_obj["name"],
            "supervisor" if rec_is_sup else "store",
            st["region"], st["code"], st["name"],
            f"BIZ{dt.strftime('%Y%m%d')}{li:05d}",
            f"【{sname}】{st['name']} {scene}",
            f"{st['name']}（{st['region']}）有一项{scene}事项待确认跟进，请在工作台及时闭环。",
            status, "", f"om_demo_{li:06d}" if not is_todo else f"task_demo_{li:06d}",
        ))

    with lconn:
        lconn.executemany(
            """INSERT INTO notify_logs(
                event_uid, created_at, log_date, system_id, system_name, scene, rule_id, channel, sub_type,
                recipient_key, recipient_name, recipient_role, region, store_code, store_name, biz_key,
                title, content_preview, status, error_message, remote_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            log_rows,
        )
        for sid, sname, scene, rid in sys_defs:
            lconn.execute(
                "INSERT OR REPLACE INTO system_rules_registry(system_id, system_name, manage_path, rules_json, updated_at, updated_by) VALUES (?,?,?,?,?,?)",
                (sid, sname, "/notifications", json.dumps([{"id": rid, "name": scene, "enabled": True}], ensure_ascii=False), now_str, "林致远"),
            )
            lconn.execute(
                "INSERT INTO rule_audit_logs(created_at, system_id, system_name, actor, action, rule_id, rule_name, summary) VALUES (?,?,?,?,?,?,?,?)",
                (now_str, sid, sname, "林致远", "sync", rid, scene, f"初始化 {sname} 示范通知规则"),
            )
    lconn.close()
    vacuum_sqlite(lanclaw_db_path)
    print(f"[seed] lanclaw: {len(log_rows)} notification & todo logs")

    # =========================================================================
    # STEP J: Seed services/hub (hub.sqlite3) & services/mcp (mcp_audit.jsonl)
    # =========================================================================
    import hub_store

    hub_db_path = REPO_ROOT / "services" / "hub" / "data" / "hub.sqlite3"
    if hub_db_path.exists():
        hub_db_path.unlink()
    hconn = hub_store.connect(hub_db_path)
    with hconn:
        anns = [
            (
                "欢迎体验「兰芯智能保客」OEM 开源样板系统（兰芯云朵出品）",
                "<p>本环境预置虚拟新能源车企<strong>云驰汽车（YunChi Auto）</strong>全国 6 大战区、210 家一/二网门店、18,000 台合成车辆与连续 30 天保客运营样板数据。</p>"
                "<p>点击页面右上角<strong>身份菜单</strong>可随时在超级管理员、只读管理员、华东区督导、上海浦东旗舰中心与普通员工 5 级角色间一键切换，实时体验跨系统同权与行级数据隔离。</p>",
                "all", "[]", 1, 0, 0, "[]", "林致远", "published", "2026-12-31 09:00:00", "2026-12-31 09:00:00",
            ),
            (
                "兰芯保客 MCP 服务已就绪：支持 39 项 OAuth 2.0 个人同权 AI 工具",
                "<p>点击门户中「兰芯保客 MCP」卡片进入接入指南，即可一键签发 5 级演示角色令牌，在 Claude / Cursor 或命令行中验证网页端与 AI 智能体完全一致的实时权限控制。</p>",
                "all", "[]", 1, 0, 0, "[]", "林致远", "published", "2026-12-29 14:30:00", "2026-12-29 14:30:00",
            ),
            (
                "2026 年冬季保客关怀与事故车 10 天完工率冲刺通知",
                "<p>请各战区督导与门店服务经理重点关注在修超过 7 天的事故车工单及 S/A 级 VIP 冬季保养招揽闭环，所有提醒与待办均通过 LanClaw 云爪通知中心统一跟踪。</p>",
                "all", "[]", 0, 0, 0, "[]", "苏清河", "published", "2026-12-26 10:00:00", "2026-12-26 10:00:00",
            ),
        ]
        hconn.executemany(
            """INSERT INTO announcements(
                title, content_html, target_type, target_values_json, is_pinned, require_popup,
                push_feishu, attachments_json, author_name, status, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            anns,
        )
        reqs = [
            ("zhaoyutong", "赵语桐", "user", json.dumps(["groups", "lanclaw"]), "因季度保客复盘工作需要，申请查看门店分群与通知统计看板。", "pending", "", "", "2026-12-30 16:20:00", ""),
            ("zhoumingzhe", "周明哲", "supervisor", json.dumps(["report", "vip", "nss", "accident"]), "华东区督导日常巡店与豁免审核权限确认。", "approved", "林致远", "已核准华东区督导权限", "2026-12-20 11:05:00", "2026-12-20 11:30:00"),
        ]
        hconn.executemany(
            """INSERT INTO access_requests(
                applicant_username, applicant_name, applicant_role, requested_apps_json, reason,
                status, reviewer_name, review_note, created_at, reviewed_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            reqs,
        )
    hconn.close()
    vacuum_sqlite(hub_db_path)

    # MCP structured JSONL audit log (320 records)
    mcp_data_dir = REPO_ROOT / "services" / "mcp" / "data"
    mcp_data_dir.mkdir(parents=True, exist_ok=True)
    mcp_audit_path = mcp_data_dir / "mcp_audit.jsonl"
    mcp_actors = [
        ("linzhiyuan", "admin", ["list_stores", "report_summary", "report_detail", "accident_orders", "vip_tasks", "admin_publish_announcement"]),
        ("suqinghe", "readonly_admin", ["list_stores", "report_summary", "nss_status", "wecom_store_scores"]),
        ("zhoumingzhe", "supervisor", ["list_stores", "report_summary", "accident_orders", "vip_customers", "nss_weekly_reports"]),
        ("chensiyuan", "store", ["get_store", "report_summary", "accident_orders", "vip_customers"]),
        ("zhaoyutong", "user", ["whoami", "list_stores", "report_summary", "report_detail", "admin_publish_announcement"]),
    ]
    audit_lines = []
    for mi in range(320):
        actor, role, tools = mcp_actors[mi % len(mcp_actors)]
        tool = tools[mi % len(tools)]
        denied = (role == "user" and tool in ("report_detail", "admin_publish_announcement"))
        dt = datetime(2026, 12, 31, 11, 0, tzinfo=BEIJING_TZ) - timedelta(minutes=mi * 47)
        audit_lines.append(json.dumps({
            "ts": dt.isoformat(timespec="seconds"),
            "event": "tool_call",
            "account": actor,
            "role": role,
            "tool": tool,
            "store_scope": ["YC-SH01"] if role == "store" else [],
            "protocol_ok": not denied,
            "business_ok": not denied,
            "error": "forbidden_role" if denied else "",
            "duration_ms": rng.randint(12, 95),
        }, ensure_ascii=False))
    mcp_audit_path.write_text("\n".join(audit_lines) + "\n", encoding="utf-8")
    os.chmod(mcp_audit_path, 0o600)

    # =========================================================================
    # STEP K: Seed maps/store-map (210 stores) & maps/top30-heatmap (18,000 owners across 30 cities)
    # =========================================================================
    map_stores = []
    for st in active_stores:
        map_stores.append({
            "id": f"first:{st['code']}",
            "recordId": f"rec_demo_{st['code']}",
            "code": st["code"],
            "network": "一网",
            "name": st["name"],
            "originalName": st["name"],
            "fullName": st["full_name"],
            "region": st["region"],
            "province": st["province"],
            "city": st["city"],
            "district": st["district"],
            "address": st["address"],
            "storeType": st["store_type"],
            "functionType": st["store_func"],
            "level": "旗舰店" if st["is_direct"] else "一网中心",
            "rating": st["rating"],
            "status": "营业中",
            "lng": st["lng"],
            "lat": st["lat"],
        })
    map_stores.extend(second_tier_stores)
    store_map_json = REPO_ROOT / "maps" / "store-map" / "assets" / "stores.json"
    store_map_json.parent.mkdir(parents=True, exist_ok=True)
    store_map_json.write_text(
        json.dumps({
            "source": f"{oem_brand}全国售后服务网络目录（{today.isoformat()}）",
            "coordinateNote": "点位按城市及区县中心渲染",
            "counts": {
                "firstNetwork": len(active_stores),
                "secondNetwork": len(second_tier_stores),
                "total": len(map_stores),
            },
            "meta": {
                "brand": oem_brand,
                "vendor": "兰芯云朵 · LAN Cloud AI",
                "source_time": now_str,
                "generated_at": now_iso,
                "total": len(map_stores),
                "first_tier": len(active_stores),
                "second_tier": len(second_tier_stores),
            },
            "stores": map_stores,
            "anomalies": [],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # Build top30-heatmap/data/app_data.json aligned with the 30 city geojsons & 18,000 owners
    user_data_by_city: dict[str, dict[str, int]] = {}
    store_data_by_city: dict[str, list[dict[str, Any]]] = defaultdict(list)
    city_owner_counts: Counter[str] = Counter(o["city_short"] for o in owners)

    for city, dists in top30_districts.items():
        city_total = max(180, city_owner_counts.get(city, 350))
        d_weights = [max(5, 30 - i * 2 + rng.randint(0, 12)) for i in range(len(dists))]
        w_sum = sum(d_weights)
        dmap: dict[str, int] = {}
        assigned = 0
        for i, (dname, _, _) in enumerate(dists):
            cnt = max(4, round(city_total * d_weights[i] / w_sum)) if i < len(dists) - 1 else max(4, city_total - assigned)
            dmap[dname] = cnt
            assigned += cnt
        user_data_by_city[city] = dmap

    for st in active_stores:
        store_data_by_city[st["city_short"]].append({
            "name": st["name"],
            "code": st["code"],
            "district": st["district"],
            "lng": st["lng"],
            "lat": st["lat"],
            "type": st["store_type"],
        })

    provinces_map: dict[str, list[str]] = defaultdict(list)
    for _, prov, city, *_ in city_rows:
        prov_short = prov.replace("维吾尔自治区", "").replace("省", "").replace("市", "")
        if city not in provinces_map[prov_short]:
            provinces_map[prov_short].append(city)

    heatmap_json = REPO_ROOT / "maps" / "top30-heatmap" / "data" / "app_data.json"
    heatmap_json.parent.mkdir(parents=True, exist_ok=True)
    city_list = [{"province": prov_k, "cities": c_list} for prov_k, c_list in provinces_map.items()]
    heatmap_json.write_text(
        json.dumps({
            "meta": {"brand": oem_brand, "vendor": "兰芯云朵 · LAN Cloud AI", "updated_at": now_str, "total_owners": len(owners)},
            "cityList": city_list,
            "provinces": dict(provinces_map),
            "cities": sorted(top30_districts.keys()),
            "userData": user_data_by_city,
            "storeData": dict(store_data_by_city),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    elapsed = time.time() - t0
    print(f"[seed] ALL DONE in {elapsed:.2f}s! 210 map stores, 30-city heatmap, 18,000 vehicles, 16,500 owners.")


def needs_seed() -> bool:
    required = [
        REPO_ROOT / "services" / "contacts" / "data" / "contacts.sqlite3",
        REPO_ROOT / "services" / "groups" / "data" / "groups.sqlite3",
        REPO_ROOT / "services" / "dms-sync" / "data" / "reportdb.sqlite3",
        REPO_ROOT / "services" / "lanclaw" / "data" / "lanclaw.sqlite3",
        REPO_ROOT / "services" / "hub" / "data" / "hub.sqlite3",
        REPO_ROOT / "apps" / "wecom" / "timeout.db",
        REPO_ROOT / "maps" / "store-map" / "assets" / "stores.json",
        REPO_ROOT / "maps" / "top30-heatmap" / "data" / "app_data.json",
    ]
    return any(not p.is_file() for p in required)


def main() -> None:
    parser = argparse.ArgumentParser(description="兰芯智能保客 OEM 样板数据生成器")
    parser.add_argument("--seed", type=int, default=2026, help="确定性随机种子（默认 2026）")
    parser.add_argument("--if-missing", action="store_true", help="仅在演示数据缺失时生成")
    args = parser.parse_args()
    if args.if_missing and not needs_seed():
        print("[seed] Demo data already present; skipping.")
        return
    build_all(seed=args.seed)


if __name__ == "__main__":
    main()
