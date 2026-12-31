"""中国行政区划离线地理匹配与标准化模块（零外部 CDN、全离线）。

数据来源：`lanxin_contacts/data/china_divisions.json`（基于国家统计局 / GB/T 2260 标准行政区划，
涵盖全国 34 个省级行政区、394 个地市/直辖市/省直辖县级行政区、3452 个区县及直筒子市镇街，
并包含主要国家级新区如天府新区、两江新区等）。

对外核心 API（供 ops.py / web.py / sync_job.py 共同复用）：
- ``load_divisions() -> dict[str, dict[str, list[str]]]``
- ``GeoMatchResult(province, city, district, matched, warnings)``
- ``normalize_pcd(province="", city="", district="", *, allow_partial=False) -> GeoMatchResult``
- ``search_divisions(query, *, limit=20) -> list[dict[str, str]]``
- ``is_valid_pcd(province, city, district) -> bool``
"""

from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_DATA_FILE = Path(__file__).resolve().parent / "data" / "china_divisions.json"

MUNICIPALITIES = frozenset({"北京市", "天津市", "上海市", "重庆市"})
SARS = frozenset({"香港特别行政区", "澳门特别行政区"})
_MUNICIPALITY_CITY_PLACEHOLDERS = frozenset({"", "市辖区", "县", "直辖市", "城区", "郊县"})
_DIRECT_COUNTY_PLACEHOLDERS = frozenset({
    "省直辖县级行政区划",
    "自治区直辖县级行政区划",
    "省直辖行政单位",
    "自治区直辖行政单位",
})

_PROVINCE_ALIASES: dict[str, str] = {
    "北京": "北京市",
    "天津": "天津市",
    "上海": "上海市",
    "重庆": "重庆市",
    "河北": "河北省",
    "山西": "山西省",
    "辽宁": "辽宁省",
    "吉林": "吉林省",
    "黑龙江": "黑龙江省",
    "江苏": "江苏省",
    "浙江": "浙江省",
    "安徽": "安徽省",
    "福建": "福建省",
    "江西": "江西省",
    "山东": "山东省",
    "河南": "河南省",
    "湖北": "湖北省",
    "湖南": "湖南省",
    "广东": "广东省",
    "海南": "海南省",
    "四川": "四川省",
    "贵州": "贵州省",
    "云南": "云南省",
    "陕西": "陕西省",
    "甘肃": "甘肃省",
    "青海": "青海省",
    "台湾": "台湾省",
    "内蒙古": "内蒙古自治区",
    "内蒙": "内蒙古自治区",
    "内蒙古省": "内蒙古自治区",
    "内蒙省": "内蒙古自治区",
    "广西": "广西壮族自治区",
    "广西壮族": "广西壮族自治区",
    "广西省": "广西壮族自治区",
    "西藏": "西藏自治区",
    "西藏省": "西藏自治区",
    "宁夏": "宁夏回族自治区",
    "宁夏回族": "宁夏回族自治区",
    "宁夏省": "宁夏回族自治区",
    "新疆": "新疆维吾尔自治区",
    "新疆维吾尔": "新疆维吾尔自治区",
    "新疆省": "新疆维吾尔自治区",
    "香港": "香港特别行政区",
    "香港特别行政": "香港特别行政区",
    "澳门": "澳门特别行政区",
    "澳门特别行政": "澳门特别行政区",
}

_CITY_HISTORICAL_ALIASES: dict[tuple[str, str], str] = {
    ("湖北省", "襄樊市"): "襄阳市",
    ("湖北省", "襄樊"): "襄阳市",
    ("山东省", "莱芜市"): "济南市",
    ("安徽省", "巢湖市"): "合肥市",
    ("云南省", "思茅市"): "普洱市",
    ("江苏省", "淮阴市"): "淮安市",
    ("贵州省", "毕节地区"): "毕节市",
    ("贵州省", "铜仁地区"): "铜仁市",
    ("青海省", "海东地区"): "海东市",
    ("新疆维吾尔自治区", "哈密地区"): "哈密市",
    ("新疆维吾尔自治区", "吐鲁番地区"): "吐鲁番市",
    ("西藏自治区", "日喀则地区"): "日喀则市",
    ("西藏自治区", "昌都地区"): "昌都市",
    ("西藏自治区", "林芝地区"): "林芝市",
    ("西藏自治区", "山南地区"): "山南市",
    ("西藏自治区", "那曲地区"): "那曲市",
}

