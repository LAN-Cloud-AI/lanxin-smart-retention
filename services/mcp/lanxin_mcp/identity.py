"""账号标识归一化与声明提取（撤销、角色覆盖、审计共用）。"""
from __future__ import annotations

from typing import Any, Mapping
import unicodedata


def normalize_account_key(value: Any) -> str:
    """归一化账号键：Unicode NFKC + 去首尾空白 + casefold。"""
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold()


def username_from_claims(claims: Mapping[str, Any] | None) -> str:
    """按统一优先级从声明提取账号名：name > preferred_username > sub。"""
    if not isinstance(claims, Mapping):
        return ""
    raw = claims.get("name") or claims.get("preferred_username") or claims.get("sub") or ""
    return unicodedata.normalize("NFKC", str(raw)).strip()
