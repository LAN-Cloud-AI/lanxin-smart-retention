#!/usr/bin/env python3
"""幂等清理历史「指派未归属门店客户群」飞书待办并注销对应历史规则。

用法：
  # 1) 先演练核对数量（默认 --dry-run，不调飞书 DELETE、不改库）
  python scripts/cancel_group_assign_todos.py --dry-run

  # 2) 确认无误后正式执行删除、置 notify_logs.status='cancelled' 并清理规则注册表
  python scripts/cancel_group_assign_todos.py --execute

约束：
- 幂等：飞书 Task v2 返回 HTTP 404 / 错误码 1470404（任务已不存在）视为清理成功；可安全重复执行。
- 隐私：严禁打印任何手机号、open_id、姓名或凭据令牌，仅输出脱敏汇总计数。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = PROJECT_ROOT.parent
for _p in (PROJECT_ROOT, WORKSPACE_ROOT / "lanxin-1" / "lanxin-auth", WORKSPACE_ROOT / "lanxin-auth"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from dotenv import load_dotenv

from lanxin_auth.lanclaw import is_removed_group_assign_rule
from lanclaw import config, db
from lanclaw.feishu_provider import FeishuProvider

PROD_DEFAULT_DB = Path("/var/lib/lanxin-retention/data/lanclaw/lanclaw.sqlite3")
PROD_DEFAULT_GROUPS_RULES_CANDIDATES = (
    Path("/var/lib/lanxin-retention/data/store-groups/lanclaw_notify_rules.json"),
    Path("/var/lib/lanxin-retention/data/store-groups/notify_rules.json"),
)


def _is_group_assign_todo_row(row: sqlite3.Row | dict[str, Any]) -> bool:
    """判定 notify_logs 行是否为已下线的「未归属门店客户群指派」历史飞书待办。"""
    if str(row["channel"] or "").strip().lower() != "todo":
        return False
    if str(row["status"] or "").strip().lower() == "cancelled":
        return False
    rule_id = str(row["rule_id"] or "").strip().lower()
    if rule_id in ("groups_unassigned_alert", "unassigned_group_detected", "pending_groups"):
        return True
    if "unassigned_group" in rule_id or "pending_group" in rule_id:
        return True
    hay = " ".join(
        str(row[k] or "")
        for k in ("title", "scene", "content_preview")
    )
    if any(kw in hay for kw in ("未归属门店客户群", "指派未归属门店客户群", "客户群归属", "待指派客户群", "客户群待指派门店", "unassigned_group", "pending_group")):
        return True
    if "未归属" in hay and "群" in hay:
        return True
    if "指派" in hay and "客户群" in hay:
        return True
    return False


def _default_db_path() -> Path:
    env_db = (os.getenv("LANCLAW_DB") or "").strip()
    if env_db:
        return Path(env_db)
    if PROD_DEFAULT_DB.is_file():
        return PROD_DEFAULT_DB
    return config.db_path()


def _clean_groups_rules_file(path: Path, *, execute: bool) -> int:
    if not path.is_file():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return 0
    if isinstance(raw, dict) and isinstance(raw.get("rules"), list):
        rules = raw["rules"]
        kept = [r for r in rules if not is_removed_group_assign_rule(r, system_id="groups")]
        removed = len(rules) - len(kept)
        if removed > 0 and execute:
            updated = dict(raw)
            updated["rules"] = kept
            fd, tmp_name = tempfile.mkstemp(prefix=".hc-clean-", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(updated, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp_name, path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return removed
    return 0


def run_cleanup(
    db_path: str | Path,
    *,
    execute: bool = False,
    provider: FeishuProvider | None = None,
    groups_rules_file: str | Path | None = None,
) -> dict[str, Any]:
    """扫描并（在 execute=True 时）删除全部历史客户群归属飞书待办、更新日志状态与规则注册表。"""
    p_db = Path(db_path)
    if not p_db.is_file():
        raise FileNotFoundError(f"LanClaw SQLite 数据库不存在: {p_db}")

    conn = db.connect(p_db)
    try:
        rows = conn.execute(
            """
            SELECT id, system_id, scene, rule_id, channel, sub_type, title, content_preview, status, remote_id
            FROM notify_logs
            WHERE channel = 'todo' AND status <> 'cancelled'
            ORDER BY id ASC
            """
        ).fetchall()
        matched_rows = [r for r in rows if _is_group_assign_todo_row(r)]

        guid_to_row_ids: dict[str, list[int]] = {}
        empty_guid_row_ids: list[int] = []
        for r in matched_rows:
            rid = int(r["id"])
            guid = str(r["remote_id"] or "").strip()
            if guid:
                guid_to_row_ids.setdefault(guid, []).append(rid)
            else:
                empty_guid_row_ids.append(rid)

        # 检查 system_rules_registry 中遗留的客户群归属规则
        reg_row = conn.execute(
            "SELECT rules_json FROM system_rules_registry WHERE system_id = 'groups'"
        ).fetchone()
        reg_removed = 0
        kept_reg_rules: list[dict[str, Any]] | None = None
        if reg_row is not None:
            try:
                parsed = json.loads(str(reg_row["rules_json"] or "[]"))
            except ValueError:
                parsed = []
            if isinstance(parsed, list):
                kept = [r for r in parsed if not is_removed_group_assign_rule(r, system_id="groups")]
                reg_removed = len(parsed) - len(kept)
                if reg_removed > 0:
                    kept_reg_rules = kept

        rules_file_paths: list[Path] = []
        if groups_rules_file:
            rules_file_paths.append(Path(groups_rules_file))
        else:
            rules_file_paths.extend(p for p in PROD_DEFAULT_GROUPS_RULES_CANDIDATES if p.is_file())
        local_rules_removed = sum(_clean_groups_rules_file(p, execute=False) for p in rules_file_paths)

        summary: dict[str, Any] = {
            "mode": "execute" if execute else "dry_run",
            "db_path": str(p_db),
            "matched_log_rows": len(matched_rows),
            "unique_task_guids": len(guid_to_row_ids),
            "rows_without_guid": len(empty_guid_row_ids),
            "deleted_count": 0,
            "already_gone_count": 0,
            "failed_count": 0,
            "cancelled_log_rows": 0,
            "registry_rules_removed": reg_removed,
            "local_rules_removed": local_rules_removed,
            "failure_reasons": [],
        }

        if not execute:
            return summary

        prov = provider or FeishuProvider()
        if guid_to_row_ids and not prov.is_configured:
            raise RuntimeError("飞书应用凭据未配置（FEISHU_APP_ID / FEISHU_APP_SECRET），无法执行远端待办删除")

        row_ids_to_cancel: list[int] = list(empty_guid_row_ids)
        seen_err_reasons: list[str] = []
        for guid, rids in guid_to_row_ids.items():
            res = prov.delete_todo(guid, dry_run=False)
            if res.ok:
                if res.action == "already_gone":
                    summary["already_gone_count"] += 1
                else:
                    summary["deleted_count"] += 1
                row_ids_to_cancel.extend(rids)
            else:
                summary["failed_count"] += 1
                reason = str(res.error or res.action or "unknown_error")[:160]
                if reason not in seen_err_reasons and len(seen_err_reasons) < 10:
                    seen_err_reasons.append(reason)

        summary["failure_reasons"] = seen_err_reasons

        with conn:
            if row_ids_to_cancel:
                chunk_size = 200
                for idx in range(0, len(row_ids_to_cancel), chunk_size):
                    chunk = row_ids_to_cancel[idx : idx + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    cur = conn.execute(
                        f"UPDATE notify_logs SET status = 'cancelled' WHERE id IN ({placeholders}) AND status <> 'cancelled'",
                        chunk,
                    )
                    summary["cancelled_log_rows"] += int(cur.rowcount or 0)
            if kept_reg_rules is not None:
                conn.execute(
                    "UPDATE system_rules_registry SET rules_json = ? WHERE system_id = 'groups'",
                    (json.dumps(kept_reg_rules, ensure_ascii=False),),
                )

        if rules_file_paths and local_rules_removed > 0:
            for p in rules_file_paths:
                _clean_groups_rules_file(p, execute=True)

        return summary
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    parser = argparse.ArgumentParser(description="清理历史「指派未归属门店客户群」飞书待办并注销对应规则")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="演练模式（默认）：仅统计待清理数量，不调用飞书接口、不改库")
    mode_group.add_argument("--execute", action="store_true", help="正式执行：调用飞书 Task v2 DELETE 删除待办并更新日志状态与规则表")
    parser.add_argument("--db", default="", help="LanClaw SQLite 路径（默认读取 LANCLAW_DB 或生产默认路径）")
    parser.add_argument("--groups-rules-file", default="", help="可选：门店与用户分群本地规则 JSON 路径")
    parser.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出脱敏汇总结果")
    args = parser.parse_args(argv)

    target_db = Path(args.db) if args.db else _default_db_path()
    summary = run_cleanup(
        target_db,
        execute=bool(args.execute),
        groups_rules_file=args.groups_rules_file or None,
    )
    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        tag = "[EXECUTE]" if args.execute else "[DRY-RUN]"
        print(
            f"{tag} 历史客户群归属待办清理汇总："
            f"命中日志 {summary['matched_log_rows']} 条，"
            f"去重待办 {summary['unique_task_guids']} 个（无远端ID {summary['rows_without_guid']} 条）；"
            f"飞书删除成功 {summary['deleted_count']}，已不存在(404幂等) {summary['already_gone_count']}，失败 {summary['failed_count']}；"
            f"日志置已取消 {summary['cancelled_log_rows']} 条；"
            f"规则注册表移除 {summary['registry_rules_removed']} 条，本地规则文件移除 {summary['local_rules_removed']} 条。"
        )
        if summary["failure_reasons"]:
            print(f"{tag} 失败原因摘要: {'; '.join(summary['failure_reasons'])}")
    return 1 if summary["failed_count"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