# 旧行政区划 / 合并撤区别名：(省, 市, 旧区名) -> 现行标准区县名
_DISTRICT_HISTORICAL_ALIASES: dict[tuple[str, str, str], str] = {
    ("河北省", "保定市", "北区"): "莲池区",
    ("河北省", "保定市", "北市区"): "莲池区",
    ("河北省", "保定市", "南市区"): "莲池区",
    ("河北省", "保定市", "新市区"): "竞秀区",
    ("北京市", "北京市", "崇文区"): "东城区",
    ("北京市", "北京市", "宣武区"): "西城区",
    ("上海市", "上海市", "闸北区"): "静安区",
    ("上海市", "上海市", "卢湾区"): "黄浦区",
    ("上海市", "上海市", "南汇区"): "浦东新区",
    ("江苏省", "无锡市", "崇安区"): "梁溪区",
    ("江苏省", "无锡市", "南长区"): "梁溪区",
    ("江苏省", "无锡市", "北塘区"): "梁溪区",
    ("江苏省", "苏州市", "沧浪区"): "姑苏区",
    ("江苏省", "苏州市", "平江区"): "姑苏区",
    ("江苏省", "苏州市", "金阊区"): "姑苏区",
    ("江苏省", "南京市", "白下区"): "秦淮区",
    ("江苏省", "南京市", "下关区"): "鼓楼区",
    ("浙江省", "杭州市", "江干区"): "上城区",
    ("浙江省", "杭州市", "下城区"): "拱墅区",
    ("广东省", "广州市", "萝岗区"): "黄埔区",
    ("山东省", "青岛市", "四方区"): "市北区",
    ("山东省", "青岛市", "西海岸新区"): "黄岛区",
    ("江西省", "上饶市", "上饶县"): "广信区",
    ("山西省", "大同市", "大同县"): "云州区",
    ("陕西省", "榆林市", "横山县"): "横山区",
    ("陕西省", "西安市", "户县"): "鄠邑区",
    ("四川省", "成都市", "郫县"): "郫都区",
    ("四川省", "成都市", "双流县"): "双流区",
    ("四川省", "成都市", "新津县"): "新津区",
    ("重庆市", "重庆市", "开县"): "开州区",
    ("重庆市", "重庆市", "武隆县"): "武隆区",
    ("重庆市", "重庆市", "梁平县"): "梁平区",
    ("重庆市", "重庆市", "潼南县"): "潼南区",
    ("重庆市", "重庆市", "荣昌县"): "荣昌区",
    ("重庆市", "重庆市", "铜梁县"): "铜梁区",
    ("重庆市", "重庆市", "璧山县"): "璧山区",
    ("福建省", "厦门市", "鼓浪屿区"): "思明区",
    ("福建省", "厦门市", "开元区"): "思明区",
    ("福建省", "厦门市", "杏林区"): "集美区",
}

_ETHNIC_FRAG = (
    r"(?:蒙古|回|藏|维吾尔|苗|彝|壮|布依|朝鲜|满|侗|瑶|白|土家|哈尼|哈萨克|傣|黎|傈僳|佤|畲|"
    r"高山|拉祜|水|东乡|纳西|景颇|柯尔克孜|土|达斡尔|仫佬|羌|布朗|撒拉|毛南|仡佬|锡伯|阿昌|普米|"
    r"塔吉克|怒|乌孜别克|俄罗斯|鄂温克|德昂|保安|裕固|京|塔塔尔|独龙|鄂伦春|赫哲|门巴|珞巴|基诺|各)族?"
)
_ETHNIC_AUTONOMOUS_RE = re.compile(rf"({_ETHNIC_FRAG})+(?:自治州|自治县|自治旗|区)$")
_CITY_SUFFIX_RE = re.compile(r"(?:自治州|自治县|地区|林区|市|盟|县)$")
_DIST_SUFFIX_RE = re.compile(r"(?:自治县|自治旗|林区|特区|新区|街道|群岛|市|区|县|旗|镇|乡)$")


@dataclass
class GeoMatchResult:
    """省市区地理匹配结果。"""

    province: str
    city: str
    district: str
    matched: bool
    warnings: list[str] = field(default_factory=list)


