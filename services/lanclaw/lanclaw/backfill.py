"""各业务系统既有真实发送日志与待办台账幂等汇聚脚本。

用于在首次部署或巡检时，将各子系统历史已落盘的真实发送记录按 `event_uid` 幂等导入 LanClaw 通知控制台，
确保历史每日各系统通知与待办统计完整连续（绝不伪造数据，重复执行零重复插入）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from lanxin_auth.lanclaw import NotifyConfigStore, normalize_mobile

from . import config, db, service


def _clean_ts(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if "+08:00" in s:
        s = s.split("+08:00", 1)[0]
    s = s.replace("T", " ")
    return s[:19] if len(s) >= 19 else (f"{s} 09:00:00" if len(s) == 10 else s)


def _import_nss(conn: sqlite3.Connection, nss_dir: Path) -> int:
    sent_path = nss_dir / "data" / "sent_log.json"
    if not sent_path.is_file():
        return 0
    try:
        data = json.loads(sent_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    count = 0
    for item in (data.get("items") if isinstance(data, dict) else []) or []:
        if not isinstance(item, dict):
            continue
        ts = _clean_ts(item.get("sent_at"))
        if not ts:
            continue
        key = str(item.get("key") or item.get("vin") or "")
        vin = str(item.get("vin") or "")
        rule_name = str(item.get("rule_name") or "90天NSS调研前日提醒")
        store_name = str(item.get("store") or "")
        region = str(item.get("region") or "")
        feishu_tasks = item.get("feishu_tasks") if isinstance(item.get("feishu_tasks"), dict) else {}
        for idx, rec in enumerate(item.get("recipients") or []):
            if not isinstance(rec, dict):
                continue
            oid = str(rec.get("open_id") or "").strip()
            nm = str(rec.get("name") or "").strip()
            role = "store" if rec.get("role") == "manager" else str(rec.get("role") or "store")
            rkey = oid or nm
            if not rkey:
                continue
            lid = service.insert_log(
                conn,
                created_at=ts,
                system_id="nss",
                scene=rule_name,
                rule_id=str(item.get("rule_id") or "nss_90d_reminder"),
                channel="notify",
                sub_type="text",
                recipient_key=rkey,
                recipient_name=nm or "收件人",
                recipient_role=role,
                region=region,
                store_name=store_name,
                biz_key=vin,
                title=f"NSS 问卷回访提醒 · {store_name or vin[-6:]}",
                content_preview=f"车辆 {vin} 即将收到满意度调研问卷，请及时跟进回访。",
                status="sent",
                event_uid=f"hist:nss:notify:{key}:{rkey}:{idx}",
            )
            if lid:
                count += 1
            t_guid = str(rec.get("task_guid") or feishu_tasks.get(oid) or "").strip()
            if t_guid:
                lid2 = service.insert_log(
                    conn,
                    created_at=ts,
                    system_id="nss",
                    scene=rule_name,
                    rule_id=str(item.get("rule_id") or "nss_90d_reminder"),
                    channel="todo",
                    sub_type="todo_create",
                    recipient_key=rkey,
                    recipient_name=nm or "收件人",
                    recipient_role=role,
                    region=region,
                    store_name=store_name,
                    biz_key=vin,
                    title=f"[{rule_name}] {store_name} {vin[-6:]}".strip(),
                    content_preview=f"车辆 {vin} 问卷回访待办",
                    status="sent",
                    remote_id=t_guid,
                    event_uid=f"hist:nss:todo:{key}:{t_guid}",
                )
                if lid2:
                    count += 1
    return count


def _import_vip(conn: sqlite3.Connection, vip_dir: Path) -> int:
    sent_path = vip_dir / "data" / "sent_tasks.json"
    if not sent_path.is_file():
        return 0
    try:
        data = json.loads(sent_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    tasks = data.get("tasks") if isinstance(data, dict) and isinstance(data.get("tasks"), dict) else data
    if not isinstance(tasks, dict):
        return 0
    count = 0
    for task_code, entry in tasks.items():
        if not isinstance(entry, dict):
            continue
        ts = _clean_ts(entry.get("sent_at") or entry.get("notified_at") or entry.get("updated_at"))
        if not ts:
            continue
        store_name = str(entry.get("store_name") or "")
        region = str(entry.get("region") or "")
        vin = str(entry.get("vin") or "")
        recips = entry.get("recipients") or entry.get("notified") or []
        if isinstance(recips, list):
            for idx, rec in enumerate(recips):
                if isinstance(rec, str):
                    rkey, nm, role, guid = rec, rec, "supervisor", ""
                elif isinstance(rec, dict):
                    oid = str(rec.get("open_id") or "").strip()
                    ph = normalize_mobile(rec.get("phone") or "")
                    nm = str(rec.get("name") or "").strip()
                    rkey = oid or ph or nm
                    role = str(rec.get("role") or "supervisor")
                    guid = str(rec.get("task_guid") or "").strip()
                else:
                    continue
                if not rkey:
                    continue
                lid = service.insert_log(
                    conn,
                    created_at=ts,
                    system_id="vip",
                    scene="VIP 客户保养招揽跟进提醒",
                    rule_id="vip_maintenance_due",
                    channel="notify",
                    sub_type="interactive",
                    recipient_key=rkey,
                    recipient_name=nm or "VIP提醒接收人",
                    recipient_role=role,
                    region=region,
                    store_name=store_name,
                    biz_key=str(task_code),
                    title=f"VIP 客户保养提醒 · {store_name or task_code}",
                    content_preview=f"任务 {task_code}（车辆 {vin}）保养跟进提醒",
                    status="sent",
                    event_uid=f"hist:vip:notify:{task_code}:{rkey}:{idx}",
                )
                if lid:
                    count += 1
                if guid:
                    lid2 = service.insert_log(
                        conn,
                        created_at=ts,
                        system_id="vip",
                        scene="VIP 客户保养招揽跟进提醒",
                        rule_id="vip_maintenance_due",
                        channel="todo",
                        sub_type="todo_create",
                        recipient_key=rkey,
                        recipient_name=nm or "VIP提醒接收人",
                        recipient_role=role,
                        region=region,
                        store_name=store_name,
                        biz_key=str(task_code),
                        title=f"VIP 保养跟进：{store_name or task_code}",
                        content_preview=f"任务 {task_code} 保养跟进待办",
                        status="sent",
                        remote_id=guid,
                        event_uid=f"hist:vip:todo:{task_code}:{guid}",
                    )
                    if lid2:
                        count += 1
        todo_map = entry.get("feishu_tasks") or entry.get("task_guids")
        if isinstance(todo_map, dict):
            for oid, guid in todo_map.items():
                if oid and guid:
                    lid3 = service.insert_log(
                        conn,
                        created_at=ts,
                        system_id="vip",
                        scene="VIP 客户保养招揽跟进提醒",
                        rule_id="vip_maintenance_due",
                        channel="todo",
                        sub_type="todo_create",
                        recipient_key=str(oid),
                        recipient_name="跟进负责人",
                        region=region,
                        store_name=store_name,
                        biz_key=str(task_code),
                        title=f"VIP 保养跟进：{store_name or task_code}",
                        content_preview=f"任务 {task_code} 保养跟进待办",
                        status="sent",
                        remote_id=str(guid),
                        event_uid=f"hist:vip:todomap:{task_code}:{guid}",
                    )
                    if lid3:
                        count += 1
    return count


def _import_accident(conn: sqlite3.Connection, acc_dir: Path) -> int:
    log_path = acc_dir / "data" / "followup" / "followup_log.jsonl"
    if not log_path.is_file():
        return 0
    count = 0
    for idx, line in enumerate(log_path.read_text(encoding="utf-8", errors="replace").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = _clean_ts(row.get("ts") or row.get("sent_at"))
        if not ts:
            continue
        action = str(row.get("action") or "")
        st_raw = str(row.get("status") or "")
        if st_raw == "dry_run" or row.get("dry_run"):
            continue
        oid = str(row.get("open_id") or "").strip()
        ph = normalize_mobile(row.get("phone") or "")
        nm = str(row.get("name") or row.get("recipient_name") or "").strip()
        rkey = oid or ph or nm
        vin = str(row.get("vin") or "")
        store_name = str(row.get("store_name") or "")
        region = str(row.get("region") or "")
        rule_no = row.get("rule")
        scene_map = {1: "事故车进店超期跟进提醒", 2: "门店每日在修事故车汇总", 3: "区域事故车日报", 4: "全国事故车日报", 5: "全国事故车日报"}
        scene = scene_map.get(rule_no, "事故车跟进提醒")

        is_todo = "todo" in action or bool(row.get("todo_action")) and not row.get("phone") and action.startswith("todo")
        if is_todo:
            st = "completed" if "complete" in action and st_raw != "failed" else ("failed" if st_raw == "failed" else "sent")
            sub_t = "todo_complete" if "complete" in action else "todo_create"
            lid = service.insert_log(
                conn,
                created_at=ts,
                system_id="accident",
                scene=scene,
                channel="todo",
                sub_type=sub_t,
                recipient_key=rkey,
                recipient_name=nm or "跟进责任人",
                recipient_role=str(row.get("role") or "store"),
                region=region,
                store_name=store_name,
                biz_key=vin,
                title=f"事故车超期跟进：{store_name} {vin[-8:]}".strip(),
                content_preview=f"事故维修车辆 {vin} 跟进待办",
                status=st,
                remote_id=str(row.get("task_guid") or ""),
                event_uid=f"hist:accident:{idx}:{ts}:{rkey}:todo",
            )
            if lid:
                count += 1
        elif st_raw in ("sent", "failed"):
            lid = service.insert_log(
                conn,
                created_at=ts,
                system_id="accident",
                scene=scene,
                channel="notify",
                sub_type="interactive",
                recipient_key=rkey,
                recipient_name=nm or (f"{ph[:3]}****{ph[-4:]}" if len(ph) == 11 else "收件人"),
                recipient_role=str(row.get("role") or "store"),
                region=region,
                store_name=store_name,
                biz_key=vin,
                title=f"{scene} · {store_name or region or '汇总'}",
                content_preview=f"车辆 {vin} 跟进提醒" if vin else f"{scene}已推送",
                status=st_raw,
                event_uid=f"hist:accident:{idx}:{ts}:{rkey}:notify",
            )
            if lid:
                count += 1
            if row.get("task_guid") and row.get("todo_action") in ("created", "updated"):
                lid2 = service.insert_log(
                    conn,
                    created_at=ts,
                    system_id="accident",
                    scene=scene,
                    channel="todo",
                    sub_type="todo_create",
                    recipient_key=rkey,
                    recipient_name=nm or "跟进责任人",
                    recipient_role=str(row.get("role") or "store"),
                    region=region,
                    store_name=store_name,
                    biz_key=vin,
                    title=f"超期事故车跟进：{store_name} {vin[-8:]}".strip(),
                    content_preview=f"车辆 {vin} 超期跟进待办",
                    status="sent",
                    remote_id=str(row.get("task_guid") or ""),
                    event_uid=f"hist:accident:{idx}:{row['task_guid']}:inlinetodo",
                )
                if lid2:
                    count += 1
    return count


def _import_contacts(conn: sqlite3.Connection, contacts_db: Path) -> int:
    if not contacts_db.is_file():
        return 0
    count = 0
    try:
        src = sqlite3.connect(f"file:{contacts_db}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
    except Exception:  # noqa: BLE001
        return 0
    try:
        tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "feishu_todos" in tables:
            for r in src.execute("SELECT * FROM feishu_todos").fetchall():
                d = dict(r)
                ts = _clean_ts(d.get("created_at") or d.get("updated_at"))
                if not ts:
                    continue
                guid = str(d.get("task_guid") or "")
                oid = str(d.get("recipient_open_id") or "")
                st = "completed" if str(d.get("status")) == "completed" else "sent"
                lid = service.insert_log(
                    conn,
                    created_at=ts,
                    system_id="contacts",
                    scene="门店联络人信息缺漏每日巡检提醒",
                    rule_id="contacts_incomplete_patrol",
                    channel="todo",
                    sub_type="todo_create",
                    recipient_key=oid,
                    recipient_name="门店/区域责任人",
                    recipient_role=str(d.get("recipient_role") or "supervisor"),
                    store_code=str(d.get("store_code") or ""),
                    biz_key=str(d.get("store_code") or ""),
                    title=str(d.get("summary") or "补全门店联系人信息"),
                    content_preview="门店联络人或飞书账号缺漏待补全",
                    status=st,
                    remote_id=guid,
                    event_uid=f"hist:contacts:todo:{d.get('store_code')}:{oid}:{guid}",
                )
                if lid:
                    count += 1
    finally:
        src.close()
    return count


def _import_district(conn: sqlite3.Connection, dist_dir: Path) -> int:
    manifest = dist_dir / "output" / "pipeline_manifest.json"
    if not manifest.is_file():
        return 0
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(data, dict) or not data.get("feishu"):
        return 0
    ts = _clean_ts(data.get("finishedAt") or data.get("startedAt"))
    if not ts:
        return 0
    count = 0
    feishu_info = data.get("feishu") or {}
    wh = feishu_info.get("webhook") if isinstance(feishu_info, dict) else None
    period = f"{data.get('year', '')} Q{data.get('quarter', '')}".strip()
    if isinstance(wh, dict):
        lid = service.insert_log(
            conn,
            created_at=ts,
            system_id="district",
            scene="业务数据同步与区域日报完成通知",
            rule_id="district_sync_completed",
            channel="notify",
            sub_type="webhook",
            recipient_key="district_group_webhook",
            recipient_name="飞书群组机器人",
            recipient_role="group",
            biz_key=period,
            title=f"区域报表已生成（{period}）",
            content_preview=str(Path(str(data.get("report") or "")).name or "区域各指标情况一览日报"),
            status="sent" if wh.get("ok") else "failed",
            event_uid=f"hist:district:wh:{ts}",
        )
        if lid:
            count += 1
    im = feishu_info.get("im") if isinstance(feishu_info, dict) else None
    if isinstance(im, dict):
        for nm in im.get("sent") or []:
            lid2 = service.insert_log(
                conn,
                created_at=ts,
                system_id="district",
                scene="业务数据同步与区域日报完成通知",
                rule_id="district_sync_completed",
                channel="notify",
                sub_type="interactive",
                recipient_key=str(nm),
                recipient_name=str(nm),
                recipient_role="national",
                biz_key=period,
                title=f"区域报表已生成（{period}）",
                content_preview="区域指标日报卡片及附件已私聊下发",
                status="sent",
                event_uid=f"hist:district:im:{ts}:{nm}",
            )
            if lid2:
                count += 1
    return count


def sync_all_default_system_rules(conn: sqlite3.Connection, prod_root: Path | None = None) -> int:
    """将全部 8 个业务系统的通知规则快照注册进 LanClaw 控制台。"""
    from lanxin_auth.lanclaw import SYSTEM_CATALOG

    existing = service.get_registered_systems_rules(conn)
    synced = 0
    for sid, spec in SYSTEM_CATALOG.items():
        if sid not in existing:
            service.save_system_rules_registry(
                conn,
                sid,
                spec.get("default_rules") or [],
                system_name=spec["name"],
                manage_path=spec.get("manage_path", "/notifications"),
            )
            synced += 1
    return synced


def run_backfill(
    conn: sqlite3.Connection,
    *,
    workspace_root: Path,
    run_data_dir: Path | None = None,
) -> dict[str, int]:
    mid = workspace_root / "lanxin-Mid-platform- digitalization"
    nss_dir = workspace_root / "NSS_Questionnaire_Reminder"
    acc_dir = workspace_root / "accident-vehicle-reminder"
    vip_dir = (workspace_root / "lanxin-vip-custom-alert") if (workspace_root / "lanxin-vip-custom-alert").exists() else (mid / "lanxin-vip-custom-alert")
    dist_dir = (workspace_root / "lanxin_dms_sync") if (workspace_root / "lanxin_dms_sync").exists() else (mid / "报表项目")

    contacts_db = (
        (run_data_dir / "contacts" / "contacts.sqlite3")
        if (run_data_dir and (run_data_dir / "contacts" / "contacts.sqlite3").is_file())
        else (workspace_root / "lanxin-contacts" / "data" / "contacts.sqlite3")
    )

    stats = {
        "nss": _import_nss(conn, nss_dir),
        "vip": _import_vip(conn, vip_dir),
        "accident": _import_accident(conn, acc_dir),
        "contacts": _import_contacts(conn, contacts_db),
        "district": _import_district(conn, dist_dir),
        "systems_registered": sync_all_default_system_rules(conn, workspace_root),
    }
    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="LanClaw 历史发送记录幂等汇聚")
    parser.add_argument("--workspace", default=str(config.PROJECT_ROOT.parent))
    parser.add_argument("--run-data", default="/var/lib/lanxin-retention/data")
    args = parser.parse_args()
    conn = db.connect()
    try:
        res = run_backfill(
            conn,
            workspace_root=Path(args.workspace).resolve(),
            run_data_dir=Path(args.run_data) if Path(args.run_data).exists() else None,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
