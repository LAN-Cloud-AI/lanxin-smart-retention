"""业务操作层：门店映射人工确认、客户群单条/批量指派、自定义门店分群 CRUD 与实时解析。"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from collections import defaultdict
from typing import Any, Iterable
from urllib.parse import quote

from . import config, db, engine, privacy

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")

OWNER_ROLE_LABEL = {
    "owner_user": "车主兼用车人",
    "owner": "车主",
    "user": "用车人",
}

OWNER_TYPE_LABEL = {
    "personal": "个人单车",
    "multi_car": "复购多车(2-4台)",
    "fleet": "集团大客户(≥5台)",
    "test_drive": "试驾车账号",
    "unlinked": "待交车",
}

STATUS_LABEL = {
    "assigned": "已归属",
    "pending": "待人工分配",
    "non_store": "非门店",
    "mapped": "已映射",
}

_AUDIT_TARGET_STATIC = {
    "full_sync": "全量数据",
    "owners_dms": "车主档案",
    "all-active": "全部在网售后门店",
    "direct-stores": "直营门店",
    "agency-stores": "代理门店",
    "base-person-owners": "车主档案",
    "base-vehicle-files": "车辆档案",
    "base-store-directory": "门店档案",
    "default-delivery": "已交付车辆明细（默认）",
    **{slug: f"{reg}门店" for reg, slug in config.REGION_SLUGS.items()},
    **{slug: fn for fn, slug in config.STORE_FUNC_SLUGS.items()},
}

_FALLBACK_STORE_SYSTEM_ROUTES: tuple[tuple[str, str, str, str, int], ...] = (
    ("groups", "门店总档案", "总档案", "/segments/stores/{code}", 9016),
    ("contacts", "兰芯联络人", "联络人", "/contacts/stores/{code}", 9015),
    ("cleaner", "企业微信管理", "企业微信", "/timeout/stores/{code}", 5001),
    ("report", "区域报表", "区域报表", "/report/stores/{code}", 9013),
    ("nss", "NSS 问卷提醒", "NSS 回访", "/nss/stores/{code}", 9005),
    ("accident", "事故车提醒", "事故车", "/accident/stores/{code}", 9000),
    ("vip", "VIP 保养提醒", "VIP 保养", "/vip/stores/{code}", 9002),
)


def store_profile_url(
    store_code: str | None,
    *,
    system: str = "groups",
    host_header: str = "",
) -> str:
    code = str(store_code or "").strip().upper()
    if not code:
        return ""
    try:
        from lanxin_auth.store_groups import store_profile_url as _shared_store_url

        return _shared_store_url(code, system=system, host_header=host_header)
    except Exception:  # noqa: BLE001
        pass
    route = next((r for r in _FALLBACK_STORE_SYSTEM_ROUTES if r[0] == system), _FALLBACK_STORE_SYSTEM_ROUTES[0])
    _, _, _, gw_tpl, local_port = route
    raw_host = str(host_header or "").split(",")[0].strip()
    host_only = raw_host.split(":")[0].lower()
    quoted = quote(code, safe="")
    if host_only in ("localhost", "127.0.0.1", "testserver") or host_only.startswith("127."):
        return f"http://127.0.0.1:{local_port}/stores/{quoted}"
    return f"{config.public_base_url()}{gw_tpl.format(code=quoted)}"


def build_store_cross_links(
    store_code: str | None,
    *,
    current_system: str = "groups",
    host_header: str = "",
) -> list[dict[str, Any]]:
    code = str(store_code or "").strip().upper()
    if not code:
        return []
    try:
        from lanxin_auth.store_groups import build_store_cross_links as _shared_cross_links

        return _shared_cross_links(code, current_system=current_system, host_header=host_header)
    except Exception:  # noqa: BLE001
        pass
    return [
        {
            "id": sys_id,
            "label": label,
            "short_label": short_label,
            "url": store_profile_url(code, system=sys_id, host_header=host_header),
            "active": sys_id == current_system,
        }
        for sys_id, label, short_label, _, _ in _FALLBACK_STORE_SYSTEM_ROUTES
    ]

_AUDIT_GROUP_NAME_RE = re.compile(r"客户群「([^」]+)」")
_AUDIT_SEG_NAME_RE = re.compile(r"门店分群「([^」]+)」")
_AUDIT_COHORT_NAME_RE = re.compile(r"用户分群「([^」]+)」")


def _status_zh(status: str) -> str:
    return STATUS_LABEL.get(str(status or "").strip().lower(), str(status or ""))


def _format_audit_summary(summary: str, *, group_name: str = "", raw_key: str = "") -> str:
    text = str(summary or "")
    text = text.replace("企微映射", "已关联企微")
    for eng, zh in STATUS_LABEL.items():
        text = re.sub(rf"(状态(?:改为|设为)\s*){eng}\b", rf"\g<1>{zh}", text)
    if raw_key and raw_key.startswith("wr") and f"客户群「{raw_key}」" in text:
        text = text.replace(f"客户群「{raw_key}」", f"客户群「{group_name or '未命名客户群'}」")
    return text


class ValidationError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


def _require_active_store(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    key = str(code or "").strip()
    if not key:
        raise ValidationError("请选择目标在网门店")
    row = conn.execute(
        "SELECT * FROM canonical_stores WHERE code = ? AND status = 'active'",
        (key,),
    ).fetchone()
    if row is None:
        raise ValidationError(f"目标门店「{key}」不存在或已退网，仅允许映射到在网门店")
    return dict(row)


def _parse_service_managers(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = json.loads(str(raw or "[]"))
        except ValueError:
            items = []
    out: list[str] = []
    for item in items if isinstance(items, list) else []:
        nm = privacy.mask_sensitive_text(str(item or "").strip())
        if nm and nm not in out:
            out.append(nm)
    return out


def _normalize_allowed_codes(allowed_store_codes: Iterable[str] | None) -> list[str] | None:
    if allowed_store_codes is None:
        return None
    return sorted({str(c or "").strip().upper() for c in allowed_store_codes if str(c or "").strip()})


def list_stores(
    conn: sqlite3.Connection,
    *,
    region: str = "",
    segment: str = "",
    store_type: str = "",
    store_func: str = "",
    supervisor_name: str = "",
    tech_region: str = "",
    province: str = "",
    city: str = "",
    q: str = "",
    status: str = "active",
    allowed_store_codes: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None:
        if not allowed_list:
            return []
        ph = ",".join("?" for _ in allowed_list)
        clauses.append(f"UPPER(s.code) IN ({ph})")
        params.extend(allowed_list)
    if status in ("active", "retired"):
        clauses.append("s.status = ?")
        params.append(status)
    if region:
        clauses.append("s.region = ?")
        params.append(region.strip())
    if store_type:
        clauses.append("s.store_type = ?")
        params.append(store_type.strip())
    if store_func:
        clauses.append("s.store_func = ?")
        params.append(store_func.strip())
    if supervisor_name:
        clauses.append("s.supervisor_name = ?")
        params.append(supervisor_name.strip())
    if tech_region:
        clauses.append("s.tech_region = ?")
        params.append(tech_region.strip())
    if province:
        clauses.append("s.province = ?")
        params.append(province.strip())
    if city:
        clauses.append("s.city = ?")
        params.append(city.strip())
    if segment:
        seg_key = segment.strip()
        in_segments = conn.execute("SELECT 1 FROM segments WHERE slug = ?", (seg_key,)).fetchone() is not None
        if in_segments:
            clauses.append(
                "EXISTS (SELECT 1 FROM segment_stores ss WHERE ss.store_code = s.code AND ss.segment_slug = ?)"
            )
            params.append(seg_key)
        else:
            # 支持按条件筛选/上传交叉型门店分群过滤
            seg_codes: list[str] = []
            for seg_item in list_segments(conn):
                if seg_item.get("slug") == seg_key:
                    seg_codes = list(seg_item.get("store_codes") or [])
                    break
            if seg_codes:
                ph = ",".join("?" for _ in seg_codes)
                clauses.append(f"s.code IN ({ph})")
                params.extend(seg_codes)
            else:
                clauses.append("1=0")
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            "("
            "s.code LIKE ? OR s.name LIKE ? OR s.full_name LIKE ? "
            "OR s.legacy_code LIKE ? OR s.legacy_name LIKE ? "
            "OR s.city LIKE ? OR s.province LIKE ? OR s.address LIKE ? "
            "OR s.supervisor_name LIKE ? OR s.service_managers_json LIKE ? "
            "OR s.tech_support LIKE ? OR s.tech_director LIKE ? OR s.tech_region LIKE ? "
            "OR s.store_type LIKE ? OR s.store_func LIKE ?"
            ")"
        )
        params.extend([like] * 15)

    rows = [
        dict(r)
        for r in conn.execute(
            f"SELECT s.* FROM canonical_stores s WHERE {' AND '.join(clauses)} ORDER BY s.status, s.region, s.seq, s.code",
            params,
        )
    ]

    # Attach group counts, vehicle counts, owner counts, aliases, segments (batched O(1) SQL)
    g_stats: dict[str, dict[str, int]] = {}
    for r in conn.execute(
        """
        SELECT target_code, COUNT(*) AS gcnt, SUM(CASE WHEN in_robot THEN 1 ELSE 0 END) AS rcnt
        FROM group_assignments
        WHERE status = 'assigned' AND target_code IS NOT NULL
        GROUP BY target_code
        """
    ):
        g_stats[r["target_code"]] = {"group_count": int(r["gcnt"]), "robot_group_count": int(r["rcnt"] or 0)}

    v_stats: dict[str, tuple[int, int]] = {}
    for r in conn.execute(
        """
        SELECT target_code, COUNT(*) AS n,
               SUM(CASE WHEN delivery_date != '' THEN 1 ELSE 0 END) AS deliv_n
        FROM vehicle_attribution
        WHERE target_code IS NOT NULL
        GROUP BY target_code
        """
    ):
        v_stats[r["target_code"]] = (int(r["n"]), int(r["deliv_n"] or 0))

    o_stats: dict[str, tuple[int, int]] = {}
    for r in conn.execute(
        """
        SELECT primary_store_code, COUNT(*) AS n,
               SUM(CASE WHEN vip_level != '' THEN 1 ELSE 0 END) AS vip_n
        FROM owner_profiles
        WHERE primary_store_code IS NOT NULL
        GROUP BY primary_store_code
        """
    ):
        o_stats[r["primary_store_code"]] = (int(r["n"]), int(r["vip_n"] or 0))

    aliases_by_store: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute(
        "SELECT target_code, raw_name FROM store_mappings WHERE status = 'mapped' AND target_code IS NOT NULL ORDER BY group_count DESC, raw_name"
    ):
        clean_a = privacy.mask_sensitive_text(str(r["raw_name"] or "").strip())
        if clean_a and clean_a not in aliases_by_store[r["target_code"]]:
            aliases_by_store[r["target_code"]].append(clean_a)

    segs_by_store: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT ss.store_code, seg.slug, seg.name, seg.category, seg.color
        FROM segment_stores ss
        JOIN segments seg ON seg.slug = ss.segment_slug
        ORDER BY seg.sort_order, seg.name
        """
    ):
        segs_by_store[r["store_code"]].append(
            {"slug": r["slug"], "name": r["name"], "category": r["category"], "color": r["color"]}
        )

    for row in rows:
        code = row["code"]
        gs = g_stats.get(code) or {"group_count": 0, "robot_group_count": 0}
        vcnt, dvcnt = v_stats.get(code, (0, 0))
        ocnt, vip_ocnt = o_stats.get(code, (0, 0))
        mgrs = _parse_service_managers(row.get("service_managers_json"))
        row["name"] = privacy.mask_sensitive_text(str(row.get("name") or "").strip())
        row["full_name"] = privacy.mask_sensitive_text(str(row.get("full_name") or "").strip())
        row["legacy_code"] = str(row.get("legacy_code") or "").strip().upper()
        row["legacy_name"] = privacy.mask_sensitive_text(str(row.get("legacy_name") or "").strip())
        row["store_type"] = str(row.get("store_type") or "").strip()
        row["store_func"] = str(row.get("store_func") or "").strip()
        row["address"] = privacy.mask_sensitive_text(str(row.get("address") or "").strip())
        row["email"] = privacy.mask_sensitive_text(str(row.get("email") or "").strip())
        row["joined_at"] = str(row.get("joined_at") or "").strip()
        row["supervisor_name"] = privacy.mask_sensitive_text(str(row.get("supervisor_name") or "").strip())
        row["service_managers"] = mgrs
        row["service_manager_names"] = mgrs
        row["feishu_ready"] = bool(int(row.get("feishu_ready") or 0))
        row["tech_support"] = privacy.mask_sensitive_text(str(row.get("tech_support") or "").strip())
        row["tech_director"] = privacy.mask_sensitive_text(str(row.get("tech_director") or "").strip())
        row["tech_region"] = str(row.get("tech_region") or "").strip()
        row["note"] = privacy.mask_sensitive_text(str(row.get("note") or "").strip())
        row["retired_at"] = str(row.get("retired_at") or "").strip()
        row["retired_reason"] = privacy.mask_sensitive_text(str(row.get("retired_reason") or "").strip())
        row["group_count"] = gs["group_count"]
        row["robot_group_count"] = gs["robot_group_count"]
        row["vehicle_count"] = vcnt
        row["delivered_vehicle_count"] = dvcnt
        row["owner_count"] = ocnt
        row["vip_owner_count"] = vip_ocnt
        aliases = list(aliases_by_store.get(code, []))
        if row["legacy_name"] and row["legacy_name"] != row["name"] and row["legacy_name"] not in aliases:
            aliases.insert(0, row["legacy_name"])
        row["aliases"] = aliases
        row["segments"] = segs_by_store.get(code, [])
        row.pop("service_managers_json", None)
    return rows