def _clean(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    text = re.sub(r"\s+", "", str(value))
    return text.replace("(", "（").replace(")", "）")


@functools.lru_cache(maxsize=1)
def load_divisions() -> dict[str, dict[str, list[str]]]:
    """加载中国行政区划标准树 ``{province: {city: [district, ...]}}``。"""
    raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    return raw


def _city_stems(name: str) -> set[str]:
    stems = {name}
    m = _ETHNIC_AUTONOMOUS_RE.search(name)
    if m and m.start() >= 2:
        base = name[: m.start()]
        stems.add(base)
        if name.endswith("自治州"):
            stems.add(base + "州")
            stems.add(base + "自治州")
        elif name.endswith("自治县"):
            stems.add(base + "县")
    if name.endswith("族自治州") and len(name) >= 6:
        stem_no_zu = name[:-4]
        stems.add(stem_no_zu)
        stems.add(stem_no_zu + "州")
    stripped = _CITY_SUFFIX_RE.sub("", name)
    if len(stripped) >= 2:
        stems.add(stripped)
    return stems


def _district_stems(name: str) -> set[str]:
    stems = {name}
    # 澳门等带括号备注：嘉模堂区（氹仔） -> 嘉模堂区 / 氹仔
    if "（" in name and name.endswith("）"):
        head, tail = name.split("（", 1)
        tail = tail[:-1]
        if len(head) >= 2:
            stems.add(head)
            head_s = _DIST_SUFFIX_RE.sub("", head)
            if len(head_s) >= 2:
                stems.add(head_s)
        if len(tail) >= 2:
            stems.add(tail)
    m = _ETHNIC_AUTONOMOUS_RE.search(name)
    if m and m.start() >= 2:
        base = name[: m.start()]
        stems.add(base)
        if name.endswith("自治旗"):
            stems.add(base + "旗")
            stems.add(base + "族旗")
            stems.add(base + "族自治旗")
        elif name.endswith("自治县"):
            stems.add(base + "县")
        elif name.endswith("区"):
            stems.add(base + "区")
    # 如 鄂温克族自治旗 -> 鄂温克 / 鄂温克旗 / 鄂温克族
    for suf, short_suf in (("族自治旗", "旗"), ("族自治县", "县"), ("自治旗", "旗")):
        if name.endswith(suf) and len(name) - len(suf) >= 2:
            base = name[: -len(suf)]
            stems.add(base)
            stems.add(base + short_suf)
    if name.endswith("新区") and len(name) >= 4:
        stems.add(name[:-2])
        stems.add(name[:-2] + "区")
    stripped = _DIST_SUFFIX_RE.sub("", name)
    if len(stripped) >= 2:
        stems.add(stripped)
    return stems


@functools.lru_cache(maxsize=1)
def _build_indexes() -> dict[str, Any]:
    divs = load_divisions()

    # province -> stem -> set[canonical_city]
    city_stem_by_prov: dict[str, dict[str, set[str]]] = {}
    # global city stem -> set[(prov, city)]
    global_city_stem: dict[str, set[tuple[str, str]]] = {}
    # (prov, city) -> stem -> set[canonical_district]
    dist_stem_by_city: dict[tuple[str, str], dict[str, set[str]]] = {}
    # prov -> stem -> set[(city, district)]
    dist_stem_by_prov: dict[str, dict[str, set[tuple[str, str]]]] = {}
    # global district exact/stem -> set[(prov, city, district)]
    global_dist_exact: dict[str, set[tuple[str, str, str]]] = {}
    # flat search rows
    search_rows: list[tuple[str, str, str, str]] = []

    for prov, cities in divs.items():
        c_map: dict[str, set[str]] = {}
        p_d_map: dict[str, set[tuple[str, str]]] = {}
        for city, districts in cities.items():
            for st in _city_stems(city):
                c_map.setdefault(st, set()).add(city)
                global_city_stem.setdefault(st, set()).add((prov, city))
            d_map: dict[str, set[str]] = {}
            for dist in districts:
                global_dist_exact.setdefault(dist, set()).add((prov, city, dist))
                for st in _district_stems(dist):
                    d_map.setdefault(st, set()).add(dist)
                    p_d_map.setdefault(st, set()).add((city, dist))
                p_short = re.sub(r"(?:特别行政区|维吾尔自治区|回族自治区|壮族自治区|自治区|省|市)$", "", prov)
                c_short = re.sub(r"(?:自治州|地区|市|盟)$", "", city)
                hay = f"{prov}{city}{dist} {p_short}{c_short}{dist} {p_short}{dist} {c_short}{dist}"
                search_rows.append((prov, city, dist, hay))
            dist_stem_by_city[(prov, city)] = d_map
        city_stem_by_prov[prov] = c_map
        dist_stem_by_prov[prov] = p_d_map

    return {
        "city_stem_by_prov": city_stem_by_prov,
        "global_city_stem": global_city_stem,
        "dist_stem_by_city": dist_stem_by_city,
        "dist_stem_by_prov": dist_stem_by_prov,
        "global_dist_exact": global_dist_exact,
        "search_rows": search_rows,
    }


def _strip_parens(text: str) -> str:
    return re.sub(r"（[^（）]*）", "", text).strip()


def _match_province(raw_p: str) -> str | None:
    if not raw_p:
        return None
    divs = load_divisions()
    if raw_p in divs:
        return raw_p
    hit = _PROVINCE_ALIASES.get(raw_p)
    if hit:
        return hit
    stripped = _strip_parens(raw_p)
    if stripped and stripped != raw_p:
        if stripped in divs:
            return stripped
        return _PROVINCE_ALIASES.get(stripped)
    return None


def _match_city_in_province(prov: str, raw_c: str) -> tuple[str | None, str]:
    """在指定省下匹配城市，返回 (canonical_city, warning_if_historical)。"""
    divs = load_divisions()
    cities = divs[prov]
    if raw_c in cities:
        return raw_c, ""
    hist = _CITY_HISTORICAL_ALIASES.get((prov, raw_c))
    if hist and hist in cities:
        return hist, f"已将旧称城市「{raw_c}」规范为「{hist}」"
    candidates_in = [raw_c]
    no_paren = _strip_parens(raw_c)
    if no_paren and no_paren != raw_c:
        candidates_in.append(no_paren)
    idx = _build_indexes()
    for candidate in candidates_in:
        if candidate in cities:
            return candidate, ""
        hist2 = _CITY_HISTORICAL_ALIASES.get((prov, candidate))
        if hist2 and hist2 in cities:
            return hist2, f"已将旧称城市「{raw_c}」规范为「{hist2}」"
        cands = idx["city_stem_by_prov"][prov].get(candidate)
        if cands and len(cands) == 1:
            return next(iter(cands)), ""
        for st in _city_stems(candidate):
            if st == candidate:
                continue
            cands2 = idx["city_stem_by_prov"][prov].get(st)
            if cands2 and len(cands2) == 1:
                return next(iter(cands2)), ""
    return None, ""


def _match_district_in_city(prov: str, city: str, raw_d: str) -> tuple[str | None, str]:
    """在指定省/市下匹配区县，返回 (canonical_district, warning_if_historical)。"""
    divs = load_divisions()
    districts = divs[prov][city]
    if raw_d in districts:
        return raw_d, ""
    hist = _DISTRICT_HISTORICAL_ALIASES.get((prov, city, raw_d))
    if hist and hist in districts:
        return hist, f"已将旧称/别称区县「{raw_d}」规范为「{hist}」"
    idx = _build_indexes()
    d_map = idx["dist_stem_by_city"][(prov, city)]
    candidates_in = [raw_d]
    no_paren = _strip_parens(raw_d)
    if no_paren and no_paren != raw_d:
        candidates_in.append(no_paren)
    for candidate in candidates_in:
        if candidate in districts:
            return candidate, ""
        cands = d_map.get(candidate)
        if cands and len(cands) == 1:
            return next(iter(cands)), ""
        if not candidate.endswith(("省", "盟", "州")):
            for st in _district_stems(candidate):
                if st == candidate:
                    continue
                cands2 = d_map.get(st)
                if cands2 and len(cands2) == 1:
                    canon = next(iter(cands2))
                    if _compatible_district_variant(candidate, canon):
                        return canon, ""
    return None, ""


def _compatible_district_variant(raw_d: str, canon: str) -> bool:
    if canon.startswith(raw_d):
        return True
    # 如 管城区 -> 管城回族区、浦东区 -> 浦东新区、鄂温克旗 -> 鄂温克族自治旗
    for raw_suf, canon_sufs in (
        ("区", ("区", "新区", "林区", "特区")),
        ("县", ("县", "自治县")),
        ("旗", ("旗", "自治旗")),
        ("市", ("市",)),
        ("镇", ("镇",)),
        ("街道", ("街道",)),
    ):
        if raw_d.endswith(raw_suf) and any(canon.endswith(s) for s in canon_sufs):
            return True
    return False


def _find_city_elsewhere(raw_c: str, exclude_prov: str = "") -> list[tuple[str, str]]:
    idx = _build_indexes()
    hits = set(idx["global_city_stem"].get(raw_c, set()))
    if not hits:
        for st in _city_stems(raw_c):
            hits.update(idx["global_city_stem"].get(st, set()))
    return sorted((p, c) for p, c in hits if p != exclude_prov)


def _find_district_in_province(prov: str, raw_d: str) -> list[tuple[str, str]]:
    idx = _build_indexes()
    hits = set(idx["dist_stem_by_prov"][prov].get(raw_d, set()))
    if not hits:
        for st in _district_stems(raw_d):
            for c, d in idx["dist_stem_by_prov"][prov].get(st, set()):
                if _compatible_district_variant(raw_d, d):
                    hits.add((c, d))
    return sorted(hits)


def normalize_pcd(
    province: str = "",
    city: str = "",
    district: str = "",
    *,
    allow_partial: bool = False,
) -> GeoMatchResult:
    """规范化并校验中国省/市/区三级行政区划。

    行为规则：
    1. 全部留空时返回 ``GeoMatchResult("", "", "", matched=False, warnings=[])``。
    2. 自动规范省份简称（如 ``湖北`` -> ``湖北省``、``新疆`` -> ``新疆维吾尔自治区``）、
       直辖市写法（如 ``北京`` / ``朝阳区`` -> ``北京市`` / ``北京市`` / ``朝阳区``）、
       省直辖县级行政区（如 ``湖北省`` / ``省直辖县级行政区划`` / ``仙桃市`` -> ``湖北省`` / ``仙桃市`` / ``仙桃市``）、
       区县省略后缀（如 ``武汉`` -> ``武汉市``、``江夏`` -> ``江夏区``）及部分历史撤并旧区名。
    3. 严格校验行政归属一致性（市必须属于省，区必须属于市）；不匹配时返回 ``matched=False`` 及明确错误提示。
    4. 默认 ``allow_partial=False`` 要求三级完整；传入 ``allow_partial=True`` 时允许仅填省或省+市。
    """
    raw_p = _clean(province)
    raw_c = _clean(city)
    raw_d = _clean(district)

    if not raw_p and not raw_c and not raw_d:
        return GeoMatchResult("", "", "", matched=False, warnings=[])

    divs = load_divisions()
    warnings: list[str] = []

    # Step 1: 确定省份（若省略省份，尝试从城市或直辖市名反推）
    canon_p: str | None = None
    if raw_p:
        canon_p = _match_province(raw_p)
        if canon_p is None:
            return GeoMatchResult(raw_p, raw_c, raw_d, matched=False, warnings=[f"未识别的省份：「{raw_p}」"])
    else:
        if raw_c:
            # 若市本身就是直辖市名（如 ("", "北京市", "朝阳区")）
            as_prov = _match_province(raw_c)
            if as_prov in MUNICIPALITIES:
                canon_p = as_prov
            else:
                hits = _find_city_elsewhere(raw_c)
                provs = sorted({p for p, _ in hits})
                if len(provs) == 1:
                    canon_p = provs[0]
                elif len(provs) > 1:
                    return GeoMatchResult(
                        raw_p,
                        raw_c,
                        raw_d,
                        matched=False,
                        warnings=[f"缺少省份，且城市「{raw_c}」在多个省份存在（{'、'.join(provs)}）"],
                    )
                else:
                    return GeoMatchResult(raw_p, raw_c, raw_d, matched=False, warnings=[f"缺少省份且未识别城市「{raw_c}」"])
        elif raw_d:
            idx = _build_indexes()
            exact_hits = sorted(idx["global_dist_exact"].get(raw_d, set()))
            if len(exact_hits) == 1:
                p0, c0, d0 = exact_hits[0]
                return GeoMatchResult(p0, c0, d0, matched=True, warnings=[])
            return GeoMatchResult(raw_p, raw_c, raw_d, matched=False, warnings=["缺少门店省和门店市信息"])

    assert canon_p is not None

    # Step 2: 特殊省级结构预处理（直辖市 / 港澳 / 省直辖县级行政区划占位符）
    work_c = raw_c
    work_d = raw_d

    if canon_p in MUNICIPALITIES:
        short_m = canon_p[:-1]  # e.g. "北京"
        work_c_clean = _strip_parens(work_c)
        muni_city_aliases = _MUNICIPALITY_CITY_PLACEHOLDERS | {
            canon_p,
            short_m,
            f"{short_m}城区",
            f"{short_m}郊县",
            f"{short_m}市辖区",
            f"{canon_p}城区",
            f"{canon_p}郊县",
            f"{canon_p}市辖区",
        }
        if work_c in muni_city_aliases or work_c_clean in muni_city_aliases:
            canon_c: str | None = canon_p
        elif not work_d:
            # 处理 ("北京", "朝阳区", "") 或 ("上海", "浦东", "")
            d_try, d_warn = _match_district_in_city(canon_p, canon_p, work_c)
            if d_try is not None:
                if d_warn:
                    warnings.append(d_warn)
                return GeoMatchResult(canon_p, canon_p, d_try, matched=True, warnings=warnings)
            # 可能是填错其他城市，继续按错误处理
            other = _find_city_elsewhere(work_c, exclude_prov=canon_p)
            if other:
                hint_p = "、".join(sorted({p for p, _ in other}))
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=[f"城市「{raw_c}」不属于「{canon_p}」（应属「{hint_p}」）"],
                )
            return GeoMatchResult(
                canon_p, raw_c, raw_d, matched=False,
                warnings=[f"「{canon_p}」下未找到区县或城市「{raw_c}」"],
            )
        else:
            other = _find_city_elsewhere(work_c, exclude_prov=canon_p)
            if other:
                hint_p = "、".join(sorted({p for p, _ in other}))
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=[f"城市「{raw_c}」不属于「{canon_p}」（应属「{hint_p}」）"],
                )
            return GeoMatchResult(
                canon_p, raw_c, raw_d, matched=False,
                warnings=[f"直辖市「{canon_p}」的城市应为「{canon_p}」，收到「{raw_c}」"],
            )
    elif canon_p in SARS:
        short_s = canon_p[:2]  # 香港 / 澳门
        if work_c in ("", canon_p, short_s, f"{short_s}特别行政", "市辖区"):
            if work_d:
                hits = _find_district_in_province(canon_p, work_d)
                if len(hits) == 1:
                    return GeoMatchResult(canon_p, hits[0][0], hits[0][1], matched=True, warnings=warnings)
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=[f"「{canon_p}」下未找到区「{raw_d}」"],
                )
            if allow_partial:
                return GeoMatchResult(canon_p, "", "", matched=True, warnings=warnings)
            return GeoMatchResult(canon_p, "", "", matched=False, warnings=["缺少门店市/分区与区县信息"])
        canon_c, c_warn = _match_city_in_province(canon_p, work_c)
        if c_warn:
            warnings.append(c_warn)
        if canon_c is None:
            # 可能用户把香港的区（如 中西区）填在了 city 栏
            if not work_d:
                hits = _find_district_in_province(canon_p, work_c)
                if len(hits) == 1:
                    return GeoMatchResult(canon_p, hits[0][0], hits[0][1], matched=True, warnings=warnings)
            return GeoMatchResult(
                canon_p, raw_c, raw_d, matched=False,
                warnings=[f"「{canon_p}」下未找到分区「{raw_c}」"],
            )
    else:
        # 普通省 / 自治区
        if work_c in _DIRECT_COUNTY_PLACEHOLDERS:
            # 如 ("湖北省", "省直辖县级行政区划", "仙桃市") -> 提升 district 为 city
            if work_d:
                work_c, work_d = work_d, work_d
            else:
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=["请指定具体的省直辖县级市或区县（如仙桃市、济源市等）"],
                )

        if work_c:
            canon_c, c_warn = _match_city_in_province(canon_p, work_c)
            if c_warn:
                warnings.append(c_warn)
            if canon_c is None:
                other = _find_city_elsewhere(work_c, exclude_prov=canon_p)
                if other:
                    hint_p = "、".join(sorted({p for p, _ in other}))
                    return GeoMatchResult(
                        canon_p, raw_c, raw_d, matched=False,
                        warnings=[f"城市「{raw_c}」不属于「{canon_p}」（应属「{hint_p}」）"],
                    )
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=[f"「{canon_p}」下未找到城市「{raw_c}」"],
                )
        elif work_d:
            # 缺市但有省和区，尝试在省内唯一反推市
            hits = _find_district_in_province(canon_p, work_d)
            if len(hits) == 1:
                canon_c, canon_d = hits[0]
                return GeoMatchResult(canon_p, canon_c, canon_d, matched=True, warnings=warnings)
            if len(hits) > 1:
                cand_cities = "、".join(sorted({c for c, _ in hits}))
                return GeoMatchResult(
                    canon_p, raw_c, raw_d, matched=False,
                    warnings=[f"「{canon_p}」下多个城市包含「{raw_d}」（{cand_cities}），请明确选择城市"],
                )
            return GeoMatchResult(
                canon_p, raw_c, raw_d, matched=False,
                warnings=[f"「{canon_p}」下未找到区县「{raw_d}」"],
            )
        else:
            if allow_partial:
                return GeoMatchResult(canon_p, "", "", matched=True, warnings=warnings)
            return GeoMatchResult(canon_p, "", "", matched=False, warnings=["缺少门店市和门店区信息"])

    assert canon_c is not None

    # Step 3: 匹配区县
    city_districts = divs[canon_p][canon_c]
    # 省直辖县级行政区（如 仙桃市: ["仙桃市"]）：区县留空或填市辖区时自动补齐为自身
    if len(city_districts) == 1 and city_districts[0] == canon_c:
        if not work_d or work_d in ("市辖区", canon_c, canon_c[:-1]):
            return GeoMatchResult(canon_p, canon_c, canon_c, matched=True, warnings=warnings)

    if not work_d:
        if allow_partial:
            return GeoMatchResult(canon_p, canon_c, "", matched=True, warnings=warnings)
        return GeoMatchResult(canon_p, canon_c, "", matched=False, warnings=["缺少门店区/县信息"])

    canon_d, d_warn = _match_district_in_city(canon_p, canon_c, work_d)
    if canon_d is not None:
        if d_warn:
            warnings.append(d_warn)
        return GeoMatchResult(canon_p, canon_c, canon_d, matched=True, warnings=warnings)

    # 给出更精准的归属错误提示
    in_same_prov = _find_district_in_province(canon_p, work_d)
    if in_same_prov:
        hint_c = "、".join(sorted({c for c, _ in in_same_prov}))
        msg = f"区县「{raw_d}」不属于「{canon_p} / {canon_c}」（应属「{canon_p} / {hint_c}」）"
    else:
        idx = _build_indexes()
        other_hits = sorted(
            (p, c) for p, c, _ in idx["global_dist_exact"].get(work_d, set())
            if (p, c) != (canon_p, canon_c)
        )
        if len(other_hits) == 1:
            op, oc = other_hits[0]
            msg = f"区县「{raw_d}」不属于「{canon_p} / {canon_c}」（应属「{op} / {oc}」）"
        else:
            msg = f"区县「{raw_d}」不属于「{canon_p} / {canon_c}」"
    return GeoMatchResult(canon_p, canon_c, raw_d, matched=False, warnings=[msg])


