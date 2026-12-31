"""种子导入 CLI：从既有 store_directory.json 或飞书多维表格 NDJSON/JSON 导入门店与联系人。

特性：
- 默认仅允许导入空库（防止误覆盖线上数据）；需显式 --replace 才覆盖重建。
- 自动合并「华中1区/华中2区」为「华中区」，自动清洗店名中的换行/多余空白。
- 默认保留来源中的 LanClaw open_id（导入自 lark-cli NDJSON 时应传 --strip-open-ids 并配合 --resolve-feishu，
  防止把 lark-cli 的跨应用 open_id 混入 LanClaw 通知链路）。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import config, db, export, feishu, ops

_MANAGER_NAME_RE = re.compile(r"^门店售后业务负责人([1-4])?$")
_MANAGER_PHONE_RE = re.compile(r"^售后业务负责人手机号([1-4])?$")


def _parse_bitable_user(value: Any) -> tuple[str, str]:
    items = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
    for item in items:
        if not isinstance(item, dict):
            continue
        name = ops.clean_text(item.get("name") or item.get("en_name"))
        oid = ops.clean_text(item.get("id") or item.get("open_id"))
        if name or oid:
            return name, oid
    return "", ""


def _parse_bitable_row(fields: dict[str, Any], *, keep_open_ids: bool) -> dict[str, Any] | None:
    code = ops.normalize_code(fields.get("店代码") or fields.get("门店编码"))
    if not code:
        return None
    name = ops.clean_text(fields.get("店名称") or fields.get("门店名称")) or code
    region = ops.normalize_region(fields.get("区域"))
    sup_name, sup_oid = _parse_bitable_user(fields.get("督导"))
    sup_phone = ops.normalize_phone(fields.get("督导手机号"), strict=False)
    if not keep_open_ids:
        sup_oid = ""

    users: dict[tuple[int, bool], tuple[str, str]] = {}
    phones: dict[tuple[int, bool], str] = {}
    for raw_k, val in fields.items():
        k = re.sub(r"\s+", "", str(raw_k or ""))
        m = _MANAGER_NAME_RE.match(k)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            u_name, u_oid = _parse_bitable_user(val)
            if not keep_open_ids:
                u_oid = ""
            if (u_name or u_oid) and slot_key not in users:
                users[slot_key] = (u_name, u_oid)
            continue
        m = _MANAGER_PHONE_RE.match(k)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            p = ops.normalize_phone(val, strict=False)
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

    return {
        "code": code,
        "name": name,
        "region": region,
        "province": ops.clean_text(fields.get("门店省")),
        "city": ops.clean_text(fields.get("门店市")),
        "district": ops.clean_text(fields.get("门店区")),
        "supervisor": {"name": sup_name, "phone": sup_phone, "open_id": sup_oid},
        "service_managers": managers,
    }


def _parse_directory_row(item: dict[str, Any], *, keep_open_ids: bool) -> dict[str, Any] | None:
    code = ops.normalize_code(item.get("code"))
    if not code:
        return None
    sup_raw = item.get("supervisor") or {}
    sup = {
        "name": ops.clean_text(sup_raw.get("name")),
        "phone": ops.normalize_phone(sup_raw.get("phone"), strict=False),
        "open_id": ops.clean_text(sup_raw.get("open_id")) if keep_open_ids else "",
    }
    raw_mgrs = item.get("service_managers")
    if not isinstance(raw_mgrs, list):
        single = item.get("service_manager")
        raw_mgrs = [single] if isinstance(single, dict) else []
    managers = []
    for m in raw_mgrs:
        if not isinstance(m, dict):
            continue
        name = ops.clean_text(m.get("name"))
        phone = ops.normalize_phone(m.get("phone"), strict=False)
        oid = ops.clean_text(m.get("open_id")) if keep_open_ids else ""
        if name or phone or oid:
            managers.append({"name": name, "phone": phone, "open_id": oid})
    return {
        "code": code,
        "name": ops.clean_text(item.get("name")) or code,
        "region": ops.normalize_region(item.get("region")),
        "province": ops.clean_text(item.get("province")),
        "city": ops.clean_text(item.get("city")),
        "district": ops.clean_text(item.get("district")),
        "supervisor": sup,
        "service_managers": managers,
    }


def load_source_records(path: str | Path, *, keep_open_ids: bool = True) -> list[dict[str, Any]]:
    src = Path(path)
    text = src.read_text(encoding="utf-8").strip()
    if not text:
        return []
    rows: list[dict[str, Any]] = []
    # 先尝试整文件 JSON，再按 NDJSON 逐行解析
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = [json.loads(line) for line in text.splitlines() if line.strip()]

    if isinstance(parsed, dict) and isinstance(parsed.get("stores"), list):
        for item in parsed["stores"]:
            if isinstance(item, dict):
                rec = _parse_directory_row(item, keep_open_ids=keep_open_ids)
                if rec:
                    rows.append(rec)
    elif isinstance(parsed, list):
        for item in parsed:
            if not isinstance(item, dict):
                continue
            fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
            if "店代码" in fields or "门店编码" in fields:
                rec = _parse_bitable_row(fields, keep_open_ids=keep_open_ids)
            else:
                rec = _parse_directory_row(fields, keep_open_ids=keep_open_ids)
            if rec:
                rows.append(rec)
    return rows


def seed_database(
    conn: sqlite3.Connection,
    source_path: str | Path,
    *,
    keep_open_ids: bool = True,
    resolve_feishu: bool = False,
    replace: bool = False,
    actor: str = "seed",
    export_out: str | Path | None = None,
    resolver: feishu.PhoneResolver | None = None,
) -> dict[str, Any]:
    existing = conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0]
    if existing and not replace:
        raise RuntimeError(f"数据库已有 {existing} 家门店，拒绝覆盖导入（如需重建请显式传 --replace）")

    records = load_source_records(source_path, keep_open_ids=keep_open_ids)
    if not records:
        raise RuntimeError(f"源文件未解析出有效门店：{source_path}")

    # 批量预先解析缺失的 open_id（若开启 resolve_feishu）
    resolved_map: dict[str, str] = {}
    if resolve_feishu:
        phones_needed: list[str] = []
        for rec in records:
            if rec["supervisor"]["phone"] and not rec["supervisor"]["open_id"]:
                phones_needed.append(rec["supervisor"]["phone"])
            for m in rec["service_managers"]:
                if m["phone"] and not m["open_id"]:
                    phones_needed.append(m["phone"])
        fn = resolver or (feishu.resolve_phones_batch if feishu.feishu_enabled() else None)
        if fn is not None and phones_needed:
            resolved_map = fn(phones_needed) or {}

    now = config.now_beijing()
    seen: set[str] = set()
    imported = 0
    with conn:
        if replace:
            conn.execute("DELETE FROM store_contacts")
            conn.execute("DELETE FROM stores")
        for seq, rec in enumerate(records, start=1):
            code = rec["code"]
            if code in seen:
                continue
            seen.add(code)
            sup = dict(rec["supervisor"])
            if sup["phone"] and not sup["open_id"]:
                sup["open_id"] = resolved_map.get(sup["phone"], "")
            mgrs = []
            for m in rec["service_managers"][:4]:
                item = dict(m)
                if item["phone"] and not item["open_id"]:
                    item["open_id"] = resolved_map.get(item["phone"], "")
                mgrs.append(item)
            conn.execute(
                "INSERT INTO stores("
                "  code, name, region, province, city, district, status, "
                "  retired_at, retired_reason, retired_by, note, seq, "
                "  created_at, updated_at, created_by, updated_by"
                ") VALUES (?, ?, ?, ?, ?, ?, 'active', '', '', '', '', ?, ?, ?, ?, ?)",
                (
                    code,
                    rec["name"],
                    rec["region"],
                    rec["province"],
                    rec["city"],
                    rec["district"],
                    seq,
                    now,
                    now,
                    actor,
                    actor,
                ),
            )
            ops._write_contacts(conn, code, sup, mgrs, now)
            imported += 1
        db.set_meta(conn, "seeded_at", now)
        db.set_meta(conn, "seed_source", Path(source_path).name)
        ops._record_audit(
            conn,
            actor=actor,
            actor_role="admin",
            action="seed",
            store_code="",
            store_name="",
            summary=f"初始化导入 {imported} 家门店",
            diff={"imported": imported, "source": Path(source_path).name},
            ts=now,
        )

    export_ok = False
    if export_out is not None:
        export.export_directory(conn, export_out)
        export_ok = True

    stats = ops.get_stats(conn)
    return {
        "imported": imported,
        "regions": stats["regions"],
        "missing_manager_count": stats["missing_manager_count"],
        "missing_open_id_count": stats["missing_open_id_count"],
        "exported": export_ok,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="从 store_directory.json 或飞书多维表格导出文件初始化兰芯联络人数据库")
    parser.add_argument("--source", required=True, help="源 JSON 或 NDJSON 文件路径")
    parser.add_argument("--db", default=None, help="目标 SQLite 路径")
    parser.add_argument("--export", default=None, help="导入后同步导出的 store_directory.json 路径（默认写 CONTACTS_EXPORT_PATH）")
    parser.add_argument("--no-export", action="store_true", help="导入后不导出 JSON")
    parser.add_argument("--strip-open-ids", action="store_true", help="丢弃源文件里的 open_id（从 lark-cli NDJSON 导入时必选）")
    parser.add_argument("--resolve-feishu", action="store_true", help="使用 LanClaw 凭据在线补全缺失的 open_id")
    parser.add_argument("--replace", action="store_true", help="清空现有门店与联系人后重新导入")
    args = parser.parse_args()

    conn = db.connect(args.db)
    try:
        out_path = None if args.no_export else config.export_path(args.export)
        res = seed_database(
            conn,
            args.source,
            keep_open_ids=not args.strip_open_ids,
            resolve_feishu=args.resolve_feishu,
            replace=args.replace,
            export_out=out_path,
        )
        print(
            f"[lanxin_contacts.seed] 导入 {res['imported']} 家门店，区域 {res['regions']}，"
            f"缺售后负责人 {res['missing_manager_count']} 家，缺飞书ID {res['missing_open_id_count']} 家"
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
