"""LanClaw 统一内部人员目录聚合、手机号/open_id 缓存回填与真实姓名反查。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from lanxin_auth.lanclaw import ROLE_LABELS, normalize_mobile

from . import config

_DEFAULT_CONTACTS_EXPORT = "/var/lib/lanxin-retention/data/contacts/store_directory.json"
_DEFAULT_CONTACTS_DB = "/var/lib/lanxin-retention/data/contacts/contacts.sqlite3"
_DEFAULT_CASDOOR_DB = "/var/lib/lanxin-retention/data/casdoor/casdoor.db"
_DEFAULT_RECIPIENT_FILES = (
    "/home/ubuntu/lanxin-prod/accident-vehicle-reminder/config/recipients.json",
    "/home/ubuntu/lanxin-prod/lanxin-vip-custom-alert/config/recipients.json",
    "/home/ubuntu/lanxin-prod/lanxin-vip-custom-alert/config/national_recipients.json",
    "/home/ubuntu/lanxin-prod/lanxin-vip-custom-alert/data/recipients_list.json",
    "/home/ubuntu/lanxin-prod/lanxin_dms_sync/config/national_recipients.json",
    "/home/ubuntu/lanxin-prod/NSS_Questionnaire_Reminder/data/phone_open_ids.json",
    "/home/ubuntu/lanxin-prod/store-timeout-cleaner/data/national_recipients.json",
)

GENERIC_PLACEHOLDER_NAMES = frozenset({
    "",
    "—",
    "-",
    "指定接收人",
    "原待办接收人",
    "测试接收人",
    "控制台测试接收人",
    "外部测试账号",
    "指定人员",
    "未命名",
    "未知",
    "未知用户",
})

_RE_RAW_PHONE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")
_RE_MASKED_PHONE = re.compile(r"^1[3-9]\d\*+\d{2,4}$")
_RE_TAIL_PHONE = re.compile(r"^尾号\d{4}$")
_RE_FEISHU_ID = re.compile(r"^(?:ou|oc|on)_[a-zA-Z0-9_-]+$")
_RE_EMBEDDED_MASKED = re.compile(r"(1[3-9]\d\*+\d{4})")
_RE_EMBEDDED_RAW = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")

_ROLE_PRIORITY = {
    "admin": 1,
    "national": 2,
    "supervisor": 3,
    "store": 4,
    "manager": 4,
    "custom": 5,
    "": 6,
}

_GROUP_SUBTYPES = frozenset({"chat_text", "chat_card", "webhook"})


def mask_phone_key(phone: str) -> str:
    d = normalize_mobile(phone)
    if len(d) == 11 and d.startswith("1"):
        return f"{d[:3]}****{d[-4:]}"
    return ""


def is_phone_like(value: str) -> bool:
    s = str(value or "").strip()
    if not s:
        return False
    compact = re.sub(r"[\s\-()（）]", "", s)
    return bool(
        _RE_RAW_PHONE.fullmatch(compact)
        or _RE_MASKED_PHONE.fullmatch(compact)
        or _RE_TAIL_PHONE.fullmatch(compact)
        or _RE_EMBEDDED_MASKED.search(compact)
        or _RE_EMBEDDED_RAW.search(compact)
    )


def is_placeholder_or_phone_name(value: str) -> bool:
    s = str(value or "").strip()
    if s in GENERIC_PLACEHOLDER_NAMES:
        return True
    if _RE_FEISHU_ID.fullmatch(s):
        return True
    return is_phone_like(s)


def _clean_real_name(value: Any) -> str:
    s = str(value or "").strip()
    if not s or is_placeholder_or_phone_name(s):
        return ""
    return s[:60]


def _norm_role(raw: Any) -> str:
    r = str(raw or "").strip().lower()
    if not r:
        return ""
    if r in ("manager", "service_manager", "store_manager", "门店经理", "服务经理", "门店售后负责人"):
        return "store"
    if r in ("supervisor", "督导", "区域督导", "区域服务督导"):
        return "supervisor"
    if r in ("national", "全国", "全国收件人", "总部", "全国汇总"):
        return "national"
    if r in ("admin", "系统管理员", "超级管理员", "管理员"):
        return "admin"
    return r if r in ROLE_LABELS else ""


def _role_display_label(role: str, raw_role: str = "") -> str:
    if role in ROLE_LABELS:
        return ROLE_LABELS[role]
    rr = str(raw_role or "").strip()
    if rr and not is_phone_like(rr):
        return rr[:24]
    return "内部成员"


def _contacts_export_path() -> Path:
    explicit = (os.getenv("LANXIN_CONTACTS_EXPORT_PATH") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path(_DEFAULT_CONTACTS_EXPORT)


def _contacts_db_path() -> Path:
    explicit = (os.getenv("LANXIN_CONTACTS_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    export_p = _contacts_export_path()
    sibling = export_p.parent / "contacts.sqlite3"
    if sibling.exists():
        return sibling
    return Path(_DEFAULT_CONTACTS_DB)


def _casdoor_db_path() -> Path:
    explicit = (os.getenv("LANXIN_CASDOOR_DB") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path(_DEFAULT_CASDOOR_DB)


def _recipient_file_paths() -> list[Path]:
    explicit = (os.getenv("LANCLAW_RECIPIENT_FILES") or "").strip()
    if explicit:
        return [Path(p.strip()).expanduser() for p in explicit.split(os.pathsep) if p.strip()]
    return [Path(p) for p in _DEFAULT_RECIPIENT_FILES]


class StaffDirectory:
    """多源聚合后的统一人员目录索引。"""

    def __init__(self) -> None:
        self._records: list[dict[str, str]] = []
        self.by_open_id: dict[str, dict[str, str]] = {}
        self.by_phone: dict[str, dict[str, str]] = {}
        self.by_name: dict[str, dict[str, str]] = {}
        self.by_masked_phone: dict[str, str] = {}
        self._masked_names: dict[str, set[str]] = {}
        self._store_role_names: dict[tuple[str, str], set[str]] = {}
        self.by_store_role: dict[tuple[str, str], str] = {}

    def add(
        self,
        *,
        name: str = "",
        open_id: str = "",
        phone: str = "",
        role: str = "",
        role_label: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        from_org_unit: bool = False,
    ) -> None:
        oid = str(open_id or "").strip()
        if oid and not oid.startswith("ou_"):
            oid = ""
        ph = normalize_mobile(phone)
        if not (len(ph) == 11 and ph.startswith("1")):
            ph = ""
        nm = _clean_real_name(name)
        if not (oid or ph or nm):
            return

        nr = _norm_role(role)
        rl = _role_display_label(nr, role_label or role) if (nr or role_label or role) else ""
        if nr in ("admin", "national") and not from_org_unit:
            rg = ""
            sc = ""
            sn = ""
        else:
            rg = str(region or "").strip()[:60]
            sc = str(store_code or "").strip()[:60]
            sn = str(store_name or "").strip()[:120]

        rec: dict[str, str] | None = None
        if oid and oid in self.by_open_id:
            rec = self.by_open_id[oid]
        if ph and ph in self.by_phone:
            ph_rec = self.by_phone[ph]
            if rec is None:
                rec = ph_rec
            elif rec is not ph_rec:
                # 合并两条指向同一人的记录
                for k in ("name", "open_id", "phone", "role", "role_label", "region", "store_code", "store_name", "_from_org_unit"):
                    if not rec.get(k) and ph_rec.get(k):
                        rec[k] = ph_rec[k]
                if ph_rec.get("open_id"):
                    self.by_open_id[ph_rec["open_id"]] = rec
                self.by_phone[ph] = rec
        if rec is None:
            rec = {
                "name": "",
                "open_id": "",
                "phone": "",
                "role": "",
                "role_label": "",
                "region": "",
                "store_code": "",
                "store_name": "",
                "_from_org_unit": "",
            }
            self._records.append(rec)

        if from_org_unit:
            rec["_from_org_unit"] = "1"
        if nm and not rec["name"]:
            rec["name"] = nm
        if oid and not rec["open_id"]:
            rec["open_id"] = oid
        if ph and not rec["phone"]:
            rec["phone"] = ph
        if nr and (not rec["role"] or _ROLE_PRIORITY.get(nr, 9) < _ROLE_PRIORITY.get(rec["role"], 9)):
            rec["role"] = nr
            rec["role_label"] = rl or _role_display_label(nr)
        elif rl and not rec["role_label"]:
            rec["role_label"] = rl
        if rg:
            if not rec["region"]:
                rec["region"] = rg
            elif from_org_unit and rec["role"] == "supervisor":
                existing_rgs = [x.strip() for x in rec["region"].split("、") if x.strip()]
                for part in [x.strip() for x in rg.split("、") if x.strip()]:
                    if part not in existing_rgs:
                        existing_rgs.append(part)
                rec["region"] = "、".join(existing_rgs)[:60]
        if sc and not rec["store_code"]:
            rec["store_code"] = sc
        if sn and not rec["store_name"]:
            rec["store_name"] = sn

        if rec["role"] in ("admin", "national") and not rec.get("_from_org_unit"):
            rec["region"] = ""
            rec["store_code"] = ""
            rec["store_name"] = ""

        if rec["open_id"]:
            self.by_open_id[rec["open_id"]] = rec
        if rec["phone"]:
            self.by_phone[rec["phone"]] = rec

    def finalize(self) -> "StaffDirectory":
        # 二次融合：若某条记录仅有 phone+name 而另一条有同 name+open_id 且无冲突，保留按 open_id/phone 的索引并构建反查表
        seen_ids: set[int] = set()
        unique_records: list[dict[str, str]] = []
        for rec in self._records:
            rid = id(rec)
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            # 若通过 phone 合并过，确保索引指向最新主记录
            if rec.get("open_id") and self.by_open_id.get(rec["open_id"]) is not rec:
                continue
            if rec.get("phone") and self.by_phone.get(rec["phone"]) is not rec:
                continue
            # 全局角色（系统管理员 / 全国收件人）若并非在任区域督导或门店售后负责人，不挂单一区域/门店
            if rec.get("role") in ("admin", "national") and not rec.get("_from_org_unit"):
                rec["region"] = ""
                rec["store_code"] = ""
                rec["store_name"] = ""
            unique_records.append(rec)
        self._records = unique_records

        self.by_name.clear()
        self._masked_names.clear()
        self._store_role_names.clear()

        for rec in self._records:
            nm = rec.get("name") or ""
            ph = rec.get("phone") or ""
            oid = rec.get("open_id") or ""
            nr = rec.get("role") or ""
            sc = rec.get("store_code") or ""
            sn = rec.get("store_name") or ""
            if nm:
                prev = self.by_name.get(nm)
                if prev is None or (oid and not prev.get("open_id")):
                    self.by_name[nm] = rec
                if ph:
                    mk = mask_phone_key(ph)
                    if mk:
                        self._masked_names.setdefault(mk, set()).add(nm)
                if nr:
                    if sc:
                        self._store_role_names.setdefault((sc, nr), set()).add(nm)
                    if sn:
                        self._store_role_names.setdefault((sn, nr), set()).add(nm)

        self.by_masked_phone = {
            mk: next(iter(names))
            for mk, names in self._masked_names.items()
            if len(names) == 1
        }
        self.by_store_role = {
            key: next(iter(names))
            for key, names in self._store_role_names.items()
            if len(names) == 1
        }
        return self

    def resolve_name(
        self,
        *,
        open_id: str = "",
        phone: str = "",
        recipient_key: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        store_code: str = "",
        store_name: str = "",
        is_group: bool = False,
    ) -> str:
        clean_given = _clean_real_name(recipient_name)
        oid = str(open_id or "").strip()
        if not oid and str(recipient_key or "").strip().startswith("ou_"):
            oid = str(recipient_key).strip()
        ph = normalize_mobile(phone)
        if not (len(ph) == 11 and ph.startswith("1")):
            rk_ph = normalize_mobile(recipient_key)
            ph = rk_ph if (len(rk_ph) == 11 and rk_ph.startswith("1")) else ""
        if not ph:
            rn_ph = normalize_mobile(recipient_name)
            if len(rn_ph) == 11 and rn_ph.startswith("1"):
                ph = rn_ph

        # 1) open_id 精确匹配
        if oid and oid in self.by_open_id and self.by_open_id[oid].get("name"):
            return self.by_open_id[oid]["name"]
        # 2) 11 位手机号精确匹配
        if ph and ph in self.by_phone and self.by_phone[ph].get("name"):
            return self.by_phone[ph]["name"]
        # 3) 若调用方传入了有效真实姓名，优先保留
        if clean_given:
            return clean_given
        # 4) 脱敏手机号唯一反查（如 138****1234）
        for candidate in (recipient_name, recipient_key, mask_phone_key(ph)):
            s = str(candidate or "").strip()
            if not s:
                continue
            m = _RE_EMBEDDED_MASKED.search(s)
            if m and m.group(1) in self.by_masked_phone:
                return self.by_masked_phone[m.group(1)]
        # 5) 门店 + 角色唯一反查
        nr = _norm_role(recipient_role)
        if nr:
            for s_key in (str(store_code or "").strip(), str(store_name or "").strip()):
                if s_key and (s_key, nr) in self.by_store_role:
                    return self.by_store_role[(s_key, nr)]
        # 6) 群组消息或外部未知兜底（绝不返回手机号或脱敏号）
        if is_group or str(recipient_key or "").strip().startswith("oc_"):
            return "飞书群组"
        return "外部测试账号"

    def resolve_actor(self, raw_actor: str, *, display: str = "") -> str:
        dn = _clean_real_name(display)
        if dn:
            return dn
        raw = str(raw_actor or "").strip()
        if not raw:
            return "管理员"
        if raw.startswith("ou_") and raw in self.by_open_id and self.by_open_id[raw].get("name"):
            return self.by_open_id[raw]["name"]
        ph = normalize_mobile(raw)
        if len(ph) == 11 and ph.startswith("1"):
            hit = self.by_phone.get(ph)
            if hit and hit.get("name"):
                return hit["name"]
            return "管理员"
        m = _RE_EMBEDDED_MASKED.search(raw)
        if m:
            return self.by_masked_phone.get(m.group(1), "管理员")
        if is_phone_like(raw):
            return "管理员"
        return raw[:60]

    def find_person_for_actor(self, actor_name: str, display: str = "") -> dict[str, str] | None:
        ph = normalize_mobile(actor_name)
        if len(ph) == 11 and ph.startswith("1"):
            hit = self.by_phone.get(ph)
            if hit and hit.get("open_id"):
                return {
                    "name": hit.get("name") or _clean_real_name(display) or "管理员",
                    "open_id": hit["open_id"],
                }
        dn = _clean_real_name(display)
        if dn and dn in self.by_name and self.by_name[dn].get("open_id"):
            hit = self.by_name[dn]
            return {"name": hit["name"], "open_id": hit["open_id"]}
        an = _clean_real_name(actor_name)
        if an and an in self.by_name and self.by_name[an].get("open_id"):
            hit = self.by_name[an]
            return {"name": hit["name"], "open_id": hit["open_id"]}
        return None

    def options(self) -> list[dict[str, str]]:
        """返回去重后的可选人员列表（含 open_id 与真实姓名，零手机号字段）。"""
        out: list[dict[str, str]] = []
        seen_oids: set[str] = set()
        for rec in self._records:
            oid = rec.get("open_id") or ""
            nm = rec.get("name") or ""
            if not oid or not nm or oid in seen_oids:
                continue
            seen_oids.add(oid)
            is_global_only = rec.get("role") in ("admin", "national") and not rec.get("_from_org_unit")
            out.append({
                "name": nm,
                "open_id": oid,
                "role_label": rec.get("role_label") or _role_display_label(rec.get("role") or ""),
                "region": "" if is_global_only else (rec.get("region") or ""),
                "store_name": "" if is_global_only else (rec.get("store_name") or ""),
                "_prio": str(_ROLE_PRIORITY.get(rec.get("role") or "", 6)),
            })
        out.sort(key=lambda x: (int(x["_prio"]), x["name"], x["open_id"]))
        for item in out:
            item.pop("_prio", None)
        return out


# --------------------------------------------------------------------------- 多源加载器
def _join_regions_field(obj: dict[str, Any]) -> str:
    raw_list = obj.get("regions") or obj.get("managed_regions")
    if isinstance(raw_list, list):
        parts = [str(x).strip() for x in raw_list if str(x or "").strip()]
        if parts:
            seen: list[str] = []
            for p in parts:
                if p not in seen:
                    seen.append(p)
            return "、".join(seen)[:60]
    return str(obj.get("region") or "").strip()[:60]


def _ingest_contacts_export(directory: StaffDirectory, path: Path) -> None:
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(data, dict):
        return

    for sp in data.get("supervisors") or []:
        if isinstance(sp, dict):
            directory.add(
                name=str(sp.get("name") or ""),
                open_id=str(sp.get("open_id") or sp.get("feishu_open_id") or ""),
                phone=str(sp.get("phone") or sp.get("mobile") or ""),
                role="supervisor",
                region=_join_regions_field(sp),
                from_org_unit=True,
            )

    for st in data.get("stores") or []:
        if not isinstance(st, dict):
            continue
        is_retired = str(st.get("status") or "").strip().lower() == "retired"
        sc = str(st.get("code") or st.get("store_code") or "")
        sn = str(st.get("name") or st.get("store_name") or "")
        rg = str(st.get("region") or "")
        sp = st.get("supervisor")
        if isinstance(sp, dict):
            directory.add(
                name=str(sp.get("name") or ""),
                open_id=str(sp.get("open_id") or sp.get("feishu_open_id") or ""),
                phone=str(sp.get("phone") or sp.get("mobile") or ""),
                role="supervisor",
                region="" if is_retired else rg,
                from_org_unit=(not is_retired),
            )
        mgr_items: list[dict[str, Any]] = []
        for key in ("service_managers", "managers", "contacts", "staff"):
            val = st.get(key)
            if isinstance(val, list):
                mgr_items.extend(m for m in val if isinstance(m, dict))
        single_mgr = st.get("service_manager")
        if isinstance(single_mgr, dict):
            mgr_items.append(single_mgr)
        for m in mgr_items:
            directory.add(
                name=str(m.get("name") or ""),
                open_id=str(m.get("open_id") or m.get("feishu_open_id") or ""),
                phone=str(m.get("phone") or m.get("mobile") or ""),
                role=str(m.get("role") or "store"),
                role_label=str(m.get("role_label") or m.get("title") or ""),
                region="" if is_retired else rg,
                store_code="" if is_retired else sc,
                store_name="" if is_retired else sn,
                from_org_unit=(not is_retired),
            )


def _ingest_contacts_sqlite(directory: StaffDirectory, path: Path) -> None:
    if not path.is_file():
        return
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "supervisors" in tables:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(supervisors)").fetchall()}
            oid_col = "feishu_open_id" if "feishu_open_id" in cols else ("open_id" if "open_id" in cols else "")
            reg_col = "region" if "region" in cols else ""
            sel = ["name", "phone"]
            if oid_col:
                sel.append(oid_col)
            if reg_col:
                sel.append(reg_col)
            for row in conn.execute(f"SELECT {', '.join(sel)} FROM supervisors").fetchall():
                directory.add(
                    name=str(row["name"] or ""),
                    phone=str(row["phone"] or ""),
                    open_id=str(row[oid_col] or "") if oid_col else "",
                    role="supervisor",
                    region=str(row[reg_col] or "") if reg_col else "",
                    from_org_unit=True,
                )
        if "store_contacts" in tables:
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(store_contacts)").fetchall()}
            oid_col = "feishu_open_id" if "feishu_open_id" in cols else ("open_id" if "open_id" in cols else "")
            role_col = "role" if "role" in cols else ""
            has_stores = "stores" in tables and "store_id" in cols
            if has_stores:
                st_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(stores)").fetchall()}
                sc_expr = "s.code" if "code" in st_cols else ("s.store_code" if "store_code" in st_cols else "''")
                sn_expr = "s.name" if "name" in st_cols else ("s.store_name" if "store_name" in st_cols else "''")
                rg_expr = "s.region" if "region" in st_cols else "''"
                st_expr = "s.status" if "status" in st_cols else "'active'"
                oid_expr = f"c.{oid_col}" if oid_col else "''"
                role_expr = f"c.{role_col}" if role_col else "'store'"
                sql = f"""
                    SELECT c.name, c.phone, {oid_expr} AS oid, {role_expr} AS role_val,
                           {sc_expr} AS store_code, {sn_expr} AS store_name, {rg_expr} AS region,
                           {st_expr} AS store_status
                    FROM store_contacts c
                    LEFT JOIN stores s ON s.id = c.store_id
                """
                for row in conn.execute(sql).fetchall():
                    is_ret = str(row["store_status"] or "").strip().lower() == "retired"
                    directory.add(
                        name=str(row["name"] or ""),
                        phone=str(row["phone"] or ""),
                        open_id=str(row["oid"] or ""),
                        role=str(row["role_val"] or "store"),
                        region="" if is_ret else str(row["region"] or ""),
                        store_code="" if is_ret else str(row["store_code"] or ""),
                        store_name="" if is_ret else str(row["store_name"] or ""),
                        from_org_unit=(not is_ret),
                    )
            else:
                sel = ["name", "phone"]
                if oid_col:
                    sel.append(oid_col)
                if role_col:
                    sel.append(role_col)
                for row in conn.execute(f"SELECT {', '.join(sel)} FROM store_contacts").fetchall():
                    directory.add(
                        name=str(row["name"] or ""),
                        phone=str(row["phone"] or ""),
                        open_id=str(row[oid_col] or "") if oid_col else "",
                        role=str(row[role_col] or "store") if role_col else "store",
                        from_org_unit=True,
                    )
    except Exception:  # noqa: BLE001
        return
    finally:
        if conn is not None:
            conn.close()


def _ingest_generic_json_obj(
    directory: StaffDirectory,
    obj: Any,
    *,
    default_role: str = "",
    region: str = "",
    store_code: str = "",
    store_name: str = "",
) -> None:
    if isinstance(obj, list):
        for item in obj:
            _ingest_generic_json_obj(
                directory,
                item,
                default_role=default_role,
                region=region,
                store_code=store_code,
                store_name=store_name,
            )
        return
    if not isinstance(obj, dict):
        return

    # 识别 {"13800138000": "ou_xxx"} 或 {"13800138000": {"open_id": ..., "name": ...}}
    looks_like_person = any(
        k in obj for k in ("open_id", "feishu_open_id", "user_id", "phone", "mobile", "name")
    )
    if looks_like_person:
        nm = str(obj.get("name") or obj.get("display_name") or obj.get("recipient_name") or "")
        oid = str(obj.get("open_id") or obj.get("feishu_open_id") or obj.get("user_id") or "")
        ph = str(obj.get("phone") or obj.get("mobile") or "")
        rl = str(obj.get("role") or obj.get("recipient_role") or default_role)
        rg = str(obj.get("region") or region)
        sc = str(obj.get("store_code") or store_code)
        sn = str(obj.get("store_name") or store_name)
        if oid.startswith("ou_") or normalize_mobile(ph) or _clean_real_name(nm):
            directory.add(
                name=nm,
                open_id=oid,
                phone=ph,
                role=rl,
                region=rg,
                store_code=sc,
                store_name=sn,
            )

    for k, v in obj.items():
        ks = str(k)
        kd = normalize_mobile(ks)
        if len(kd) == 11 and kd.startswith("1"):
            if isinstance(v, str) and v.strip().startswith("ou_"):
                directory.add(phone=kd, open_id=v.strip(), role=default_role)
                continue
            if isinstance(v, dict):
                directory.add(
                    name=str(v.get("name") or v.get("display_name") or ""),
                    open_id=str(v.get("open_id") or v.get("feishu_open_id") or v.get("user_id") or ""),
                    phone=kd,
                    role=str(v.get("role") or default_role),
                    region=str(v.get("region") or region),
                    store_code=str(v.get("store_code") or store_code),
                    store_name=str(v.get("store_name") or store_name),
                )
                continue
        if isinstance(v, (list, dict)):
            sub_role = default_role
            kl = ks.lower()
            if "national" in kl or "全国" in ks:
                sub_role = "national"
            elif "supervisor" in kl or "督导" in ks:
                sub_role = "supervisor"
            elif "admin" in kl:
                sub_role = "admin"
            elif "store" in kl or "manager" in kl:
                sub_role = "store"
            _ingest_generic_json_obj(
                directory,
                v,
                default_role=sub_role,
                region=str(obj.get("region") or region),
                store_code=str(obj.get("store_code") or store_code),
                store_name=str(obj.get("store_name") or store_name),
            )


def _ingest_recipient_files(directory: StaffDirectory, paths: list[Path]) -> None:
    for p in paths:
        if not p.is_file():
            continue
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        hint_role = "national" if "national" in p.name.lower() else ""
        _ingest_generic_json_obj(directory, parsed, default_role=hint_role)


def _ingest_casdoor_sqlite(directory: StaffDirectory, path: Path) -> None:
    if not path.is_file():
        return
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "user" not in tables:
            return
        admin_users: set[str] = set()
        if "role" in tables:
            try:
                r_cols = {str(r["name"]) for r in conn.execute('PRAGMA table_info("role")').fetchall()}
                if "name" in r_cols and "users" in r_cols:
                    for rrow in conn.execute('SELECT name, users FROM "role" WHERE name IN (\'lanxin-admin\', \'admin\')').fetchall():
                        raw_u = rrow["users"]
                        parsed_u = json.loads(raw_u) if isinstance(raw_u, str) and raw_u.strip().startswith("[") else []
                        for item in parsed_u:
                            s = str(item or "").strip()
                            if "/" in s:
                                s = s.split("/", 1)[1].strip()
                            if s:
                                admin_users.add(s)
            except Exception:  # noqa: BLE001
                pass
        cols = {str(r["name"]) for r in conn.execute('PRAGMA table_info("user")').fetchall()}
        sel = [c for c in ("name", "display_name", "phone", "is_deleted", "is_forbidden") if c in cols]
        if not sel:
            return
        for row in conn.execute(f'SELECT {", ".join(sel)} FROM "user"').fetchall():
            if "is_deleted" in cols and row["is_deleted"]:
                continue
            uname = str(row["name"] or "").strip() if "name" in cols else ""
            dname = str(row["display_name"] or "").strip() if "display_name" in cols else ""
            phone = str(row["phone"] or "").strip() if "phone" in cols else ""
            ph = normalize_mobile(phone)
            if not (len(ph) == 11 and ph.startswith("1")):
                up = normalize_mobile(uname)
                ph = up if (len(up) == 11 and up.startswith("1")) else ""
            real_name = _clean_real_name(dname) or _clean_real_name(uname)
            is_admin = (uname in admin_users) or (ph in admin_users)
            if real_name and ph:
                directory.add(name=real_name, phone=ph, role=("admin" if is_admin else ""))
    except Exception:  # noqa: BLE001
        return
    finally:
        if conn is not None:
            conn.close()


def _ingest_lanclaw_db(directory: StaffDirectory, conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        pc_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(phone_cache)").fetchall()}
        if "name" in pc_cols:
            for row in conn.execute("SELECT phone, open_id, name FROM phone_cache").fetchall():
                directory.add(
                    phone=str(row["phone"] or ""),
                    open_id=str(row["open_id"] or ""),
                    name=str(row["name"] or ""),
                )
        else:
            for row in conn.execute("SELECT phone, open_id FROM phone_cache").fetchall():
                directory.add(
                    phone=str(row["phone"] or ""),
                    open_id=str(row["open_id"] or ""),
                )

        # 仅从 notify_logs 补充 (name, open_id) 映射；绝不继承单次事件所属的 region/store/recipient_role
        rows = conn.execute(
            """
            SELECT recipient_key, recipient_name
            FROM notify_logs
            WHERE recipient_key LIKE 'ou_%'
            ORDER BY id DESC
            LIMIT 5000
            """
        ).fetchall()
        for row in rows:
            oid = str(row["recipient_key"] or "").strip()
            nm = _clean_real_name(row["recipient_name"])
            if oid and nm:
                directory.add(
                    name=nm,
                    open_id=oid,
                )
    except Exception:  # noqa: BLE001
        return


def load_directory(conn: sqlite3.Connection | None = None) -> StaffDirectory:
    """加载并聚合全部可用内部人员来源，返回统一 StaffDirectory。"""
    directory = StaffDirectory()
    # 1) 兰芯联络人导出 JSON + contacts.sqlite3
    _ingest_contacts_export(directory, _contacts_export_path())
    _ingest_contacts_sqlite(directory, _contacts_db_path())
    # 2) 各业务系统收件人文件 / phone_open_ids.json
    _ingest_recipient_files(directory, _recipient_file_paths())
    # 3) 只读 Casdoor 数据库（提供 手机号 -> 真实中文名 映射）
    _ingest_casdoor_sqlite(directory, _casdoor_db_path())
    # 4) LanClaw 自身 phone_cache 与历史 notify_logs
    _ingest_lanclaw_db(directory, conn)
    return directory.finalize()


def resolve_phone_to_open_id(conn: sqlite3.Connection, phone: str) -> tuple[str, str]:
    """从 phone_cache 与统一人员目录查询 11 位手机号对应的 (open_id, name)。"""
    d = normalize_mobile(phone)
    if not (len(d) == 11 and d.startswith("1")):
        return "", ""
    oid = ""
    nm = ""
    try:
        row = conn.execute("SELECT open_id, name FROM phone_cache WHERE phone=?", (d,)).fetchone()
        if row:
            oid = str(row["open_id"] or "").strip()
            nm = _clean_real_name(row["name"])
    except Exception:  # noqa: BLE001
        pass
    if oid and nm:
        return oid, nm

    directory = load_directory(conn)
    hit = directory.by_phone.get(d)
    if hit:
        oid = oid or str(hit.get("open_id") or "").strip()
        nm = nm or _clean_real_name(hit.get("name"))
    if oid:
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO phone_cache(phone, open_id, name, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        open_id = CASE WHEN excluded.open_id <> '' THEN excluded.open_id ELSE phone_cache.open_id END,
                        name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE phone_cache.name END,
                        updated_at = excluded.updated_at
                    """,
                    (d, oid, nm, config.beijing_now_str()),
                )
        except Exception:  # noqa: BLE001
            pass
    return oid, nm


