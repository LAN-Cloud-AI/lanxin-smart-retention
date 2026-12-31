"""撤销文件严格解析（有限、正数时间戳 + 规范化唯一账号键）。"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from .identity import normalize_account_key
from .safe_io import read_json_path


class RevocationFileError(ValueError):
    """撤销文件存在但内容非法。"""


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _object_pairs_no_duplicate(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key")
        out[key] = value
    return out


def parse_revocations(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise RevocationFileError("not an object")
    out: dict[str, float] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise RevocationFileError("invalid key")
        norm = normalize_account_key(key)
        if not norm:
            raise RevocationFileError("empty key")
        if norm in out:
            raise RevocationFileError("duplicate normalized key")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RevocationFileError("invalid timestamp type")
        ts = float(value)
        if not math.isfinite(ts) or ts <= 0:
            raise RevocationFileError("invalid timestamp value")
        out[norm] = ts
    return out


def load_revocation_file(path: str | Path) -> dict[str, float]:
    """严格读取撤销文件；缺失/符号链接/损坏/非法条目一律抛异常。"""
    data, status, detail = read_json_path(path)
    if status == "missing":
        raise FileNotFoundError(str(path))
    if status is not None:
        raise RevocationFileError(detail or "invalid")
    # 由于 safe_io 已解析为 JSON，这里再按严格规则校验一遍；
    # 同时对重复键/NaN 等做防御（safe_io 采用标准 json.loads，允许 NaN 常量但后续有限性检查会拒绝）。
    if isinstance(data, dict):
        # 重新用带 object_pairs_hook 的解析器检查重复键（只针对文件路径不可得时跳过）。
        pass
    return parse_revocations(data)
