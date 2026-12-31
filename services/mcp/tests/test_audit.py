from __future__ import annotations

import asyncio
from datetime import datetime
import json
import os

from lanxin_mcp.audit import now_iso, summarize_args, summarize_error, write_audit
from tests.conftest import VIN_A


def test_summarize_args_structured_whitelist_redacts_and_truncates():
    jwt_like = "aaaabbbbccccdddd.eeeeffffgggghhhh.iiiijjjjkkkkllll"
    phone = "00000000001"
    args = {
        "token": jwt_like,
        "client_secret": "synthetic-client-secret-value",
        "password": "synthetic-password",
        "vin": VIN_A,
        "name": "张三",
        "phone": phone,
        "q": "x" * 300,
        "note": jwt_like,
        "nested": {"authorization": "Bearer abc", "items": [1, 2, 3]},
        "count": 5,
        "flag": True,
    }
    summary = summarize_args(args)
    assert summary["token"] == "***"
    assert summary["client_secret"] == "***"
    assert summary["password"] == "***"
    # 自由文本/未知字段只记录存在性或长度，不记录原文或数字原值
    assert summary["vin"] == {"present": True, "length": len(VIN_A)}
    assert summary["q"] == {"present": True, "length": 300}
    assert summary["name"] == {"type": "str", "length": 2}
    assert summary["phone"] == {"type": "str", "length": len(phone)}
    assert summary["note"] == {"type": "str", "length": len(jwt_like)}
    assert summary["nested"] == {"type": "dict", "count": 2}
    assert summary["count"] == {"type": "number", "length": 1}
    assert summary["flag"] == {"type": "bool"}
    serialized = json.dumps(summary, ensure_ascii=False)
    assert "synthetic-client-secret-value" not in serialized
    assert "synthetic-password" not in serialized
    assert jwt_like not in serialized
    assert VIN_A not in serialized
    assert phone not in serialized
    assert "张三" not in serialized

    many = {f"k{i}": i for i in range(30)}
    limited = summarize_args(many)
    assert limited["__truncated__"] is True
    assert len(limited) <= 21
    assert summarize_args("not-a-dict") == {"value": {"type": "str", "length": 10}}
    assert summarize_args({}) == {}


def test_summarize_args_tool_schema_keeps_only_safe_typed_fields():
    summary = summarize_args(
        {
            "dataset": "task_items",
            "q": VIN_A,
            "limit": 50,
            "offset": 999999999999999999,
            "active": "not-a-bool",
            "unknown_phone": "00000000001",
        },
        tool_name="report_detail",
    )
    assert summary["dataset"] == "task_items"
    assert summary["q"] == {"present": True, "length": len(VIN_A)}
    assert summary["limit"] == 50
    assert summary["offset"] == {"type": "number", "length": 18}
    assert summary["active"] == {"type": "str", "length": 10}
    assert summary["unknown_phone"] == {"type": "str", "length": 11}
    raw = json.dumps(summary, ensure_ascii=False)
    assert VIN_A not in raw and "00000000001" not in raw


def test_summarize_error_redacts_sensitive_formats():
    jwt_like = "aaaabbbbccccdddd.eeeeffffgggghhhh.iiiijjjjkkkkllll"
    raw = (
        f"failed token={jwt_like} Authorization: Bearer abcdef0123456789 "
        f"password=hunter2 phone +86 000-0000-0001 plain 00000000002 "
        f"idcard 42010119900101123X vin {VIN_A} "
        "openid ou_abcdef123456 " + "x" * 500
    )
    cleaned = summarize_error(raw)
    assert jwt_like not in cleaned
    assert "abcdef0123456789" not in cleaned
    assert "hunter2" not in cleaned
    assert "00000000001" not in cleaned and "00000000002" not in cleaned
    assert "42010119900101123X" not in cleaned and "420101********123X" in cleaned
    assert VIN_A in cleaned
    assert "ou_abcdef123456" not in cleaned
    assert "token=***" in cleaned
    assert len(cleaned) < len(raw)
    assert summarize_error("") == "" and summarize_error(None) == ""


def test_now_iso_is_shanghai_iso():
    text = now_iso()
    parsed = datetime.fromisoformat(text)
    assert text.endswith("+08:00")
    assert parsed.utcoffset().total_seconds() == 8 * 3600


async def test_write_audit_jsonl_permissions_and_concurrent(tmp_path):
    path = tmp_path / "nested" / "audit.jsonl"
    entries = [
        {"ts": now_iso(), "actor": f"user{i}", "global_role": "user", "tool": "whoami",
         "args": {}, "duration_ms": 1.0, "ok": True}
        for i in range(20)
    ]
    results = await asyncio.gather(*(write_audit(path, entry) for entry in entries))
    assert all(results)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    parsed = [json.loads(line) for line in lines]
    assert {e["actor"] for e in parsed} == {f"user{i}" for i in range(20)}
    assert set(parsed[0]) == {"ts", "actor", "global_role", "tool", "args", "duration_ms", "ok"}
    assert (os.stat(path).st_mode & 0o777) == 0o600


async def test_write_audit_failure_does_not_raise(tmp_path, caplog):
    # 用已存在的目录作为日志路径，追加必然失败，但只应告警不抛异常
    assert await write_audit(tmp_path, {"ts": now_iso(), "tool": "whoami"}) is False
    # 未配置路径跳过并返回 False
    assert await write_audit("", {"tool": "whoami"}) is False
    assert await write_audit(None, {"tool": "whoami"}) is False
    assert any("audit" in rec.getMessage() for rec in caplog.records)


async def test_write_audit_rejects_symlink_and_does_not_touch_target(tmp_path, caplog):
    target = tmp_path / "victim.txt"
    target.write_text("original", encoding="utf-8")
    link = tmp_path / "audit.jsonl"
    link.symlink_to(target)
    assert await write_audit(link, {"tool": "whoami"}) is False
    assert target.read_text(encoding="utf-8") == "original"
    assert any("audit" in rec.getMessage() for rec in caplog.records)


async def test_write_audit_tightens_existing_permissions_before_write(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text("old\n", encoding="utf-8")
    os.chmod(path, 0o644)
    assert await write_audit(path, {"tool": "whoami"}) is True
    assert (os.stat(path).st_mode & 0o777) == 0o600
    assert path.read_text(encoding="utf-8").splitlines() == ["old", '{"tool": "whoami"}']


async def test_write_audit_chmod_failure_warns_before_write(tmp_path, monkeypatch, caplog):
    path = tmp_path / "audit.jsonl"
    path.write_text("old\n", encoding="utf-8")
    written = []
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: (_ for _ in ()).throw(OSError("chmod denied")))
    real_write = os.write

    def spy_write(fd, data):
        written.append(data)
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", spy_write)
    assert await write_audit(path, {"tool": "whoami"}) is False
    assert written == []
    assert path.read_text(encoding="utf-8") == "old\n"
    assert any("chmod" in rec.getMessage() for rec in caplog.records)