def store_stats(
    conn: sqlite3.Connection,
    *,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    """统计门店实体 KPI、门店类型/功能/区域分布及筛选枚举。"""
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    active_rows = list_stores(conn, status="active", allowed_store_codes=allowed_list)
    if allowed_list is None:
        retired_cnt = int(conn.execute("SELECT COUNT(*) FROM canonical_stores WHERE status='retired'").fetchone()[0])
    elif not allowed_list:
        retired_cnt = 0
    else:
        ph = ",".join("?" for _ in allowed_list)
        retired_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) FROM canonical_stores WHERE status='retired' AND UPPER(code) IN ({ph})",
                allowed_list,
            ).fetchone()[0]
        )
    by_type: dict[str, int] = defaultdict(int)
    by_func: dict[str, int] = defaultdict(int)
    by_region: dict[str, int] = defaultdict(int)
    supervisors: set[str] = set()
    tech_regions: set[str] = set()
    feishu_ready_cnt = 0
    with_veh_cnt = 0
    veh_total = 0
    own_total = 0
    vip_total = 0
    grp_total = 0

    for st in active_rows:
        st_type = st["store_type"] or "未标注"
        by_type[st_type] += 1
        if st["store_func"]:
            by_func[st["store_func"]] += 1
        if st["region"]:
            by_region[st["region"]] += 1
        if st["supervisor_name"]:
            supervisors.add(st["supervisor_name"])
        if st["tech_region"]:
            tech_regions.add(st["tech_region"])
        if st["feishu_ready"]:
            feishu_ready_cnt += 1
        if st["vehicle_count"] > 0:
            with_veh_cnt += 1
        veh_total += int(st["vehicle_count"])
        own_total += int(st["owner_count"])
        vip_total += int(st["vip_owner_count"])
        grp_total += int(st["group_count"])

    return {
        "total_active": len(active_rows),
        "total_retired": retired_cnt,
        "total_all": len(active_rows) + retired_cnt,
        "by_store_type": dict(sorted(by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_store_func": dict(sorted(by_func.items(), key=lambda kv: (-kv[1], kv[0]))),
        "by_region": dict(by_region),
        "feishu_ready_count": feishu_ready_cnt,
        "with_vehicles": with_veh_cnt,
        "vehicles_total": veh_total,
        "owners_total": own_total,
        "vip_owners_total": vip_total,
        "groups_total": grp_total,
        "supervisors": sorted(supervisors),
        "store_types": sorted(k for k in by_type if k and k != "未标注"),
        "store_funcs": sorted(by_func.keys()),
        "tech_regions": sorted(tech_regions),
        "last_contacts_sync_at": db.get_meta(conn, "contacts_synced_at", "") or db.get_meta(conn, "last_sync_at", ""),
    }


def get_store_detail(
    conn: sqlite3.Connection,
    store_code: str,
    *,
    wechat_base_url: str = "",
    host_header: str = "",
) -> dict[str, Any]:
    """返回门店 31 项完整总档案（含 7 系统跨站切换栏、企微群、车辆与车主预览；未知门店码优雅降级）。"""
    clean_code = str(store_code or "").strip().upper()
    cross_links = build_store_cross_links(clean_code, current_system="groups", host_header=host_header)
    if not clean_code:
        return {
            "found_in_base": False,
            "code": "",
            "name": "",
            "cross_links": cross_links,
            "store_url": "",
            "aliases": [],
            "segments": [],
            "linked_groups": [],
            "vehicles_preview": [],
            "owners_preview": [],
        }

    row = conn.execute(
        "SELECT * FROM canonical_stores WHERE UPPER(code) = ?",
        (clean_code,),
    ).fetchone()
    if row is None:
        return {
            "found_in_base": False,
            "code": clean_code,
            "name": "",
            "status": "",
            "cross_links": cross_links,
            "store_url": store_profile_url(clean_code, system="groups", host_header=host_header),
            "aliases": [],
            "segments": [],
            "linked_groups": [],
            "vehicles_preview": [],
            "owners_preview": [],
        }

    code = str(row["code"])
    all_matched = list_stores(conn, status="all", q=code)
    st = next((s for s in all_matched if str(s["code"]).upper() == code.upper()), None)
    if st is None:
        st = dict(row)
        st["name"] = privacy.mask_sensitive_text(str(st.get("name") or "").strip())
        st["full_name"] = privacy.mask_sensitive_text(str(st.get("full_name") or "").strip())
        st["legacy_name"] = privacy.mask_sensitive_text(str(st.get("legacy_name") or "").strip())
        st["address"] = privacy.mask_sensitive_text(str(st.get("address") or "").strip())
        st["email"] = privacy.mask_sensitive_text(str(st.get("email") or "").strip())
        st["supervisor_name"] = privacy.mask_sensitive_text(str(st.get("supervisor_name") or "").strip())
        st["tech_support"] = privacy.mask_sensitive_text(str(st.get("tech_support") or "").strip())
        st["tech_director"] = privacy.mask_sensitive_text(str(st.get("tech_director") or "").strip())
        st["note"] = privacy.mask_sensitive_text(str(st.get("note") or "").strip())
        st["retired_reason"] = privacy.mask_sensitive_text(str(st.get("retired_reason") or "").strip())
        st["service_managers"] = _parse_service_managers(st.pop("service_managers_json", "[]"))
        st["service_manager_names"] = st["service_managers"]
        st["feishu_ready"] = bool(int(st.get("feishu_ready") or 0))
        st["aliases"] = []
        st["segments"] = []
        st["vehicle_count"] = 0
        st["delivered_vehicle_count"] = 0
        st["owner_count"] = 0
        st["vip_owner_count"] = 0
        st["group_count"] = 0
        st["robot_group_count"] = 0

    # 补全该门店所属全部分群（含动态筛选/上传交叉型门店分群）
    all_segs = list_segments(conn)
    st["segments"] = [
        {
            "slug": seg["slug"],
            "name": seg["name"],
            "category": seg.get("category", "custom"),
            "color": seg.get("color", "blue"),
            "cohort_mode": seg.get("cohort_mode", "builtin" if seg.get("is_system") else "manual"),
        }
        for seg in all_segs
        if code in (seg.get("store_codes") or [])
    ]

    # 关联企微客户群（剥离 room_id 原始键）
    raw_groups = [
        dict(r)
        for r in conn.execute(
            """
            SELECT room_id, group_name, target_code, target_name, owner_name, in_robot
            FROM group_assignments
            WHERE target_code = ? AND status = 'assigned'
            ORDER BY in_robot DESC, create_time DESC, room_id ASC
            LIMIT 50
            """,
            (code,),
        )
    ]
    linked_groups = _enrich_linked_groups(conn, raw_groups, wechat_base_url=wechat_base_url)

    # 本店归属车辆预览（前 20 台）
    veh_data = list_vehicles(conn, store_code=code, page=1, size=20)
    # 本店归属车主预览（前 20 位）
    own_data = list_owners(conn, store_code=code, page=1, size=20)

    return {
        **st,
        "found_in_base": True,
        "store_code": code,
        "store_name": st["name"],
        "store_url": store_profile_url(code, system="groups", host_header=host_header),
        "cross_links": build_store_cross_links(code, current_system="groups", host_header=host_header),
        "linked_groups": linked_groups,
        "vehicles_preview": veh_data["rows"],
        "owners_preview": own_data["rows"],
    }


def entity_overview(
    conn: sqlite3.Connection,
    *,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """返回「实体管理」三大预置实体（店/人/车）的记录总数与最近同步时间。"""
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    store_sync = db.get_meta(conn, "contacts_synced_at", "") or db.get_meta(conn, "last_sync_at", "")
    dms_sync = db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", "")
    if allowed_list is None:
        store_cnt = int(conn.execute("SELECT COUNT(*) FROM canonical_stores WHERE status='active'").fetchone()[0])
        owner_cnt = int(conn.execute("SELECT COUNT(*) FROM owner_profiles").fetchone()[0])
        vehicle_cnt = int(conn.execute("SELECT COUNT(*) FROM vehicle_attribution").fetchone()[0])
    elif not allowed_list:
        store_cnt = owner_cnt = vehicle_cnt = 0
    else:
        ph = ",".join("?" for _ in allowed_list)
        store_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) FROM canonical_stores WHERE status='active' AND UPPER(code) IN ({ph})",
                allowed_list,
            ).fetchone()[0]
        )
        owner_cnt = int(
            conn.execute(
                f"""
                SELECT COUNT(*) FROM owner_profiles
                WHERE UPPER(ifnull(primary_store_code, '')) IN ({ph})
                   OR EXISTS (
                       SELECT 1 FROM owner_vehicles ov
                       JOIN vehicle_attribution v ON v.vin = ov.vin
                       WHERE ov.owner_id = owner_profiles.owner_id
                         AND UPPER(ifnull(v.target_code, '')) IN ({ph})
                   )
                """,
                [*allowed_list, *allowed_list],
            ).fetchone()[0]
        )
        vehicle_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) FROM vehicle_attribution WHERE UPPER(ifnull(target_code, '')) IN ({ph})",
                allowed_list,
            ).fetchone()[0]
        )
    return {
        "store": {"count": store_cnt, "updated_at": store_sync},
        "person": {"count": owner_cnt, "updated_at": dms_sync},
        "vehicle": {"count": vehicle_cnt, "updated_at": dms_sync},
    }


def export_stores_csv(
    conn: sqlite3.Connection,
    *,
    region: str = "",
    segment: str = "",
    store_type: str = "",
    store_func: str = "",
    supervisor_name: str = "",
    tech_region: str = "",
    province: str = "",
    city: str = "",
    q: str = "",
    status: str = "active",
    allowed_store_codes: Iterable[str] | None = None,
) -> str:
    """导出门店实体全量明细 CSV（UTF-8 BOM，严格脱敏地址/邮箱/备注内嵌手机号与身份证号，员工仅显姓名）。"""
    stores = list_stores(
        conn,
        region=region,
        segment=segment,
        store_type=store_type,
        store_func=store_func,
        supervisor_name=supervisor_name,
        tech_region=tech_region,
        province=province,
        city=city,
        q=q,
        status=status,
        allowed_store_codes=allowed_store_codes,
    )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow([
        "门店编码",
        "门店简称",
        "门店全称",
        "营业状态",
        "门店类型",
        "门店功能",
        "售后区域",
        "省份",
        "城市",
        "区县",
        "门店地址",
        "门店邮箱",
        "入网时间",
        "原代码",
        "原门店名称",
        "服务督导",
        "售后负责人",
        "飞书就绪",
        "技术支援",
        "技术大区",
        "技术援助区域",
        "归属车辆数",
        "已交付车辆数",
        "归属车主数",
        "VIP车主数",
        "企微客户群数",
        "机器人已入群数",
        "关联旧店别名",
        "所属分群",
        "退网时间",
        "退网原因",
        "备注",
    ])
    for s in stores:
        seg_names = [seg["name"] for seg in (s.get("segments") or []) if seg.get("slug") != "all-active"]
        extra_aliases = [a for a in (s.get("aliases") or []) if a != s["name"]]
        writer.writerow([
            s["code"],
            s["name"],
            s["full_name"],
            "在网" if s["status"] == "active" else "已退网",
            s["store_type"],
            s["store_func"],
            s["region"],
            s["province"],
            s["city"],
            s["district"],
            privacy.mask_sensitive_text(s["address"]),
            privacy.mask_sensitive_text(s["email"]),
            s["joined_at"],
            s["legacy_code"],
            s["legacy_name"],
            s["supervisor_name"],
            "、".join(s.get("service_managers") or []),
            "就绪" if s.get("feishu_ready") else "未就绪",
            s["tech_support"],
            s["tech_director"],
            s["tech_region"],
            int(s.get("vehicle_count") or 0),
            int(s.get("delivered_vehicle_count") or 0),
            int(s.get("owner_count") or 0),
            int(s.get("vip_owner_count") or 0),
            int(s.get("group_count") or 0),
            int(s.get("robot_group_count") or 0),
            "、".join(extra_aliases),
            "、".join(seg_names),
            s["retired_at"],
            s["retired_reason"],
            s["note"],
        ])
    return buf.getvalue()


