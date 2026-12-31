"""全平台统一脱敏封装（仅手机号与 18 位身份证号脱敏，所有其他业务数据不做脱敏）。

优先委托共享基座 `lanxin_auth.privacy.{mask_phone, mask_id_card, mask_sensitive_text, mask_sensitive_obj}`，
在隔离环境未安装 `lanxin_auth` 时使用完全同口径的零依赖本地实现。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_ID_CARD_EXACT_RE = re.compile(r"^(\d{6})\d{8}(\d{3}[\dXx])$")
_ID_CARD_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])([1-9]\d{5})((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(\d{3}[\dXx])(?![0-9A-Za-z])"
)
_PHONE_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\+?86[\s-]?)?(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})(?![0-9A-Za-z])"
)

PHONE_HEADER_RE = re.compile(r"(?:手机|电话|phone|mobile|tel)", re.IGNORECASE)
ID_CARD_HEADER_RE = re.compile(r"(?:身份证|证件号|id[_\s-]?card|id[_\s-]?no|id[_\s-]?number|cert[_\s-]?no)", re.IGNORECASE)


def _shared_module():
    try:
        from lanxin_auth import privacy as shared_privacy

        return shared_privacy
    except Exception:  # noqa: BLE001
        return None


def mask_phone(value: Any) -> str:
    mod = _shared_module()
    if mod is not None and hasattr(mod, "mask_phone"):
        return str(mod.mask_phone(value))
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return _PHONE_TEXT_RE.sub(r"\1****\2", text)


def mask_id_card(value: Any) -> str:
    mod = _shared_module()
    if mod is not None and hasattr(mod, "mask_id_card"):
        return str(mod.mask_id_card(value))
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    m = _ID_CARD_EXACT_RE.fullmatch(text)
    if m:
        return f"{m.group(1)}********{m.group(2).upper()}"
    return _ID_CARD_TEXT_RE.sub(lambda mm: f"{mm.group(1)}********{mm.group(3).upper()}", text)


def mask_sensitive_text(value: Any) -> str:
    mod = _shared_module()
    if mod is not None and hasattr(mod, "mask_sensitive_text"):
        return str(mod.mask_sensitive_text(value))
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    masked = _ID_CARD_TEXT_RE.sub(lambda mm: f"{mm.group(1)}********{mm.group(3).upper()}", text)
    masked = _PHONE_TEXT_RE.sub(r"\1****\2", masked)
    return masked


def mask_sensitive_obj(obj: Any, *, skip_keys: Iterable[str] = ()) -> Any:
    mod = _shared_module()
    if mod is not None and hasattr(mod, "mask_sensitive_obj"):
        return mod.mask_sensitive_obj(obj, skip_keys=skip_keys)
    skip = set(skip_keys)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks in skip:
                out[k] = v
            elif isinstance(v, str):
                out[k] = mask_field_value(ks, v)
            else:
                out[k] = mask_sensitive_obj(v, skip_keys=skip)
        return out
    if isinstance(obj, list):
        return [mask_sensitive_obj(item, skip_keys=skip) for item in obj]
    if isinstance(obj, tuple):
        return tuple(mask_sensitive_obj(item, skip_keys=skip) for item in obj)
    if isinstance(obj, str):
        return mask_sensitive_text(obj)
    return obj


def mask_field_value(header: str, value: Any) -> str:
    """按列名路由手机号/身份证号脱敏，其余业务文本仅拦截内嵌手机号与 18 位身份证号。"""
    if value is None:
        return ""
    raw = str(value)
    if not raw:
        return ""
    h = str(header or "").strip()
    if h and PHONE_HEADER_RE.search(h):
        return mask_sensitive_text(mask_phone(raw))
    if h and ID_CARD_HEADER_RE.search(h):
        return mask_sensitive_text(mask_id_card(raw))
    return mask_sensitive_text(raw)