def upsert_phone_cache(conn: sqlite3.Connection, phone: str, open_id: str, name: str = "") -> None:
    d = normalize_mobile(phone)
    oid = str(open_id or "").strip()
    if not (len(d) == 11 and d.startswith("1") and oid):
        return
    nm = _clean_real_name(name)
    with conn:
        conn.execute(
            """
            INSERT INTO phone_cache(phone, open_id, name, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(phone) DO UPDATE SET
                open_id = CASE WHEN excluded.open_id <> '' THEN excluded.open_id ELSE phone_cache.open_id END,
                name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE phone_cache.name END,
                updated_at = excluded.updated_at
            """,
            (d, oid, nm, config.beijing_now_str()),
        )


def sync_directory_and_backfill(conn: sqlite3.Connection) -> dict[str, int]:
    """回填 phone_cache，并批量补齐 notify_logs / rule_audit_logs / system_rules_registry 中的真实姓名。"""
    directory = load_directory(conn)
    now_str = config.beijing_now_str()
    pc_count = 0
    logs_updated = 0
    audit_updated = 0

    with conn:
        # 1) 回填 phone_cache
        for ph, rec in directory.by_phone.items():
            oid = str(rec.get("open_id") or "").strip()
            nm = _clean_real_name(rec.get("name"))
            if not oid:
                continue
            conn.execute(
                """
                INSERT INTO phone_cache(phone, open_id, name, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    open_id = CASE WHEN excluded.open_id <> '' THEN excluded.open_id ELSE phone_cache.open_id END,
                    name = CASE WHEN excluded.name <> '' THEN excluded.name ELSE phone_cache.name END,
                    updated_at = excluded.updated_at
                """,
                (ph, oid, nm, now_str),
            )
            pc_count += 1

        # 2) 回填所有历史 notify_logs 中空白 / 占位词 / 手机号 / 脱敏号 recipient_name
        rows = conn.execute(
            """
            SELECT id, sub_type, recipient_key, recipient_name, recipient_role, store_code, store_name
            FROM notify_logs
            """
        ).fetchall()
        for row in rows:
            cur_name = str(row["recipient_name"] or "").strip()
            if not is_placeholder_or_phone_name(cur_name):
                continue
            sub_type = str(row["sub_type"] or "").strip()
            rk = str(row["recipient_key"] or "").strip()
            is_grp = sub_type in _GROUP_SUBTYPES or rk.startswith("oc_")
            resolved = directory.resolve_name(
                open_id=rk if rk.startswith("ou_") else "",
                phone=rk if (len(normalize_mobile(rk)) == 11) else "",
                recipient_key=rk,
                recipient_name=cur_name,
                recipient_role=str(row["recipient_role"] or ""),
                store_code=str(row["store_code"] or ""),
                store_name=str(row["store_name"] or ""),
                is_group=is_grp,
            )
            if resolved and resolved != cur_name:
                conn.execute(
                    "UPDATE notify_logs SET recipient_name = ? WHERE id = ?",
                    (resolved, int(row["id"])),
                )
                logs_updated += 1

        # 3) 回填历史系统名称（lanclaw -> LanClaw 云爪通知中心；cleaner -> 企业微信管理）
        conn.execute(
            "UPDATE notify_logs SET system_name = 'LanClaw 云爪通知中心' WHERE system_id = 'lanclaw' AND system_name <> 'LanClaw 云爪通知中心'"
        )
        conn.execute(
            "UPDATE rule_audit_logs SET system_name = 'LanClaw 云爪通知中心' WHERE system_id = 'lanclaw' AND system_name <> 'LanClaw 云爪通知中心'"
        )
        conn.execute(
            "UPDATE notify_logs SET system_name = '企业微信管理' WHERE system_id = 'cleaner' AND system_name <> '企业微信管理'"
        )
        conn.execute(
            "UPDATE rule_audit_logs SET system_name = '企业微信管理' WHERE system_id = 'cleaner' AND system_name <> '企业微信管理'"
        )
        conn.execute(
            "UPDATE system_rules_registry SET system_name = '企业微信管理' WHERE system_id = 'cleaner' AND system_name <> '企业微信管理'"
        )

        # 4) 回填 rule_audit_logs.actor 与 system_rules_registry.updated_by 中的手机号
        aud_rows = conn.execute("SELECT id, actor FROM rule_audit_logs").fetchall()
        for row in aud_rows:
            cur_actor = str(row["actor"] or "").strip()
            if not cur_actor or not is_phone_like(cur_actor):
                continue
            new_actor = directory.resolve_actor(cur_actor)
            if new_actor and new_actor != cur_actor:
                conn.execute("UPDATE rule_audit_logs SET actor = ? WHERE id = ?", (new_actor, int(row["id"])))
                audit_updated += 1

        reg_rows = conn.execute("SELECT system_id, updated_by, rules_json FROM system_rules_registry").fetchall()
        from lanxin_auth.lanclaw import is_removed_group_assign_rule

        for row in reg_rows:
            sid_r = str(row["system_id"] or "")
            cur_by = str(row["updated_by"] or "").strip()
            if cur_by and is_phone_like(cur_by):
                new_by = directory.resolve_actor(cur_by)
                if new_by and new_by != cur_by:
                    conn.execute(
                        "UPDATE system_rules_registry SET updated_by = ? WHERE system_id = ?",
                        (new_by, sid_r),
                    )
                    audit_updated += 1
            if sid_r == "groups":
                try:
                    parsed_rules = json.loads(str(row["rules_json"] or "[]"))
                except ValueError:
                    parsed_rules = []
                if isinstance(parsed_rules, list):
                    kept = [r for r in parsed_rules if not is_removed_group_assign_rule(r, system_id="groups")]
                    if len(kept) != len(parsed_rules):
                        conn.execute(
                            "UPDATE system_rules_registry SET rules_json = ? WHERE system_id = ?",
                            (json.dumps(kept, ensure_ascii=False), sid_r),
                        )

    return {
        "phone_cache_upserted": pc_count,
        "logs_updated": logs_updated,
        "audit_updated": audit_updated,
    }


def resolve_recipient_name(
    conn: sqlite3.Connection,
    *,
    open_id: str = "",
    phone: str = "",
    recipient_key: str = "",
    recipient_name: str = "",
    recipient_role: str = "",
    store_code: str = "",
    store_name: str = "",
    is_group: bool = False,
) -> str:
    directory = load_directory(conn)
    return directory.resolve_name(
        open_id=open_id,
        phone=phone,
        recipient_key=recipient_key,
        recipient_name=recipient_name,
        recipient_role=recipient_role,
        store_code=store_code,
        store_name=store_name,
        is_group=is_group,
    )


def resolve_actor_name(conn: sqlite3.Connection, raw_actor: str, *, display: str = "") -> str:
    directory = load_directory(conn)
    return directory.resolve_actor(raw_actor, display=display)


def find_person_for_actor(conn: sqlite3.Connection, actor_name: str, display: str = "") -> dict[str, str] | None:
    directory = load_directory(conn)
    return directory.find_person_for_actor(actor_name, display=display)


def list_directory_options(conn: sqlite3.Connection) -> list[dict[str, str]]:
    directory = load_directory(conn)
    return directory.options()