def list_mappings(
    conn: sqlite3.Connection,
    *,
    status: str = "",
    region: str = "",
    source: str = "",
    q: str = "",
    allowed_store_codes: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None:
        if not allowed_list:
            return []
        ph = ",".join("?" for _ in allowed_list)
        clauses.append(f"UPPER(ifnull(m.target_code, '')) IN ({ph})")
        params.extend(allowed_list)
    if status in ("mapped", "pending", "non_store"):
        clauses.append("m.status = ?")
        params.append(status)
    if source:
        clauses.append("m.source = ?")
        params.append(source.strip())
    if region:
        clauses.append("s.region = ?")
        params.append(region.strip())
    if q:
        like = f"%{q.strip()}%"
        clauses.append("(m.raw_name LIKE ? OR m.raw_code LIKE ? OR ifnull(s.name,'') LIKE ? OR ifnull(m.target_code,'') LIKE ?)")
        params.extend([like, like, like, like])

    out = []
    for r in conn.execute(
        f"""
        SELECT m.*, ifnull(s.name, '') AS target_name, ifnull(s.region, '') AS target_region
        FROM store_mappings m
        LEFT JOIN canonical_stores s ON s.code = m.target_code
        WHERE {' AND '.join(clauses)}
        ORDER BY
            CASE m.status WHEN 'pending' THEN 0 WHEN 'mapped' THEN 1 ELSE 2 END,
            m.group_count DESC,
            m.raw_name
        """,
        params,
    ):
        d = dict(r)
        d["note"] = privacy.mask_sensitive_text(d.get("note") or "")
        try:
            d["evidence"] = privacy.mask_sensitive_obj(json.loads(d.get("evidence_json") or "{}"))
        except ValueError:
            d["evidence"] = {}
        d["evidence_json"] = json.dumps(d["evidence"], ensure_ascii=False)
        out.append(d)
    return out


def set_store_mapping(
    conn: sqlite3.Connection,
    *,
    raw_name: str,
    target_code: str | None = None,
    status: str = "mapped",
    note: str = "",
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    name = str(raw_name or "").strip()
    if not name:
        raise ValidationError("请填写原始门店名称")
    status = str(status or "mapped").strip().lower()
    if status not in ("mapped", "pending", "non_store"):
        raise ValidationError("映射状态无效")

    target = None
    if status == "mapped":
        target = _require_active_store(conn, target_code or "")
    else:
        target_code = None

    now = config.now_beijing()
    prev = conn.execute("SELECT * FROM store_mappings WHERE raw_name = ?", (name,)).fetchone()
    prev_dict = dict(prev) if prev else {}

    with conn:
        if prev is None:
            conn.execute(
                """
                INSERT INTO store_mappings(
                    raw_name, raw_code, target_code, status, source, confidence,
                    group_count, robot_group_count, evidence_json, note, updated_at, updated_by
                ) VALUES (?, '', ?, ?, 'manual', 'manual', 0, 0, '{}', ?, ?, ?)
                """,
                (name, target["code"] if target else None, status, note.strip()[:200], now, actor),
            )
        else:
            conn.execute(
                """
                UPDATE store_mappings
                SET target_code = ?, status = ?, source = 'manual', confidence = 'manual',
                    note = ?, updated_at = ?, updated_by = ?
                WHERE raw_name = ?
                """,
                (target["code"] if target else None, status, note.strip()[:200], now, actor, name),
            )

        # 立即同步到该原始门店下「非人工指派、且非车辆归属」的客户群，并向 DMS 车辆/车主回填归属门店
        raw_code_val = str(prev_dict.get("raw_code") or "").strip()
        prev_target_code = str(prev_dict.get("target_code") or "").strip().upper()
        veh_clauses = ["own_store_name = ?", "delivery_store_name = ?"]
        veh_params: list[Any] = [name, name]
        if raw_code_val:
            veh_clauses.extend(["own_store_code = ?", "delivery_store_code = ?"])
            veh_params.extend([raw_code_val, raw_code_val])
        veh_where_sql = " OR ".join(veh_clauses)

        if status == "mapped" and target is not None:
            conn.execute(
                """
                UPDATE group_assignments
                SET target_code = ?, target_name = ?, target_region = ?,
                    status = 'assigned', method = 'store_mapping',
                    note = ?, updated_at = ?, updated_by = ?
                WHERE raw_store = ? AND method NOT IN ('manual', 'vehicle_attr')
                """,
                (target["code"], target["name"], target["region"], f"按人工门店映射：{name}", now, actor, name),
            )
            # 回填 DMS 车辆归属与车主归属门店（严格仅指向 110 家标准门店）
            affected_vins = [
                str(r["vin"])
                for r in conn.execute(
                    f"""
                    SELECT vin FROM vehicle_attribution
                    WHERE ({veh_where_sql})
                      AND (target_code IS NULL OR source IN ('store_mapping_manual', 'store_mapping_backfill'))
                    """,
                    veh_params,
                )
            ]
            if affected_vins:
                for i in range(0, len(affected_vins), 400):
                    chunk = affected_vins[i:i + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"UPDATE vehicle_attribution SET target_code = ?, source = 'store_mapping_manual', updated_at = ? WHERE vin IN ({ph})",
                        [target["code"], now, *chunk],
                    )
                    if prev_target_code:
                        conn.execute(
                            f"""
                            UPDATE owner_profiles
                            SET primary_store_code = ?, primary_store_name = ?, primary_region = ?, updated_at = ?
                            WHERE (COALESCE(primary_store_code, '') = '' OR UPPER(primary_store_code) = ?)
                              AND owner_id IN (SELECT DISTINCT owner_id FROM owner_vehicles WHERE vin IN ({ph}))
                            """,
                            [target["code"], target["name"], target["region"], now, prev_target_code, *chunk],
                        )
                    else:
                        conn.execute(
                            f"""
                            UPDATE owner_profiles
                            SET primary_store_code = ?, primary_store_name = ?, primary_region = ?, updated_at = ?
                            WHERE COALESCE(primary_store_code, '') = ''
                              AND owner_id IN (SELECT DISTINCT owner_id FROM owner_vehicles WHERE vin IN ({ph}))
                            """,
                            [target["code"], target["name"], target["region"], now, *chunk],
                        )
        elif status == "non_store":
            conn.execute(
                """
                UPDATE group_assignments
                SET target_code = NULL, target_name = '', target_region = '',
                    status = 'non_store', method = 'non_store_rule',
                    note = ?, updated_at = ?, updated_by = ?
                WHERE raw_store = ? AND method NOT IN ('manual', 'vehicle_attr')
                """,
                (note.strip() or "人工标记为非门店", now, actor, name),
            )
            conn.execute(
                f"""
                UPDATE vehicle_attribution
                SET target_code = NULL, source = '', updated_at = ?
                WHERE ({veh_where_sql})
                  AND source IN ('store_mapping_manual', 'store_mapping_backfill')
                """,
                [now, *veh_params],
            )
        elif status == "pending":
            conn.execute(
                """
                UPDATE group_assignments
                SET target_code = NULL, target_name = '', target_region = '',
                    status = 'pending', method = 'pending_store_unmapped',
                    note = ?, updated_at = ?, updated_by = ?
                WHERE raw_store = ? AND method NOT IN ('manual', 'vehicle_attr')
                """,
                (note.strip() or "人工置回待分配", now, actor, name),
            )
            conn.execute(
                f"""
                UPDATE vehicle_attribution
                SET target_code = NULL, source = '', updated_at = ?
                WHERE ({veh_where_sql})
                  AND source IN ('store_mapping_manual', 'store_mapping_backfill')
                """,
                [now, *veh_params],
            )

        summary = (
            f"门店关联「{name}」→「{target['name']}（{target['code']}）」"
            if target is not None
            else f"门店关联「{name}」状态改为 {_status_zh(status)}"
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="set_store_mapping",
            target_type="store_mapping",
            target_key=name,
            summary=summary,
            diff={
                "before": {"status": prev_dict.get("status"), "target_code": prev_dict.get("target_code")},
                "after": {"status": status, "target_code": target["code"] if target else None},
            },
            ts=now,
        )

    res = dict(conn.execute("SELECT * FROM store_mappings WHERE raw_name = ?", (name,)).fetchone())
    res["note"] = privacy.mask_sensitive_text(res.get("note") or "")
    res["evidence_json"] = privacy.mask_sensitive_text(res.get("evidence_json") or "{}")
    return res


def list_groups(
    conn: sqlite3.Connection,
    *,
    status: str = "",
    region: str = "",
    store_code: str = "",
    raw_store: str = "",
    method: str = "",
    robot: str = "all",
    q: str = "",
    page: int = 1,
    size: int = 50,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None:
        if not allowed_list:
            return {"total": 0, "page": max(1, int(page)), "size": max(1, min(200, int(size))), "rows": []}
        ph = ",".join("?" for _ in allowed_list)
        clauses.append(f"UPPER(ifnull(target_code, '')) IN ({ph})")
        params.extend(allowed_list)
    if status in ("assigned", "pending", "non_store"):
        clauses.append("status = ?")
        params.append(status)
    if region:
        clauses.append("target_region = ?")
        params.append(region.strip())
    if store_code:
        clauses.append("target_code = ?")
        params.append(store_code.strip())
    if raw_store:
        clauses.append("raw_store = ?")
        params.append(raw_store.strip())
    if method:
        clauses.append("method = ?")
        params.append(method.strip())
    if robot == "1":
        clauses.append("in_robot = 1")
    elif robot == "0":
        clauses.append("in_robot = 0")
    if q:
        like = f"%{q.strip()}%"
        clauses.append("(group_name LIKE ? OR room_id LIKE ? OR raw_store LIKE ? OR target_name LIKE ? OR linked_vins_json LIKE ?)")
        params.extend([like, like, like, like, like])

    where = " AND ".join(clauses)
    total = int(conn.execute(f"SELECT COUNT(*) FROM group_assignments WHERE {where}", params).fetchone()[0])
    page = max(1, int(page))
    size = max(1, min(200, int(size)))
    offset = (page - 1) * size
    rows = []
    for r in conn.execute(
        f"""
        SELECT * FROM group_assignments
        WHERE {where}
        ORDER BY
            CASE status WHEN 'pending' THEN 0 WHEN 'assigned' THEN 1 ELSE 2 END,
            in_robot DESC,
            create_time DESC,
            room_id
        LIMIT ? OFFSET ?
        """,
        [*params, size, offset],
    ):
        d = dict(r)
        d["group_name"] = privacy.mask_sensitive_text(d.get("group_name") or "")
        d["owner_name"] = privacy.mask_sensitive_text(d.get("owner_name") or "")
        d["note"] = privacy.mask_sensitive_text(d.get("note") or "")
        try:
            d["linked_vins"] = json.loads(d.get("linked_vins_json") or "[]")
        except ValueError:
            d["linked_vins"] = []
        try:
            d["linked_owners"] = privacy.mask_sensitive_obj(json.loads(d.get("linked_owners_json") or "[]"))
        except ValueError:
            d["linked_owners"] = []
        d["linked_owners_json"] = json.dumps(d["linked_owners"], ensure_ascii=False)
        try:
            d["series"] = json.loads(d.get("series_json") or "[]")
        except ValueError:
            d["series"] = []
        try:
            d["evidence"] = privacy.mask_sensitive_obj(json.loads(d.get("evidence_json") or "{}"))
        except ValueError:
            d["evidence"] = {}
        d["evidence_json"] = json.dumps(d["evidence"], ensure_ascii=False)
        rows.append(d)

    return {"total": total, "page": page, "size": size, "rows": rows}


def assign_group(
    conn: sqlite3.Connection,
    *,
    room_id: str,
    target_code: str | None = None,
    status: str = "assigned",
    note: str = "",
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    rid = str(room_id or "").strip()
    row = conn.execute("SELECT * FROM group_assignments WHERE room_id = ?", (rid,)).fetchone()
    if row is None:
        raise NotFoundError("未找到对应客户群")
    status = str(status or "assigned").strip().lower()
    if status not in ("assigned", "pending", "non_store"):
        raise ValidationError("归属状态无效")

    target = _require_active_store(conn, target_code or "") if status == "assigned" else None
    now = config.now_beijing()
    prev = dict(row)

    with conn:
        conn.execute(
            """
            UPDATE group_assignments
            SET target_code = ?, target_name = ?, target_region = ?,
                status = ?, method = 'manual', note = ?, updated_at = ?, updated_by = ?
            WHERE room_id = ?
            """,
            (
                target["code"] if target else None,
                target["name"] if target else "",
                target["region"] if target else "",
                status,
                note.strip()[:200],
                now,
                actor,
                rid,
            ),
        )
        group_display = str(prev["group_name"] or "").strip() or "未命名客户群"
        summary = (
            f"客户群「{group_display}」人工归属至「{target['name']}」"
            if target
            else f"客户群「{group_display}」状态改为 {_status_zh(status)}"
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="assign_group",
            target_type="group",
            target_key=rid,
            summary=summary,
            diff={
                "group_name": str(prev["group_name"] or "").strip(),
                "before": {"status": prev["status"], "target_code": prev["target_code"]},
                "after": {"status": status, "target_code": target["code"] if target else None},
            },
            ts=now,
        )
    res = dict(conn.execute("SELECT * FROM group_assignments WHERE room_id = ?", (rid,)).fetchone())
    res["group_name"] = privacy.mask_sensitive_text(res.get("group_name") or "")
    res["owner_name"] = privacy.mask_sensitive_text(res.get("owner_name") or "")
    res["note"] = privacy.mask_sensitive_text(res.get("note") or "")
    res["linked_owners_json"] = privacy.mask_sensitive_text(res.get("linked_owners_json") or "[]")
    res["evidence_json"] = privacy.mask_sensitive_text(res.get("evidence_json") or "{}")
    return res


def batch_assign_groups(
    conn: sqlite3.Connection,
    *,
    room_ids: list[str],
    target_code: str | None = None,
    status: str = "assigned",
    note: str = "",
    actor: str = "admin",
    actor_role: str = "admin",
) -> int:
    ids = [str(x or "").strip() for x in (room_ids or []) if str(x or "").strip()]
    if not ids:
        raise ValidationError("请至少选择一个客户群")
    status = str(status or "assigned").strip().lower()
    if status not in ("assigned", "pending", "non_store"):
        raise ValidationError("归属状态无效")
    target = _require_active_store(conn, target_code or "") if status == "assigned" else None
    now = config.now_beijing()
    with conn:
        placeholders = ",".join("?" for _ in ids)
        cur = conn.execute(
            f"""
            UPDATE group_assignments
            SET target_code = ?, target_name = ?, target_region = ?,
                status = ?, method = 'manual', note = ?, updated_at = ?, updated_by = ?
            WHERE room_id IN ({placeholders})
            """,
            [
                target["code"] if target else None,
                target["name"] if target else "",
                target["region"] if target else "",
                status,
                note.strip()[:200],
                now,
                actor,
                *ids,
            ],
        )
        count = int(cur.rowcount or 0)
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="batch_assign_groups",
            target_type="group",
            target_key=f"batch:{count}",
            summary=(
                f"批量将 {count} 个客户群指派至「{target['name']}」"
                if target
                else f"批量将 {count} 个客户群状态设为 {_status_zh(status)}"
            ),
            diff={"count": count, "status": status, "target_code": target["code"] if target else None},
            ts=now,
        )
    return count


# ------------------------------------------------------------------ Segments CRUD

def _sync_manual_segment_to_user_cohort(
    conn: sqlite3.Connection,
    *,
    slug: str,
    name: str,
    description: str,
    color: str,
    store_codes: list[str],
    now: str,
    actor: str,
    owner_regions: list[str] | None = None,
) -> None:
    """将自定义手动勾选门店分群镜像同步至 user_cohorts(entity_type='store', cohort_mode='manual')。"""
    active_map = {
        str(r["code"]): dict(r)
        for r in conn.execute(
            "SELECT code, name, region, store_type, store_func FROM canonical_stores WHERE status='active'"
        )
    }
    valid_codes = sorted({c for c in store_codes if c in active_map})
    tpl_obj: dict[str, Any] = {"color": color or "blue", "source": "manual"}
    if owner_regions is None:
        existing_uc = conn.execute("SELECT template_json FROM user_cohorts WHERE id = ?", (slug,)).fetchone()
        if existing_uc is not None:
            try:
                old_tpl = json.loads(existing_uc["template_json"] or "{}")
                if isinstance(old_tpl.get("owner_regions"), list) and old_tpl["owner_regions"]:
                    tpl_obj["owner_regions"] = old_tpl["owner_regions"]
            except ValueError:
                pass
    elif owner_regions:
        tpl_obj["owner_regions"] = sorted({str(r).strip() for r in owner_regions if str(r).strip()})
    tpl_json = json.dumps(tpl_obj, ensure_ascii=False)
    rules_json = json.dumps({"store_codes": valid_codes}, ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO user_cohorts(
            id, name, kind, entity_type, cohort_mode, filter_rules_json,
            description, is_default, template_json, source_name, relation_source,
            stats_json, record_count, created_at, updated_at, created_by, updated_by
        ) VALUES (?, ?, 'custom', 'store', 'manual', ?, ?, 0, ?, '手动勾选门店', '门店实体', '{}', ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            name = excluded.name,
            entity_type = 'store',
            cohort_mode = 'manual',
            filter_rules_json = excluded.filter_rules_json,
            description = excluded.description,
            template_json = excluded.template_json,
            record_count = excluded.record_count,
            updated_at = excluded.updated_at,
            updated_by = excluded.updated_by
        """,
        (slug, name, rules_json, description, tpl_json, len(valid_codes), now, now, actor, actor),
    )
    conn.execute("DELETE FROM user_cohort_records WHERE cohort_id = ?", (slug,))
    if valid_codes:
        conn.executemany(
            """
            INSERT OR REPLACE INTO user_cohort_records(
                cohort_id, record_key, store_code, store_name, store_type, store_func, region, custom_fields_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '{}')
            """,
            [
                (
                    slug,
                    code,
                    code,
                    active_map[code]["name"],
                    active_map[code]["store_type"],
                    active_map[code]["store_func"],
                    active_map[code]["region"],
                )
                for code in valid_codes
            ],
        )


def list_segments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    segs = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM segments ORDER BY is_system DESC, sort_order, name"
        )
    ]
    active_by_code = {
        str(r["code"]): {
            "code": str(r["code"]),
            "name": privacy.mask_sensitive_text(str(r["name"] or "")),
            "region": str(r["region"] or ""),
            "city": str(r["city"] or ""),
        }
        for r in conn.execute(
            "SELECT code, name, region, city FROM canonical_stores WHERE status='active' ORDER BY region, seq, code"
        )
    }
    members: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
        """
        SELECT ss.segment_slug, s.code, s.name, s.region, s.city
        FROM segment_stores ss
        JOIN canonical_stores s ON s.code = ss.store_code
        WHERE s.status = 'active'
        ORDER BY s.region, s.seq, s.code
        """
    ):
        members[r["segment_slug"]].append(
            {
                "code": r["code"],
                "name": privacy.mask_sensitive_text(str(r["name"] or "")),
                "region": r["region"],
                "city": r["city"],
            }
        )
    seen_slugs: set[str] = set()
    for seg in segs:
        seg["is_system"] = bool(seg["is_system"])
        seg["cohort_mode"] = "builtin" if seg["is_system"] else "manual"
        stores = members.get(seg["slug"], [])
        seg["stores"] = stores
        seg["store_codes"] = [s["code"] for s in stores]
        seg["store_count"] = len(stores)
        seen_slugs.add(str(seg["slug"]))

    # 汇总附加 user_cohorts 中全部 store 实体自定义分群（filter / upload / manual），实现全平台下拉框无缝同步
    extra_rows = list(
        conn.execute(
            """
            SELECT id, name, cohort_mode, description, filter_rules_json, template_json,
                   created_at, updated_at, created_by, updated_by
            FROM user_cohorts
            WHERE entity_type = 'store' AND cohort_mode IN ('manual', 'filter', 'upload')
            ORDER BY updated_at DESC, name
            """
        )
    )
    if extra_rows:
        from . import cohorts as _cohorts

        for cr in extra_rows:
            cid = str(cr["id"])
            if cid in seen_slugs:
                continue
            mode = str(cr["cohort_mode"] or "manual")
            try:
                tpl = json.loads(cr["template_json"] or "{}")
            except ValueError:
                tpl = {}
            color = str(tpl.get("color") or ("green" if mode == "filter" else ("purple" if mode == "upload" else "blue")))
            matched_codes = _cohorts.resolve_store_cohort_codes(conn, cid, cohort_row=dict(cr))
            active_codes = [c for c in matched_codes if c in active_by_code]
            st_items = [active_by_code[c] for c in active_codes]
            segs.append({
                "slug": cid,
                "name": str(cr["name"]),
                "category": "custom",
                "cohort_mode": mode,
                "description": str(cr["description"] or ""),
                "color": color,
                "is_system": False,
                "sort_order": 120,
                "created_at": str(cr["created_at"] or ""),
                "updated_at": str(cr["updated_at"] or ""),
                "created_by": str(cr["created_by"] or ""),
                "updated_by": str(cr["updated_by"] or ""),
                "stores": st_items,
                "store_codes": active_codes,
                "store_count": len(active_codes),
            })
            seen_slugs.add(cid)
    return segs


def create_segment(
    conn: sqlite3.Connection,
    *,
    slug: str,
    name: str,
    description: str = "",
    color: str = "blue",
    store_codes: list[str] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
    owner_regions: list[str] | None = None,
) -> dict[str, Any]:
    s = str(slug or "").strip().lower()
    if not SLUG_RE.match(s):
        raise ValidationError("分群标识仅支持 2~49 位小写字母、数字、连字符或下划线")
    n = str(name or "").strip()[:60]
    if not n:
        raise ValidationError("请填写分群名称")
    if conn.execute("SELECT 1 FROM segments WHERE slug = ?", (s,)).fetchone():
        raise ValidationError(f"分群标识「{s}」已存在")
    active = {r["code"] for r in conn.execute("SELECT code FROM canonical_stores WHERE status='active'")}
    valid_codes = sorted({str(c or "").strip().upper() for c in (store_codes or []) if str(c or "").strip().upper() in active})
    desc_val = str(description or "").strip()[:200]
    color_val = str(color or "blue").strip()[:24] or "blue"
    now = config.now_beijing()
    with conn:
        conn.execute(
            """
            INSERT INTO segments(slug, name, category, description, color, is_system, sort_order, created_at, updated_at, created_by, updated_by)
            VALUES (?, ?, 'custom', ?, ?, 0, 100, ?, ?, ?, ?)
            """,
            (s, n, desc_val, color_val, now, now, actor, actor),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO segment_stores(segment_slug, store_code, added_at, added_by) VALUES (?, ?, ?, ?)",
            [(s, code, now, actor) for code in valid_codes],
        )
        _sync_manual_segment_to_user_cohort(
            conn,
            slug=s,
            name=n,
            description=desc_val,
            color=color_val,
            store_codes=valid_codes,
            now=now,
            actor=actor,
            owner_regions=owner_regions,
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="create_segment",
            target_type="segment",
            target_key=s,
            summary=f"新建门店分群「{n}」，包含 {len(valid_codes)} 家门店",
            diff={"name": n, "store_count": len(valid_codes)},
            ts=now,
        )
    res = next(item for item in list_segments(conn) if item["slug"] == s)
    _notify_segment_updated(res["name"], actor=actor, entity_type="store", slug=res["slug"])
    return res


def update_segment(
    conn: sqlite3.Connection,
    *,
    slug: str,
    name: str | None = None,
    description: str | None = None,
    color: str | None = None,
    store_codes: list[str] | None = None,
    actor: str = "admin",
    actor_role: str = "admin",
) -> dict[str, Any]:
    s = str(slug or "").strip().lower()
    row = conn.execute("SELECT * FROM segments WHERE slug = ?", (s,)).fetchone()
    if row is None:
        raise NotFoundError("未找到对应门店分群")
    if row["is_system"]:
        raise ValidationError("内置分群不允许手动修改")
    new_name = str(name if name is not None else row["name"]).strip()[:60]
    if not new_name:
        raise ValidationError("分群名称不能为空")
    new_desc = str(description if description is not None else row["description"]).strip()[:200]
    new_color = str(color if color is not None else row["color"]).strip()[:24] or "blue"
    now = config.now_beijing()
    with conn:
        conn.execute(
            "UPDATE segments SET name=?, description=?, color=?, updated_at=?, updated_by=? WHERE slug=?",
            (new_name, new_desc, new_color, now, actor, s),
        )
        if store_codes is not None:
            active = {r["code"] for r in conn.execute("SELECT code FROM canonical_stores WHERE status='active'")}
            valid_codes = sorted({str(c or "").strip().upper() for c in store_codes if str(c or "").strip().upper() in active})
            conn.execute("DELETE FROM segment_stores WHERE segment_slug = ?", (s,))
            conn.executemany(
                "INSERT OR IGNORE INTO segment_stores(segment_slug, store_code, added_at, added_by) VALUES (?, ?, ?, ?)",
                [(s, code, now, actor) for code in valid_codes],
            )
        else:
            valid_codes = [
                str(r["store_code"])
                for r in conn.execute("SELECT store_code FROM segment_stores WHERE segment_slug = ?", (s,))
            ]
        _sync_manual_segment_to_user_cohort(
            conn,
            slug=s,
            name=new_name,
            description=new_desc,
            color=new_color,
            store_codes=valid_codes,
            now=now,
            actor=actor,
        )
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="update_segment",
            target_type="segment",
            target_key=s,
            summary=f"更新门店分群「{new_name}」",
            diff={"name": new_name, "store_codes_updated": store_codes is not None},
            ts=now,
        )
    res = next(item for item in list_segments(conn) if item["slug"] == s)
    _notify_segment_updated(res["name"], actor=actor, entity_type="store", slug=res["slug"])
    return res


def _notify_segment_updated(
    segment_name: str,
    *,
    actor: str = "",
    entity_type: str = "store",
    slug: str = "",
) -> None:
    try:
        from urllib.parse import quote as _quote
        from lanxin_auth.lanclaw import NotifyConfigStore, dispatch_rule_to_recipients, is_lanclaw_enabled

        rf = config.notify_rules_path()
        engine.purge_legacy_group_assignment_notify_rules(rf)
        if not is_lanclaw_enabled():
            return
        hc_store = NotifyConfigStore("groups", rf)
        actor_label = engine.resolve_actor_name(actor) or "管理员"
        et = str(entity_type or "store").strip().lower()
        if et not in ("store", "person", "vehicle"):
            et = "store"
        label_map = {"store": "查看门店分群", "person": "查看车主分群", "vehicle": "查看车辆分群"}
        base = config.public_base_url()
        action_url = f"{base}/segments/cohorts?entity_type={et}"
        if slug:
            action_url = f"{action_url}&cohort_id={_quote(str(slug).strip())}"
        action_label = label_map[et]
        entity_url = f"{base}/segments/entities" if et == "store" else f"{base}/segments/entities?entity={et}"
        card_buttons = [
            {"label": action_label, "url": action_url, "type": "primary"},
            {"label": "查看实体管理", "url": entity_url, "type": "default"},
        ]
        seen_rule_ids: set[str] = set()
        for trig_key in ("segment_changed", "segment_updated"):
            for rule in hc_store.active_rules_for_trigger(trig_key):
                rid = str(rule.get("id") or "")
                if rid in seen_rule_ids:
                    continue
                seen_rule_ids.add(rid)
                engine._dispatch_with_action_link(
                    dispatch_rule_to_recipients,
                    hc_store,
                    rule,
                    context={"分群名称": segment_name, "操作人": actor_label},
                    recipients=engine._load_directory_recipients(),
                    biz_key=f"segment-update:{segment_name}",
                    action_url=action_url,
                    action_label=action_label,
                    event_type="segment_changed",
                    buttons=card_buttons,
                )
    except Exception:  # noqa: BLE001
        pass


def delete_segment(
    conn: sqlite3.Connection,
    *,
    slug: str,
    actor: str = "admin",
    actor_role: str = "admin",
) -> None:
    s = str(slug or "").strip().lower()
    row = conn.execute("SELECT * FROM segments WHERE slug = ?", (s,)).fetchone()
    if row is None:
        raise NotFoundError("未找到对应门店分群")
    if row["is_system"]:
        raise ValidationError("内置分群不允许删除")
    now = config.now_beijing()
    with conn:
        conn.execute("DELETE FROM segments WHERE slug = ?", (s,))
        conn.execute("DELETE FROM user_cohorts WHERE id = ? AND entity_type = 'store' AND cohort_mode = 'manual'", (s,))
        db.log_audit(
            conn,
            actor=actor,
            actor_role=actor_role,
            action="delete_segment",
            target_type="segment",
            target_key=s,
            summary=f"删除门店分群「{row['name']}」",
            diff={"name": row["name"]},
            ts=now,
        )


def owner_stats(
    conn: sqlite3.Connection,
    *,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None and not allowed_list:
        return {
            "total": 0,
            "vehicles_total": 0,
            "vehicles_delivered": 0,
            "vehicles_unassigned": 0,
            "vehicles_abnormal": 0,
            "by_type": {},
            "by_customer_type": {},
            "by_ewid_source": {},
            "ewid_linked": 0,
            "by_vip": {},
            "vip_total": 0,
            "test_drive_vehicles": 0,
            "by_series": {},
            "by_aftersales_series": {},
            "by_channel": {},
            "by_region": {},
            "by_role": {},
            "in_group": 0,
            "with_store": 0,
            "last_dms_sync_at": db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", ""),
            "csv_stats": {},
        }
    if allowed_list is None:
        op_where, op_params = "1=1", []
        v_where, v_params = "1=1", []
    else:
        ph = ",".join("?" for _ in allowed_list)
        op_where = (
            f"(UPPER(ifnull(primary_store_code, '')) IN ({ph}) "
            f"OR EXISTS (SELECT 1 FROM owner_vehicles ov JOIN vehicle_attribution v ON v.vin = ov.vin "
            f"WHERE ov.owner_id = owner_profiles.owner_id AND UPPER(ifnull(v.target_code, '')) IN ({ph})))"
        )
        op_params = [*allowed_list, *allowed_list]
        v_where = f"UPPER(ifnull(target_code, '')) IN ({ph})"
        v_params = list(allowed_list)

    by_type = {r[0]: int(r[1]) for r in conn.execute(f"SELECT owner_type, COUNT(*) FROM owner_profiles WHERE {op_where} GROUP BY owner_type", op_params)}
    by_customer_type = {
        (r[0] or "个人"): int(r[1])
        for r in conn.execute(f"SELECT customer_type, COUNT(*) FROM owner_profiles WHERE {op_where} GROUP BY customer_type ORDER BY 2 DESC", op_params)
    }
    by_ewid = {r[0]: int(r[1]) for r in conn.execute(f"SELECT ewid_source, COUNT(*) FROM owner_profiles WHERE {op_where} GROUP BY ewid_source", op_params)}
    by_vip = {
        r[0]: int(r[1])
        for r in conn.execute(
            f"SELECT vip_level, COUNT(*) FROM owner_profiles WHERE {op_where} AND vip_level != '' "
            "GROUP BY vip_level ORDER BY CASE vip_level WHEN 'S' THEN 1 WHEN 'A' THEN 2 WHEN 'B' THEN 3 ELSE 9 END",
            op_params,
        )
    }
    by_series = {
        r[0] or "未标注": int(r[1])
        for r in conn.execute(
            f"SELECT series, COUNT(*) FROM vehicle_attribution "
            f"WHERE {v_where} AND series != '' AND data_type NOT IN ('试驾车', '质检') GROUP BY series ORDER BY 2 DESC",
            v_params,
        )
    }
    by_aftersales_series = {
        r[0] or "未标注": int(r[1])
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(aftersales_series, ''), series) AS as_ser, COUNT(*) "
            f"FROM vehicle_attribution WHERE {v_where} "
            "AND COALESCE(NULLIF(aftersales_series, ''), series) != '' AND data_type NOT IN ('试驾车', '质检') "
            "GROUP BY as_ser ORDER BY 2 DESC",
            v_params,
        )
    }
    by_channel = {
        r[0] or "未标注": int(r[1])
        for r in conn.execute(
            f"SELECT sales_channel, COUNT(*) FROM vehicle_attribution WHERE {v_where} AND sales_channel != '' GROUP BY sales_channel ORDER BY 2 DESC",
            v_params,
        )
    }
    by_region = {
        r[0]: int(r[1])
        for r in conn.execute(
            f"SELECT primary_region, COUNT(*) FROM owner_profiles WHERE {op_where} AND primary_region != '' GROUP BY primary_region ORDER BY 2 DESC",
            op_params,
        )
    }
    if allowed_list is None:
        by_role = {
            r[0]: int(r[1])
            for r in conn.execute("SELECT role, COUNT(DISTINCT owner_id) FROM owner_vehicles GROUP BY role")
        }
    else:
        by_role = {
            r[0]: int(r[1])
            for r in conn.execute(
                f"SELECT ov.role, COUNT(DISTINCT ov.owner_id) FROM owner_vehicles ov "
                f"JOIN vehicle_attribution v ON v.vin = ov.vin WHERE UPPER(ifnull(v.target_code, '')) IN ({','.join('?' for _ in allowed_list)}) GROUP BY ov.role",
                allowed_list,
            )
        }
    vehicles_total = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where}", v_params).fetchone()[0])
    vehicles_delivered = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND delivery_date != ''", v_params).fetchone()[0])
    vehicles_unassigned = int(
        conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND owner_id = '' AND user_id = ''", v_params).fetchone()[0]
    )
    vehicles_abnormal = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND abnormal_tag != ''", v_params).fetchone()[0])
    test_drive_vehicles = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND data_type IN ('试驾车', '质检')", v_params).fetchone()[0])
    csv_stats_raw = db.get_meta(conn, "owner_csv_stats", "{}")
    try:
        csv_stats = json.loads(csv_stats_raw) if csv_stats_raw else {}
    except ValueError:
        csv_stats = {}
    return {
        "total": sum(by_type.values()),
        "vehicles_total": vehicles_total,
        "vehicles_delivered": vehicles_delivered,
        "vehicles_unassigned": vehicles_unassigned,
        "vehicles_abnormal": vehicles_abnormal,
        "by_type": by_type,
        "by_customer_type": by_customer_type,
        "by_ewid_source": by_ewid,
        "ewid_linked": sum(v for k, v in by_ewid.items() if k != "none"),
        "by_vip": by_vip,
        "vip_total": sum(by_vip.values()),
        "test_drive_vehicles": test_drive_vehicles,
        "by_series": by_series,
        "by_aftersales_series": by_aftersales_series,
        "by_channel": by_channel,
        "by_region": by_region,
        "by_role": by_role,
        "in_group": int(conn.execute(f"SELECT COUNT(*) FROM owner_profiles WHERE {op_where} AND linked_group_count > 0", op_params).fetchone()[0]),
        "with_store": int(conn.execute(f"SELECT COUNT(*) FROM owner_profiles WHERE {op_where} AND primary_store_code IS NOT NULL", op_params).fetchone()[0]),
        "last_dms_sync_at": db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", ""),
        "csv_stats": csv_stats,
    }


def _owner_filter_where(
    *,
    owner_type: str = "",
    customer_type: str = "",
    role: str = "",
    ewid: str = "",
    vip_level: str = "",
    region: str = "",
    store_code: str = "",
    series: str = "",
    channel: str = "",
    in_group: str = "all",
    q: str = "",
    allowed_store_codes: Iterable[str] | None = None,
) -> tuple[str, list[Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None:
        if not allowed_list:
            return "1=0", []
        ph = ",".join("?" for _ in allowed_list)
        clauses.append(
            f"(UPPER(ifnull(primary_store_code, '')) IN ({ph}) "
            f"OR EXISTS (SELECT 1 FROM owner_vehicles ov JOIN vehicle_attribution v ON v.vin = ov.vin "
            f"WHERE ov.owner_id = owner_profiles.owner_id AND UPPER(ifnull(v.target_code, '')) IN ({ph})))"
        )
        params.extend([*allowed_list, *allowed_list])
    if owner_type in ("personal", "multi_car", "fleet", "test_drive", "unlinked"):
        clauses.append("owner_type = ?")
        params.append(owner_type)
    if customer_type in ("个人", "企业"):
        clauses.append("customer_type = ?")
        params.append(customer_type)
    if role in ("owner_user", "owner", "user"):
        clauses.append(
            "(EXISTS (SELECT 1 FROM owner_vehicles ov WHERE ov.owner_id = owner_profiles.owner_id AND ov.role = ?) "
            "OR relation_roles_json LIKE ?)"
        )
        params.extend([role, f'%"{role}"%'])
    if ewid == "linked":
        clauses.append("ewid_source != 'none'")
    elif ewid == "none":
        clauses.append("ewid_source = 'none'")
    elif ewid in ("csv", "phone_match", "both"):
        clauses.append("ewid_source = ?")
        params.append(ewid)
    if vip_level == "any":
        clauses.append("vip_level != ''")
    elif vip_level in ("S", "A", "B"):
        clauses.append("vip_level = ?")
        params.append(vip_level)
    if region:
        clauses.append("primary_region = ?")
        params.append(region.strip())
    if store_code:
        clauses.append("primary_store_code = ?")
        params.append(store_code.strip())
    if series:
        s_clean = series.strip()
        clauses.append(
            "(series_json LIKE ? OR EXISTS ("
            "SELECT 1 FROM owner_vehicles ov JOIN vehicle_attribution v ON v.vin = ov.vin "
            "WHERE ov.owner_id = owner_profiles.owner_id AND (v.series = ? OR v.aftersales_series = ?)))"
        )
        params.extend([f'%"{s_clean}"%', s_clean, s_clean])
    if channel:
        clauses.append("channels_json LIKE ?")
        params.append(f'%"{channel.strip()}"%')
    if in_group == "1":
        clauses.append("linked_group_count > 0")
    elif in_group == "0":
        clauses.append("linked_group_count = 0")
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            "("
            "owner_id LIKE ? OR customer_name LIKE ? OR name_masked LIKE ? "
            "OR phone LIKE ? OR address LIKE ? OR city_region LIKE ? "
            "OR primary_store_name LIKE ? OR external_userids_json LIKE ? OR vip_attr LIKE ? "
            "OR EXISTS ("
            "SELECT 1 FROM owner_vehicles ov JOIN vehicle_attribution v ON v.vin = ov.vin "
            "WHERE ov.owner_id = owner_profiles.owner_id "
            "AND (v.vin LIKE ? OR v.plate LIKE ? OR v.model LIKE ? OR v.sale_model LIKE ? "
            "OR v.base_model LIKE ? OR v.series LIKE ? OR v.own_store_name LIKE ? "
            "OR v.delivery_store_name LIKE ?)"
            "))"
        )
        params.extend([like] * 17)
    return " AND ".join(clauses), params


def list_owners(
    conn: sqlite3.Connection,
    *,
    owner_type: str = "",
    customer_type: str = "",
    role: str = "",
    ewid: str = "",
    vip_level: str = "",
    region: str = "",
    store_code: str = "",
    series: str = "",
    channel: str = "",
    in_group: str = "all",
    q: str = "",
    page: int = 1,
    size: int = 50,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    where, params = _owner_filter_where(
        owner_type=owner_type,
        customer_type=customer_type,
        role=role,
        ewid=ewid,
        vip_level=vip_level,
        region=region,
        store_code=store_code,
        series=series,
        channel=channel,
        in_group=in_group,
        q=q,
        allowed_store_codes=allowed_store_codes,
    )
    total = int(conn.execute(f"SELECT COUNT(*) FROM owner_profiles WHERE {where}", params).fetchone()[0])
    page = max(1, int(page))
    size = max(1, min(200, int(size)))
    offset = (page - 1) * size
    rows = []
    for r in conn.execute(
        f"""
        SELECT owner_id, customer_name, phone, address, name_masked,
               external_userids_json, ewid_source,
               in_user_csv, vehicle_count, owner_type, vip_level, vip_attr,
               series_json, channels_json, primary_store_code, primary_store_name,
               primary_region, linked_group_count,
               customer_type, gender, customer_attr, id_type, city_region,
               relation_roles_json, first_delivery_date, latest_delivery_date,
               active_vehicle_count, test_drive_vehicle_count, abnormal_tags_json,
               data_source, updated_at
        FROM owner_profiles
        WHERE {where}
        ORDER BY latest_delivery_date DESC, vehicle_count DESC, owner_id
        LIMIT ? OFFSET ?
        """,
        [*params, size, offset],
    ):
        d = dict(r)
        full_name = privacy.mask_sensitive_text(str(d.get("customer_name") or d.get("name_masked") or "").strip())
        masked_phone = privacy.mask_phone(d.get("phone") or "")
        d["customer_name"] = full_name
        d["owner_name"] = full_name
        d["name_masked"] = full_name
        d["phone"] = masked_phone
        d["phone_masked"] = masked_phone
        d["address"] = privacy.mask_sensitive_text(str(d.get("address") or "").strip())
        d["city_region"] = privacy.mask_sensitive_text(str(d.get("city_region") or "").strip())
        d["customer_attr"] = privacy.mask_sensitive_text(str(d.get("customer_attr") or "").strip())
        d["vip_attr"] = privacy.mask_sensitive_text(str(d.get("vip_attr") or "").strip())
        d["primary_store_name"] = privacy.mask_sensitive_text(str(d.get("primary_store_name") or "").strip())
        for jf, key in (
            ("external_userids_json", "external_userids"),
            ("series_json", "series"),
            ("channels_json", "channels"),
            ("relation_roles_json", "relation_roles"),
            ("abnormal_tags_json", "abnormal_tags"),
        ):
            try:
                d[key] = json.loads(d.get(jf) or "[]")
            except ValueError:
                d[key] = []
        d["abnormal_tags"] = [privacy.mask_sensitive_text(t) for t in d["abnormal_tags"]]
        d["abnormal_tags_json"] = json.dumps(d["abnormal_tags"], ensure_ascii=False)
        d["role_labels"] = [OWNER_ROLE_LABEL.get(rl, rl) for rl in d["relation_roles"]]
        d["ewid_linked"] = d.get("ewid_source", "none") != "none"
        d["vehicles_preview"] = []
        rows.append(d)

    # 批量补齐当前页每名客户的代表车牌/车型/VIN 预览（单次查询，零 N+1）
    if rows:
        oids = [r["owner_id"] for r in rows]
        ph = ",".join("?" for _ in oids)
        previews: dict[str, list[dict[str, str]]] = defaultdict(list)
        for vr in conn.execute(
            f"""
            SELECT ov.owner_id, ov.role, ov.is_non_customer, v.vin, v.plate,
                   v.aftersales_series, v.series, v.model, v.delivery_date
            FROM owner_vehicles ov
            JOIN vehicle_attribution v ON v.vin = ov.vin
            WHERE ov.owner_id IN ({ph})
            ORDER BY ov.is_non_customer ASC, v.delivery_date DESC, v.vin ASC
            """,
            oids,
        ):
            bucket = previews[str(vr["owner_id"])]
            if len(bucket) < 3:
                bucket.append({
                    "vin": str(vr["vin"] or ""),
                    "plate": str(vr["plate"] or ""),
                    "series": str(vr["series"] or vr["aftersales_series"] or ""),
                    "model": str(vr["model"] or ""),
                    "delivery_date": str(vr["delivery_date"] or ""),
                    "role": str(vr["role"] or ""),
                    "role_label": OWNER_ROLE_LABEL.get(str(vr["role"] or ""), ""),
                })
        for row in rows:
            row["vehicles_preview"] = previews.get(row["owner_id"], [])

    return {"total": total, "page": page, "size": size, "rows": rows}


def _enrich_linked_groups(
    conn: sqlite3.Connection,
    raw_groups: list[dict[str, Any]],
    *,
    wechat_base_url: str = "",
) -> list[dict[str, Any]]:
    """补齐群主姓名与企微群详情跳转链接（绝不在外部返回原始 room_id 字段）。"""
    rids = sorted({str(g.get("room_id") or "").strip() for g in raw_groups if isinstance(g, dict) and g.get("room_id")})
    ga_meta: dict[str, dict[str, Any]] = {}
    if rids:
        ph = ",".join("?" for _ in rids)
        for gr in conn.execute(
            f"SELECT room_id, group_name, target_code, target_name, owner_name, in_robot FROM group_assignments WHERE room_id IN ({ph})",
            rids,
        ):
            ga_meta[str(gr["room_id"])] = dict(gr)
    base = str(wechat_base_url or "").strip().rstrip("/")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for g in raw_groups:
        if not isinstance(g, dict):
            continue
        rid = str(g.get("room_id") or "").strip()
        dedup_key = rid or f"{g.get('group_name', '')}:{g.get('target_name', '')}"
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        gm = ga_meta.get(rid) or {}
        item: dict[str, Any] = {
            "group_name": privacy.mask_sensitive_text(str(gm.get("group_name") or g.get("group_name") or "未命名客户群")),
            "target_code": str(gm.get("target_code") or g.get("target_code") or "").strip().upper(),
            "target_name": privacy.mask_sensitive_text(str(gm.get("target_name") or g.get("target_name") or "")),
            "owner_name": privacy.mask_sensitive_text(str(gm.get("owner_name") or g.get("owner_name") or "")),
            "in_robot": bool(gm.get("in_robot") if "in_robot" in gm else g.get("in_robot")),
        }
        if base and rid:
            item["group_url"] = f"{base}/group/{quote(rid, safe='')}"
        out.append(item)
    return out


def get_owner_detail(
    conn: sqlite3.Connection,
    owner_id: str,
    *,
    wechat_base_url: str = "",
) -> dict[str, Any]:
    oid = str(owner_id or "").strip()
    if not oid:
        raise NotFoundError("未找到对应车主档案")
    row = conn.execute(
        """
        SELECT owner_id, customer_name, phone, address, name_masked,
               external_userids_json, ewid_source,
               in_user_csv, vehicle_count, owner_type, vip_level, vip_attr,
               series_json, channels_json, primary_store_code, primary_store_name,
               primary_region, linked_group_count, linked_groups_json,
               customer_type, gender, customer_attr, id_type, city_region,
               relation_roles_json, first_delivery_date, latest_delivery_date,
               active_vehicle_count, test_drive_vehicle_count, abnormal_tags_json,
               data_source, updated_at
        FROM owner_profiles
        WHERE owner_id = ?
        """,
        (oid,),
    ).fetchone()
    if row is None:
        raise NotFoundError("未找到对应车主档案")

    d = dict(row)
    full_name = privacy.mask_sensitive_text(str(d.get("customer_name") or d.get("name_masked") or "").strip())
    masked_phone = privacy.mask_phone(d.get("phone") or "")
    d["customer_name"] = full_name
    d["owner_name"] = full_name
    d["name_masked"] = full_name
    d["phone"] = masked_phone
    d["phone_masked"] = masked_phone
    d["address"] = privacy.mask_sensitive_text(str(d.get("address") or "").strip())
    d["city_region"] = privacy.mask_sensitive_text(str(d.get("city_region") or "").strip())
    d["customer_attr"] = privacy.mask_sensitive_text(str(d.get("customer_attr") or "").strip())
    d["vip_attr"] = privacy.mask_sensitive_text(str(d.get("vip_attr") or "").strip())
    d["primary_store_name"] = privacy.mask_sensitive_text(str(d.get("primary_store_name") or "").strip())
    for jf, key in (
        ("external_userids_json", "external_userids"),
        ("series_json", "series"),
        ("channels_json", "channels"),
        ("relation_roles_json", "relation_roles"),
        ("abnormal_tags_json", "abnormal_tags"),
    ):
        try:
            d[key] = json.loads(d.get(jf) or "[]")
        except ValueError:
            d[key] = []
    d["abnormal_tags"] = [privacy.mask_sensitive_text(t) for t in d["abnormal_tags"]]
    d["abnormal_tags_json"] = json.dumps(d["abnormal_tags"], ensure_ascii=False)
    d["owner_type_label"] = OWNER_TYPE_LABEL.get(d.get("owner_type") or "", d.get("owner_type") or "")
    d["role_labels"] = [OWNER_ROLE_LABEL.get(rl, rl) for rl in d["relation_roles"]]
    d["ewid_linked"] = d.get("ewid_source", "none") != "none"

    # 解析服务群列表（剥离 room_id 字段，仅输出业务群名、归属门店、群主姓名及可选跳转链接）
    raw_groups: list[Any] = []
    try:
        raw_groups = json.loads(d.get("linked_groups_json") or "[]")
    except ValueError:
        raw_groups = []
    d["linked_groups"] = _enrich_linked_groups(
        conn,
        [g for g in raw_groups if isinstance(g, dict)],
        wechat_base_url=wechat_base_url,
    )
    d.pop("linked_groups_json", None)

    # 查询关联的全部车辆完整档案（优先走 owner_vehicles 多对多关系表，兼容旧数据直查 vehicle_attribution）
    veh_rows = list(
        conn.execute(
            """
            SELECT ov.role, ov.is_non_customer, v.vin, v.plate, v.brand,
                   v.aftersales_series, v.series, v.model, v.base_model, v.sale_model,
                   v.body_color, v.production_date, v.delivery_date, v.relation_created_at,
                   v.sales_channel, v.data_type, v.vip_level, v.vip_attr, v.abnormal_tag,
                   v.own_store_code, v.own_store_name, v.delivery_store_code, v.delivery_store_name,
                   v.owner_name, v.user_name, v.owner_phone, v.user_phone,
                   v.owner_name_masked, v.user_name_masked, v.target_code,
                   ifnull(s.name, '') AS target_name, ifnull(s.region, '') AS target_region
            FROM owner_vehicles ov
            JOIN vehicle_attribution v ON v.vin = ov.vin
            LEFT JOIN canonical_stores s ON s.code = v.target_code
            WHERE ov.owner_id = ?
            ORDER BY ov.is_non_customer ASC, v.delivery_date DESC, v.vin ASC
            """,
            (oid,),
        )
    )
    if not veh_rows:
        veh_rows = list(
            conn.execute(
                """
                SELECT CASE
                         WHEN v.owner_id = ? AND v.user_id = ? THEN 'owner_user'
                         WHEN v.owner_id = ? THEN 'owner'
                         ELSE 'user'
                       END AS role,
                       CASE WHEN v.data_type IN ('试驾车', '质检') THEN 1 ELSE 0 END AS is_non_customer,
                       v.vin, v.plate, v.brand,
                       v.aftersales_series, v.series, v.model, v.base_model, v.sale_model,
                       v.body_color, v.production_date, v.delivery_date, v.relation_created_at,
                       v.sales_channel, v.data_type, v.vip_level, v.vip_attr, v.abnormal_tag,
                       v.own_store_code, v.own_store_name, v.delivery_store_code, v.delivery_store_name,
                       v.owner_name, v.user_name, v.owner_phone, v.user_phone,
                       v.owner_name_masked, v.user_name_masked, v.target_code,
                       ifnull(s.name, '') AS target_name, ifnull(s.region, '') AS target_region
                FROM vehicle_attribution v
                LEFT JOIN canonical_stores s ON s.code = v.target_code
                WHERE v.owner_id = ? OR v.user_id = ?
                ORDER BY is_non_customer ASC, v.delivery_date DESC, v.vin ASC
                """,
                (oid, oid, oid, oid, oid),
            )
        )

    vehicles: list[dict[str, Any]] = []
    for vr in veh_rows:
        vd = dict(vr)
        oname = privacy.mask_sensitive_text(str(vd.get("owner_name") or vd.get("owner_name_masked") or "").strip())
        uname = privacy.mask_sensitive_text(str(vd.get("user_name") or vd.get("user_name_masked") or "").strip())
        vd["owner_name"] = oname
        vd["user_name"] = uname
        vd["owner_name_masked"] = oname
        vd["user_name_masked"] = uname
        vd["owner_phone"] = privacy.mask_phone(vd.get("owner_phone") or "")
        vd["user_phone"] = privacy.mask_phone(vd.get("user_phone") or "")
        vd["vip_attr"] = privacy.mask_sensitive_text(str(vd.get("vip_attr") or "").strip())
        vd["abnormal_tag"] = privacy.mask_sensitive_text(str(vd.get("abnormal_tag") or "").strip())
        vd["own_store_name"] = privacy.mask_sensitive_text(str(vd.get("own_store_name") or "").strip())
        vd["delivery_store_name"] = privacy.mask_sensitive_text(str(vd.get("delivery_store_name") or "").strip())
        vd["target_name"] = privacy.mask_sensitive_text(str(vd.get("target_name") or "").strip())
        vd["role_label"] = OWNER_ROLE_LABEL.get(str(vd.get("role") or ""), "")
        vd["is_non_customer"] = bool(vd.get("is_non_customer"))
        vehicles.append(vd)
    d["vehicles"] = vehicles
    return d


def export_owners_csv(
    conn: sqlite3.Connection,
    *,
    owner_type: str = "",
    customer_type: str = "",
    role: str = "",
    ewid: str = "",
    vip_level: str = "",
    region: str = "",
    store_code: str = "",
    series: str = "",
    channel: str = "",
    in_group: str = "all",
    q: str = "",
    max_rows: int = 50000,
    allowed_store_codes: Iterable[str] | None = None,
) -> str:
    """导出完整车主档案明细 CSV（UTF-8 BOM，包含完整客户姓名、联系电话、客户地址、车牌号与 VIN）。"""
    where, params = _owner_filter_where(
        owner_type=owner_type,
        customer_type=customer_type,
        role=role,
        ewid=ewid,
        vip_level=vip_level,
        region=region,
        store_code=store_code,
        series=series,
        channel=channel,
        in_group=in_group,
        q=q,
        allowed_store_codes=allowed_store_codes,
    )
    owner_rows = list(
        conn.execute(
            f"""
            SELECT owner_id, customer_name, name_masked, phone, address, city_region,
                   customer_type, gender, customer_attr, id_type,
                   owner_type, relation_roles_json, vip_level, vip_attr,
                   series_json, primary_store_name, primary_region, vehicle_count,
                   first_delivery_date, latest_delivery_date, ewid_source,
                   linked_group_count, abnormal_tags_json
            FROM owner_profiles
            WHERE {where}
            ORDER BY latest_delivery_date DESC, vehicle_count DESC, owner_id
            LIMIT ?
            """,
            [*params, max(1, min(100000, int(max_rows)))],
        )
    )
    vins_by_owner: dict[str, list[str]] = defaultdict(list)
    plates_by_owner: dict[str, list[str]] = defaultdict(list)
    if owner_rows:
        for vr in conn.execute(
            """
            SELECT ov.owner_id, v.vin, v.plate
            FROM owner_vehicles ov
            JOIN vehicle_attribution v ON v.vin = ov.vin
            ORDER BY ov.is_non_customer ASC, v.delivery_date DESC, v.vin ASC
            """
        ):
            oid = str(vr["owner_id"])
            if vr["vin"]:
                vins_by_owner[oid].append(str(vr["vin"]))
            if vr["plate"]:
                plates_by_owner[oid].append(str(vr["plate"]))

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow([
        "客户编号",
        "客户姓名",
        "联系电话",
        "客户地址",
        "所在省市",
        "客户性质",
        "性别",
        "客户属性",
        "证件类型",
        "车主类型",
        "关系角色",
        "VIP等级",
        "VIP属性",
        "车系",
        "车牌号",
        "VIN",
        "归属门店",
        "售后大区",
        "车辆数",
        "首车交付日期",
        "最近交付日期",
        "企微状态",
        "关联服务群数",
        "异常车辆标签",
    ])
    for r in owner_rows:
        oid = str(r["owner_id"])
        try:
            roles_zh = "、".join(OWNER_ROLE_LABEL.get(x, x) for x in json.loads(r["relation_roles_json"] or "[]"))
        except ValueError:
            roles_zh = ""
        try:
            series_zh = "、".join(json.loads(r["series_json"] or "[]"))
        except ValueError:
            series_zh = ""
        try:
            abnormal_zh = "、".join(json.loads(r["abnormal_tags_json"] or "[]"))
        except ValueError:
            abnormal_zh = ""
        writer.writerow([
            oid,
            privacy.mask_sensitive_text(r["customer_name"] or r["name_masked"]),
            privacy.mask_phone(r["phone"]),
            privacy.mask_sensitive_text(r["address"]),
            privacy.mask_sensitive_text(r["city_region"]),
            r["customer_type"] or "个人",
            r["gender"],
            privacy.mask_sensitive_text(r["customer_attr"]),
            r["id_type"],
            OWNER_TYPE_LABEL.get(r["owner_type"], r["owner_type"]),
            roles_zh,
            r["vip_level"],
            privacy.mask_sensitive_text(r["vip_attr"]),
            series_zh,
            "、".join(dict.fromkeys(plates_by_owner.get(oid, []))),
            "、".join(dict.fromkeys(vins_by_owner.get(oid, []))),
            privacy.mask_sensitive_text(r["primary_store_name"]),
            r["primary_region"],
            int(r["vehicle_count"] or 0),
            r["first_delivery_date"],
            r["latest_delivery_date"],
            "已关联企微" if r["ewid_source"] != "none" else "未关联",
            int(r["linked_group_count"] or 0),
            privacy.mask_sensitive_text(abnormal_zh),
        ])
    return buf.getvalue()


# ------------------------------------------------------------------ 车辆档案（车底表）与专属页面查询


def resolve_primary_owner_for_vin(conn: sqlite3.Connection, vin: str) -> str:
    """按 VIN 查找优先登记人（优先车主，其次用车人），无登记人返回空串。"""
    clean_vin = str(vin or "").strip().upper()
    if not clean_vin:
        return ""
    row = conn.execute(
        "SELECT owner_id, user_id FROM vehicle_attribution WHERE vin = ?",
        (clean_vin,),
    ).fetchone()
    if row is not None:
        oid = str(row["owner_id"] or "").strip()
        uid = str(row["user_id"] or "").strip()
        for cand in (oid, uid):
            if cand and conn.execute("SELECT 1 FROM owner_profiles WHERE owner_id = ?", (cand,)).fetchone():
                return cand
        if oid or uid:
            return oid or uid
    ov = conn.execute(
        """
        SELECT owner_id FROM owner_vehicles
        WHERE vin = ?
        ORDER BY CASE role WHEN 'owner_user' THEN 0 WHEN 'owner' THEN 1 ELSE 2 END, owner_id
        LIMIT 1
        """,
        (clean_vin,),
    ).fetchone()
    return str(ov["owner_id"] or "").strip() if ov else ""


def vehicle_stats(
    conn: sqlite3.Connection,
    *,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None and not allowed_list:
        return {
            "total": 0,
            "delivered": 0,
            "test_drive": 0,
            "unassigned": 0,
            "with_store": 0,
            "abnormal": 0,
            "vip_total": 0,
            "by_vip": {},
            "by_aftersales_series": {},
            "by_series": {},
            "by_data_type": {},
            "by_region": {},
            "in_group": 0,
            "last_dms_sync_at": db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", ""),
        }
    if allowed_list is None:
        v_where, v_params = "1=1", []
        va_where = "1=1"
    else:
        ph = ",".join("?" for _ in allowed_list)
        v_where = f"UPPER(ifnull(target_code, '')) IN ({ph})"
        va_where = f"UPPER(ifnull(v.target_code, '')) IN ({ph})"
        v_params = list(allowed_list)

    total = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where}", v_params).fetchone()[0])
    delivered = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND delivery_date != ''", v_params).fetchone()[0])
    test_drive = int(
        conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND data_type IN ('试驾车', '质检')", v_params).fetchone()[0]
    )
    unassigned = int(
        conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND owner_id = '' AND user_id = ''", v_params).fetchone()[0]
    )
    with_store = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND target_code IS NOT NULL", v_params).fetchone()[0])
    abnormal = int(conn.execute(f"SELECT COUNT(*) FROM vehicle_attribution WHERE {v_where} AND abnormal_tag != ''", v_params).fetchone()[0])
    by_vip = {
        r[0]: int(r[1])
        for r in conn.execute(
            f"SELECT vip_level, COUNT(*) FROM vehicle_attribution WHERE {v_where} AND vip_level != '' "
            "GROUP BY vip_level ORDER BY CASE vip_level WHEN 'S' THEN 1 WHEN 'A' THEN 2 WHEN 'B' THEN 3 ELSE 9 END",
            v_params,
        )
    }
    by_aftersales_series = {
        r[0] or "未标注": int(r[1])
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(aftersales_series, ''), series) AS as_ser, COUNT(*) "
            f"FROM vehicle_attribution WHERE {v_where} "
            "AND COALESCE(NULLIF(aftersales_series, ''), series) != '' "
            "GROUP BY as_ser ORDER BY 2 DESC",
            v_params,
        )
    }
    by_series = {
        r[0] or "未标注": int(r[1])
        for r in conn.execute(
            f"SELECT series, COUNT(*) FROM vehicle_attribution WHERE {v_where} AND series != '' GROUP BY series ORDER BY 2 DESC",
            v_params,
        )
    }
    by_data_type = {
        (r[0] or "未标注"): int(r[1])
        for r in conn.execute(
            f"SELECT data_type, COUNT(*) FROM vehicle_attribution WHERE {v_where} GROUP BY data_type ORDER BY 2 DESC",
            v_params,
        )
    }
    by_region = {
        r[0]: int(r[1])
        for r in conn.execute(
            f"""
            SELECT s.region, COUNT(*)
            FROM vehicle_attribution v
            JOIN canonical_stores s ON s.code = v.target_code
            WHERE {va_where} AND s.region != ''
            GROUP BY s.region
            ORDER BY 2 DESC
            """,
            v_params,
        )
    }
    in_group = int(
        conn.execute(
            f"""
            SELECT COUNT(DISTINCT v.vin)
            FROM vehicle_attribution v
            WHERE {va_where} AND EXISTS (
                SELECT 1 FROM owner_profiles op
                WHERE op.linked_group_count > 0
                  AND (op.owner_id = v.owner_id OR op.owner_id = v.user_id)
            )
            """,
            v_params,
        ).fetchone()[0]
    )
    return {
        "total": total,
        "delivered": delivered,
        "test_drive": test_drive,
        "unassigned": unassigned,
        "with_store": with_store,
        "abnormal": abnormal,
        "vip_total": sum(by_vip.values()),
        "by_vip": by_vip,
        "by_aftersales_series": by_aftersales_series,
        "by_series": by_series,
        "by_data_type": by_data_type,
        "by_region": by_region,
        "in_group": in_group,
        "last_dms_sync_at": db.get_meta(conn, "owners_dms_synced_at", "") or db.get_meta(conn, "last_sync_at", ""),
    }


def _vehicle_filter_where(
    *,
    region: str = "",
    store_code: str = "",
    series: str = "",
    model: str = "",
    data_type: str = "",
    vip_level: str = "",
    delivered: str = "",
    in_group: str = "all",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    allowed_store_codes: Iterable[str] | None = None,
) -> tuple[str, list[Any]]:
    clauses = ["1=1"]
    params: list[Any] = []
    allowed_list = _normalize_allowed_codes(allowed_store_codes)
    if allowed_list is not None:
        if not allowed_list:
            return "1=0", []
        ph = ",".join("?" for _ in allowed_list)
        clauses.append(f"UPPER(ifnull(v.target_code, '')) IN ({ph})")
        params.extend(allowed_list)
    if region:
        clauses.append("ifnull(s.region, '') = ?")
        params.append(region.strip())
    if store_code:
        clauses.append("ifnull(v.target_code, '') = ?")
        params.append(store_code.strip())
    if series:
        s_clean = series.strip()
        clauses.append("(v.series = ? OR v.aftersales_series = ?)")
        params.extend([s_clean, s_clean])
    if model:
        m_clean = model.strip()
        clauses.append("(v.model = ? OR v.base_model = ? OR v.sale_model = ?)")
        params.extend([m_clean, m_clean, m_clean])
    if data_type == "unassigned":
        clauses.append("v.owner_id = '' AND v.user_id = ''")
    elif data_type == "non_customer":
        clauses.append("v.data_type IN ('试驾车', '质检')")
    elif data_type:
        clauses.append("v.data_type = ?")
        params.append(data_type.strip())
    if vip_level == "any":
        clauses.append("v.vip_level != ''")
    elif vip_level in ("S", "A", "B"):
        clauses.append("v.vip_level = ?")
        params.append(vip_level)
    if delivered == "1":
        clauses.append("v.delivery_date != ''")
    elif delivered == "0":
        clauses.append("v.delivery_date = ''")
    if in_group == "1":
        clauses.append(
            "EXISTS (SELECT 1 FROM owner_profiles op WHERE op.linked_group_count > 0 "
            "AND (op.owner_id = v.owner_id OR op.owner_id = v.user_id))"
        )
    elif in_group == "0":
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM owner_profiles op WHERE op.linked_group_count > 0 "
            "AND (op.owner_id = v.owner_id OR op.owner_id = v.user_id))"
        )
    if date_from:
        clauses.append("v.delivery_date != '' AND v.delivery_date >= ?")
        params.append(date_from.strip()[:10])
    if date_to:
        clauses.append("v.delivery_date != '' AND v.delivery_date <= ?")
        params.append(date_to.strip()[:10])
    if q:
        like = f"%{q.strip()}%"
        clauses.append(
            "("
            "v.vin LIKE ? OR v.plate LIKE ? OR v.model LIKE ? OR v.base_model LIKE ? "
            "OR v.sale_model LIKE ? OR v.series LIKE ? OR v.aftersales_series LIKE ? "
            "OR v.owner_id LIKE ? OR v.user_id LIKE ? OR v.owner_name LIKE ? OR v.user_name LIKE ? "
            "OR v.owner_phone LIKE ? OR v.user_phone LIKE ? OR v.own_store_name LIKE ? "
            "OR v.delivery_store_name LIKE ? OR ifnull(s.name, '') LIKE ? "
            "OR ifnull(op_o.customer_name, '') LIKE ? OR ifnull(op_u.customer_name, '') LIKE ? "
            "OR ifnull(op_o.phone, '') LIKE ? OR ifnull(op_u.phone, '') LIKE ?"
            ")"
        )
        params.extend([like] * 20)
    return " AND ".join(clauses), params


def list_vehicles(
    conn: sqlite3.Connection,
    *,
    region: str = "",
    store_code: str = "",
    series: str = "",
    model: str = "",
    data_type: str = "",
    vip_level: str = "",
    delivered: str = "",
    in_group: str = "all",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    page: int = 1,
    size: int = 50,
    allowed_store_codes: Iterable[str] | None = None,
) -> dict[str, Any]:
    where, params = _vehicle_filter_where(
        region=region,
        store_code=store_code,
        series=series,
        model=model,
        data_type=data_type,
        vip_level=vip_level,
        delivered=delivered,
        in_group=in_group,
        date_from=date_from,
        date_to=date_to,
        q=q,
        allowed_store_codes=allowed_store_codes,
    )
    from_sql = """
        FROM vehicle_attribution v
        LEFT JOIN canonical_stores s ON s.code = v.target_code
        LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
        LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
    """
    total = int(conn.execute(f"SELECT COUNT(*) {from_sql} WHERE {where}", params).fetchone()[0])
    page = max(1, int(page))
    size = max(1, min(200, int(size)))
    offset = (page - 1) * size
    rows: list[dict[str, Any]] = []
    for r in conn.execute(
        f"""
        SELECT v.vin, v.plate, v.brand, v.aftersales_series, v.series, v.model,
               v.base_model, v.sale_model, v.body_color, v.production_date,
               v.delivery_date, v.relation_created_at, v.sales_channel,
               v.own_store_code, v.own_store_name, v.delivery_store_code, v.delivery_store_name,
               v.data_type, v.vip_level, v.vip_attr, v.abnormal_tag,
               v.owner_id, v.user_id, v.owner_name, v.user_name, v.owner_phone, v.user_phone,
               v.target_code,
               ifnull(s.name, '') AS target_name,
               ifnull(s.region, '') AS target_region,
               ifnull(op_o.customer_name, '') AS op_owner_name,
               ifnull(op_o.phone, '') AS op_owner_phone,
               ifnull(op_o.linked_group_count, 0) AS op_owner_groups,
               ifnull(op_u.customer_name, '') AS op_user_name,
               ifnull(op_u.phone, '') AS op_user_phone,
               ifnull(op_u.linked_group_count, 0) AS op_user_groups
        {from_sql}
        WHERE {where}
        ORDER BY v.delivery_date DESC, v.production_date DESC, v.vin ASC
        LIMIT ? OFFSET ?
        """,
        [*params, size, offset],
    ):
        d = dict(r)
        d["owner_name"] = privacy.mask_sensitive_text(str(d.get("owner_name") or d.get("op_owner_name") or "").strip())
        d["owner_phone"] = privacy.mask_phone(d.get("owner_phone") or d.get("op_owner_phone") or "")
        d["user_name"] = privacy.mask_sensitive_text(str(d.get("user_name") or d.get("op_user_name") or "").strip())
        d["user_phone"] = privacy.mask_phone(d.get("user_phone") or d.get("op_user_phone") or "")
        d["vip_attr"] = privacy.mask_sensitive_text(str(d.get("vip_attr") or "").strip())
        d["abnormal_tag"] = privacy.mask_sensitive_text(str(d.get("abnormal_tag") or "").strip())
        d["own_store_name"] = privacy.mask_sensitive_text(str(d.get("own_store_name") or "").strip())
        d["delivery_store_name"] = privacy.mask_sensitive_text(str(d.get("delivery_store_name") or "").strip())
        d["target_name"] = privacy.mask_sensitive_text(str(d.get("target_name") or "").strip())
        d["primary_person_id"] = str(d.get("owner_id") or d.get("user_id") or "").strip()
        d["primary_person_name"] = d["owner_name"] or d["user_name"]
        d["in_group"] = bool(int(d.get("op_owner_groups") or 0) > 0 or int(d.get("op_user_groups") or 0) > 0)
        d["is_non_customer"] = str(d.get("data_type") or "") in ("试驾车", "质检")
        for tmp_k in ("op_owner_name", "op_owner_phone", "op_owner_groups", "op_user_name", "op_user_phone", "op_user_groups"):
            d.pop(tmp_k, None)
        rows.append(d)
    return {"total": total, "page": page, "size": size, "rows": rows}


def get_vehicle_detail(
    conn: sqlite3.Connection,
    vin: str,
    *,
    wechat_base_url: str = "",
) -> dict[str, Any]:
    clean_vin = str(vin or "").strip().upper()
    if not clean_vin:
        return {"found_in_base": False, "vin": "", "linked_persons": [], "linked_groups": []}

    row = conn.execute(
        """
        SELECT v.vin, v.plate, v.brand, v.aftersales_series, v.series, v.model,
               v.base_model, v.sale_model, v.body_color, v.production_date,
               v.delivery_date, v.relation_created_at, v.sales_channel,
               v.own_store_code, v.own_store_name, v.delivery_store_code, v.delivery_store_name,
               v.data_type, v.vip_level, v.vip_attr, v.abnormal_tag,
               v.owner_id, v.user_id, v.owner_name, v.user_name, v.owner_phone, v.user_phone,
               v.owner_name_masked, v.user_name_masked, v.target_code, v.updated_at,
               ifnull(s.name, '') AS target_name,
               ifnull(s.region, '') AS target_region
        FROM vehicle_attribution v
        LEFT JOIN canonical_stores s ON s.code = v.target_code
        WHERE v.vin = ?
        """,
        (clean_vin,),
    ).fetchone()
    if row is None:
        return {
            "found_in_base": False,
            "vin": clean_vin,
            "plate": "",
            "brand": "",
            "aftersales_series": "",
            "series": "",
            "model": "",
            "base_model": "",
            "sale_model": "",
            "body_color": "",
            "production_date": "",
            "delivery_date": "",
            "relation_created_at": "",
            "sales_channel": "",
            "data_type": "",
            "vip_level": "",
            "vip_attr": "",
            "abnormal_tag": "",
            "target_code": "",
            "target_name": "",
            "target_region": "",
            "own_store_code": "",
            "own_store_name": "",
            "delivery_store_code": "",
            "delivery_store_name": "",
            "owner_id": "",
            "owner_name": "",
            "owner_phone": "",
            "user_id": "",
            "user_name": "",
            "user_phone": "",
            "linked_persons": [],
            "linked_groups": [],
        }

    d = dict(row)
    d["found_in_base"] = True
    d["owner_name"] = privacy.mask_sensitive_text(str(d.get("owner_name") or d.get("owner_name_masked") or "").strip())
    d["user_name"] = privacy.mask_sensitive_text(str(d.get("user_name") or d.get("user_name_masked") or "").strip())
    d["owner_phone"] = privacy.mask_phone(d.get("owner_phone") or "")
    d["user_phone"] = privacy.mask_phone(d.get("user_phone") or "")
    d["vip_attr"] = privacy.mask_sensitive_text(str(d.get("vip_attr") or "").strip())
    d["abnormal_tag"] = privacy.mask_sensitive_text(str(d.get("abnormal_tag") or "").strip())
    d["own_store_name"] = privacy.mask_sensitive_text(str(d.get("own_store_name") or "").strip())
    d["delivery_store_name"] = privacy.mask_sensitive_text(str(d.get("delivery_store_name") or "").strip())
    d["target_name"] = privacy.mask_sensitive_text(str(d.get("target_name") or "").strip())
    d["is_non_customer"] = str(d.get("data_type") or "") in ("试驾车", "质检")
    d.pop("owner_name_masked", None)
    d.pop("user_name_masked", None)

    # 关联人员（登记车主 + 登记用车人）
    person_rows = list(
        conn.execute(
            """
            SELECT ov.owner_id, ov.role,
                   op.customer_name, op.name_masked, op.phone, op.address, op.city_region,
                   op.customer_type, op.gender, op.owner_type, op.vip_level, op.vip_attr,
                   op.ewid_source, op.linked_group_count, op.linked_groups_json,
                   op.primary_store_code, op.primary_store_name, op.primary_region
            FROM owner_vehicles ov
            LEFT JOIN owner_profiles op ON op.owner_id = ov.owner_id
            WHERE ov.vin = ?
            ORDER BY CASE ov.role WHEN 'owner_user' THEN 0 WHEN 'owner' THEN 1 ELSE 2 END, ov.owner_id
            """,
            (clean_vin,),
        )
    )
    linked_persons: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    raw_groups: list[dict[str, Any]] = []

    for pr in person_rows:
        pid = str(pr["owner_id"] or "").strip()
        if not pid or pid in seen_pids:
            continue
        seen_pids.add(pid)
        role_val = str(pr["role"] or "owner_user")
        fallback_name = d["owner_name"] if role_val in ("owner", "owner_user") else d["user_name"]
        fallback_phone = d["owner_phone"] if role_val in ("owner", "owner_user") else d["user_phone"]
        cname = privacy.mask_sensitive_text(str(pr["customer_name"] or pr["name_masked"] or fallback_name or "").strip())
        cphone = privacy.mask_phone(pr["phone"] or fallback_phone or "")
        linked_persons.append({
            "owner_id": pid,
            "customer_name": cname,
            "phone": cphone,
            "address": privacy.mask_sensitive_text(str(pr["address"] or "").strip()),
            "city_region": privacy.mask_sensitive_text(str(pr["city_region"] or "").strip()),
            "customer_type": str(pr["customer_type"] or "").strip(),
            "gender": str(pr["gender"] or "").strip(),
            "owner_type": str(pr["owner_type"] or "").strip(),
            "owner_type_label": OWNER_TYPE_LABEL.get(str(pr["owner_type"] or ""), ""),
            "role": role_val,
            "role_label": OWNER_ROLE_LABEL.get(role_val, role_val),
            "vip_level": str(pr["vip_level"] or "").strip(),
            "vip_attr": privacy.mask_sensitive_text(str(pr["vip_attr"] or "").strip()),
            "ewid_linked": str(pr["ewid_source"] or "none") != "none",
            "linked_group_count": int(pr["linked_group_count"] or 0),
            "primary_store_code": str(pr["primary_store_code"] or "").strip().upper(),
            "primary_store_name": privacy.mask_sensitive_text(str(pr["primary_store_name"] or "").strip()),
            "primary_region": str(pr["primary_region"] or "").strip(),
        })
        try:
            for lg in json.loads(pr["linked_groups_json"] or "[]"):
                if isinstance(lg, dict):
                    raw_groups.append(lg)
        except ValueError:
            pass

    # 若 owner_vehicles 为空（历史数据或独立导入），回退查 v.owner_id / v.user_id
    if not linked_persons:
        fallback_pairs: list[tuple[str, str, str, str]] = []
        oid = str(d.get("owner_id") or "").strip()
        uid = str(d.get("user_id") or "").strip()
        if oid and uid and oid == uid:
            fallback_pairs.append((oid, "owner_user", d["owner_name"], d["owner_phone"]))
        else:
            if oid:
                fallback_pairs.append((oid, "owner", d["owner_name"], d["owner_phone"]))
            if uid:
                fallback_pairs.append((uid, "user", d["user_name"], d["user_phone"]))
        for pid, r_code, r_name, r_phone in fallback_pairs:
            if pid in seen_pids:
                continue
            seen_pids.add(pid)
            op_r = conn.execute(
                "SELECT customer_name, name_masked, phone, address, city_region, customer_type, gender, owner_type, vip_level, vip_attr, ewid_source, linked_group_count, linked_groups_json, primary_store_code, primary_store_name, primary_region FROM owner_profiles WHERE owner_id = ?",
                (pid,),
            ).fetchone()
            linked_persons.append({
                "owner_id": pid,
                "customer_name": privacy.mask_sensitive_text(str((op_r["customer_name"] if op_r else "") or (op_r["name_masked"] if op_r else "") or r_name or "")),
                "phone": privacy.mask_phone((op_r["phone"] if op_r else "") or r_phone or ""),
                "address": privacy.mask_sensitive_text(str(op_r["address"] if op_r else "")),
                "city_region": privacy.mask_sensitive_text(str(op_r["city_region"] if op_r else "")),
                "customer_type": str(op_r["customer_type"] if op_r else ""),
                "gender": str(op_r["gender"] if op_r else ""),
                "owner_type": str(op_r["owner_type"] if op_r else ""),
                "owner_type_label": OWNER_TYPE_LABEL.get(str(op_r["owner_type"] if op_r else ""), ""),
                "role": r_code,
                "role_label": OWNER_ROLE_LABEL.get(r_code, r_code),
                "vip_level": str(op_r["vip_level"] if op_r else ""),
                "vip_attr": privacy.mask_sensitive_text(str(op_r["vip_attr"] if op_r else "")),
                "ewid_linked": (str(op_r["ewid_source"] if op_r else "none") != "none"),
                "linked_group_count": int(op_r["linked_group_count"] if op_r else 0),
                "primary_store_code": str(op_r["primary_store_code"] if op_r else "").strip().upper(),
                "primary_store_name": privacy.mask_sensitive_text(str(op_r["primary_store_name"] if op_r else "")),
                "primary_region": str(op_r["primary_region"] if op_r else ""),
            })
            if op_r is not None:
                try:
                    for lg in json.loads(op_r["linked_groups_json"] or "[]"):
                        if isinstance(lg, dict):
                            raw_groups.append(lg)
                except ValueError:
                    pass

    # 同步查 group_assignments 中直接关联此 VIN 的服务群
    for gr in conn.execute(
        "SELECT room_id, group_name, target_name, owner_name, in_robot FROM group_assignments WHERE linked_vins_json LIKE ?",
        (f'%"{clean_vin}"%',),
    ):
        raw_groups.insert(0, dict(gr))

    d["linked_persons"] = linked_persons
    d["linked_groups"] = _enrich_linked_groups(conn, raw_groups, wechat_base_url=wechat_base_url)
    return d


def export_vehicles_csv(
    conn: sqlite3.Connection,
    *,
    region: str = "",
    store_code: str = "",
    series: str = "",
    model: str = "",
    data_type: str = "",
    vip_level: str = "",
    delivered: str = "",
    in_group: str = "all",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    max_rows: int = 50000,
    allowed_store_codes: Iterable[str] | None = None,
) -> str:
    where, params = _vehicle_filter_where(
        region=region,
        store_code=store_code,
        series=series,
        model=model,
        data_type=data_type,
        vip_level=vip_level,
        delivered=delivered,
        in_group=in_group,
        date_from=date_from,
        date_to=date_to,
        q=q,
        allowed_store_codes=allowed_store_codes,
    )
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow([
        "VIN",
        "车牌号",
        "车辆品牌",
        "售后车系",
        "细分车系",
        "车型",
        "基础车型",
        "销售车型",
        "车身颜色",
        "生产日期",
        "交付日期",
        "建档日期",
        "车辆性质",
        "VIP等级",
        "VIP属性",
        "异常车辆标签",
        "归属门店",
        "售后区域",
        "交付门店",
        "登记车主编号",
        "登记车主姓名",
        "车主电话",
        "登记用车人编号",
        "登记用车人姓名",
        "用车人电话",
        "进群状态",
    ])
    for r in conn.execute(
        f"""
        SELECT v.vin, v.plate, v.brand, v.aftersales_series, v.series, v.model,
               v.base_model, v.sale_model, v.body_color, v.production_date,
               v.delivery_date, v.relation_created_at, v.data_type, v.vip_level,
               v.vip_attr, v.abnormal_tag, v.own_store_name, v.delivery_store_name,
               v.owner_id, v.owner_name, v.owner_phone, v.user_id, v.user_name, v.user_phone,
               ifnull(s.name, '') AS target_name, ifnull(s.region, '') AS target_region,
               ifnull(op_o.customer_name, '') AS op_owner_name,
               ifnull(op_o.phone, '') AS op_owner_phone,
               ifnull(op_o.linked_group_count, 0) AS op_owner_groups,
               ifnull(op_u.customer_name, '') AS op_user_name,
               ifnull(op_u.phone, '') AS op_user_phone,
               ifnull(op_u.linked_group_count, 0) AS op_user_groups
        FROM vehicle_attribution v
        LEFT JOIN canonical_stores s ON s.code = v.target_code
        LEFT JOIN owner_profiles op_o ON op_o.owner_id = v.owner_id
        LEFT JOIN owner_profiles op_u ON op_u.owner_id = v.user_id
        WHERE {where}
        ORDER BY v.delivery_date DESC, v.production_date DESC, v.vin ASC
        LIMIT ?
        """,
        [*params, max(1, min(100000, int(max_rows)))],
    ):
        in_grp = bool(int(r["op_owner_groups"] or 0) > 0 or int(r["op_user_groups"] or 0) > 0)
        writer.writerow([
            r["vin"],
            r["plate"],
            r["brand"] or "云驰",
            r["aftersales_series"] or r["series"],
            r["series"],
            r["model"],
            r["base_model"],
            r["sale_model"],
            r["body_color"],
            r["production_date"],
            r["delivery_date"],
            r["relation_created_at"],
            r["data_type"] or "未标注",
            r["vip_level"],
            privacy.mask_sensitive_text(r["vip_attr"]),
            privacy.mask_sensitive_text(r["abnormal_tag"]),
            privacy.mask_sensitive_text(r["target_name"] or r["own_store_name"]),
            r["target_region"],
            privacy.mask_sensitive_text(r["delivery_store_name"]),
            r["owner_id"],
            privacy.mask_sensitive_text(r["owner_name"] or r["op_owner_name"]),
            privacy.mask_phone(r["owner_phone"] or r["op_owner_phone"]),
            r["user_id"],
            privacy.mask_sensitive_text(r["user_name"] or r["op_user_name"]),
            privacy.mask_phone(r["user_phone"] or r["op_user_phone"]),
            "已入服务群" if in_grp else "未入群",
        ])
    return buf.getvalue()


def list_audit(conn: sqlite3.Connection, *, limit: int = 100) -> list[dict[str, Any]]:
    rows = [
        dict(r)
        for r in conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, min(500, int(limit))),))
    ]
    if not rows:
        return rows

    group_keys = sorted(
        {
            str(r["target_key"] or "").strip()
            for r in rows
            if r.get("target_type") == "group"
            and r.get("target_key")
            and not str(r["target_key"]).startswith("batch:")
        }
    )
    group_names: dict[str, str] = {}
    if group_keys:
        ph = ",".join("?" for _ in group_keys)
        for gr in conn.execute(
            f"SELECT room_id, group_name FROM group_assignments WHERE room_id IN ({ph})",
            group_keys,
        ):
            group_names[str(gr["room_id"])] = str(gr["group_name"] or "").strip()

    seg_names = {
        str(sr["slug"]): str(sr["name"] or "").strip()
        for sr in conn.execute("SELECT slug, name FROM segments")
    }
    cohort_names = {
        str(cr["id"]): str(cr["name"] or "").strip()
        for cr in conn.execute("SELECT id, name FROM user_cohorts")
    }

    for r in rows:
        ttype = str(r.get("target_type") or "").strip()
        tkey = str(r.get("target_key") or "").strip()
        raw_summary = str(r.get("summary") or "")
        try:
            diff = json.loads(r.get("diff_json") or "{}")
            if not isinstance(diff, dict):
                diff = {}
        except ValueError:
            diff = {}

        resolved_group_name = ""
        if tkey in _AUDIT_TARGET_STATIC:
            label = _AUDIT_TARGET_STATIC[tkey]
        elif ttype == "group" or tkey.startswith("batch:") or tkey in group_names:
            if tkey.startswith("batch:"):
                cnt = tkey.split(":", 1)[1].strip()
                label = f"批量 {cnt} 个客户群" if cnt.isdigit() else "批量客户群"
            else:
                gname = group_names.get(tkey) or str(diff.get("group_name") or "").strip()
                if not gname:
                    m = _AUDIT_GROUP_NAME_RE.search(raw_summary)
                    if m:
                        cand = m.group(1).strip()
                        if cand and cand != tkey and not cand.startswith("wr"):
                            gname = cand
                resolved_group_name = gname
                label = gname or "未命名客户群"
        elif ttype == "segment" or tkey in seg_names or tkey.startswith("seg-"):
            sname = seg_names.get(tkey) or str(diff.get("name") or "").strip()
            if not sname:
                m = _AUDIT_SEG_NAME_RE.search(raw_summary)
                if m:
                    sname = m.group(1).strip()
            label = sname or "门店分群"
        elif ttype == "user_cohort" or tkey in cohort_names or tkey.startswith(("cohort-", "ds-", "builtin-")) or tkey == "default-delivery":
            cname = cohort_names.get(tkey) or str(diff.get("name") or "").strip()
            if not cname:
                m = _AUDIT_COHORT_NAME_RE.search(raw_summary)
                if m:
                    cname = m.group(1).strip()
            if not cname and tkey == "default-delivery":
                cname = "已交付车辆明细（默认）"
            label = cname or "用户分群"
        elif ttype == "system":
            label = _AUDIT_TARGET_STATIC.get(tkey, "系统数据")
        else:
            label = tkey or "—"

        r["target_label"] = privacy.mask_sensitive_text(label)
        r["actor_display"] = engine.resolve_actor_name(r.get("actor") or "") or "系统"
        r["summary"] = privacy.mask_sensitive_text(_format_audit_summary(raw_summary, group_name=resolved_group_name, raw_key=tkey))
        r["diff_json"] = privacy.mask_sensitive_text(r.get("diff_json") or "{}")
    return rows


def resolve_batch(
    conn: sqlite3.Connection,
    *,
    raw_stores: list[str] | None = None,
    room_ids: list[str] | None = None,
) -> dict[str, Any]:
    active = {
        r["code"]: dict(r)
        for r in conn.execute("SELECT code, name, region FROM canonical_stores WHERE status='active'")
    }
    segs_by_store: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute("SELECT store_code, segment_slug FROM segment_stores"):
        segs_by_store[r["store_code"]].append(r["segment_slug"])

    store_out: dict[str, dict[str, Any]] = {}
    if raw_stores:
        by_name = {r["name"]: c for c, r in active.items()}
        by_norm = {engine.normalize_store_name(r["name"]): c for c, r in active.items()}
        mappings = {
            r["raw_name"]: dict(r)
            for r in conn.execute("SELECT raw_name, target_code, status, source FROM store_mappings")
        }
        for raw in raw_stores:
            key = str(raw or "").strip()
            if not key:
                continue
            code = by_name.get(key) or by_norm.get(engine.normalize_store_name(key))
            if code and code in active:
                store_out[key] = {
                    "target_code": code,
                    "target_name": active[code]["name"],
                    "region": active[code]["region"],
                    "status": "mapped",
                    "source": "exact",
                    "segments": segs_by_store.get(code, []),
                }
                continue
            mp = mappings.get(key)
            if mp and mp["status"] == "mapped" and mp["target_code"] in active:
                tc = mp["target_code"]
                store_out[key] = {
                    "target_code": tc,
                    "target_name": active[tc]["name"],
                    "region": active[tc]["region"],
                    "status": "mapped",
                    "source": mp["source"],
                    "segments": segs_by_store.get(tc, []),
                }
            else:
                store_out[key] = {
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": mp["status"] if mp else "pending",
                    "source": mp["source"] if mp else "unmapped",
                    "segments": [],
                }

    group_out: dict[str, dict[str, Any]] = {}
    if room_ids:
        clean_ids = [str(x or "").strip() for x in room_ids if str(x or "").strip()]
        if clean_ids:
            ph = ",".join("?" for _ in clean_ids)
            for r in conn.execute(
                f"SELECT room_id, target_code, target_name, target_region, status, method, raw_store "
                f"FROM group_assignments WHERE room_id IN ({ph})",
                clean_ids,
            ):
                tc = r["target_code"] or ""
                group_out[r["room_id"]] = {
                    "target_code": tc,
                    "target_name": r["target_name"] or "",
                    "region": r["target_region"] or "",
                    "status": r["status"],
                    "method": r["method"],
                    "raw_store": r["raw_store"] or "",
                    "segments": segs_by_store.get(tc, []) if tc else [],
                }

    return {"stores": store_out, "groups": group_out}