def is_valid_pcd(province: str, city: str, district: str) -> bool:
    """快捷判断省/市/区是否为有效且一致的中国行政区划组合。"""
    return normalize_pcd(province, city, district).matched


def search_divisions(query: str, *, limit: int = 20) -> list[dict[str, str]]:
    """按关键词搜索省/市/区组合，用于前端智能匹配与辅助检索。"""
    q = _clean(query)
    if not q:
        return []
    tokens = [t for t in re.split(r"[\s/·\-、,，]+", str(query or "").strip()) if t]
    if not tokens:
        tokens = [q]
    idx = _build_indexes()
    exact_matches: list[dict[str, str]] = []
    prefix_matches: list[dict[str, str]] = []
    contains_matches: list[dict[str, str]] = []
    cap = max(1, min(int(limit), 100))

    for prov, city, dist, full in idx["search_rows"]:
        if not all(tok in full for tok in tokens):
            continue
        item = {
            "province": prov,
            "city": city,
            "district": dist,
            "label": f"{prov} / {city} / {dist}" if prov != city else f"{prov} / {dist}",
        }
        if dist == q or city == q or prov == q:
            exact_matches.append(item)
        elif dist.startswith(q) or city.startswith(q) or prov.startswith(q):
            prefix_matches.append(item)
        else:
            contains_matches.append(item)
        if len(exact_matches) + len(prefix_matches) >= cap * 2 and len(contains_matches) >= cap:
            break

    merged = exact_matches + prefix_matches + contains_matches
    return merged[:cap]
