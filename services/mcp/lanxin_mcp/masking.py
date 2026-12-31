"""敏感字段脱敏（仅脱敏手机号与 18 位身份证号，其余业务字段原样保留）。

全平台统一规范：
- 手机号（含带国家码、空格、连字符、分机及合成测试号码）一律遮挡中间 4 位（如 `138****5678` / `000****0001`）。
- 18 位居民身份证号一律保留前 6 后 4，中间 8 位遮挡为 `*`（如 `420101********123X`）。
- 其余全部业务数据（17 位 VIN/车架号、客户/车主/用车人姓名、车牌号、地址、客户编号、非手机号账号、URL 等）
  不做脱敏，原样返回。
"""
from __future__ import annotations

import re

_DIGITS_RE = re.compile(r"\d")
_DATE_LIKE_RE = re.compile(
    r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$"
)
_DATETIME_FIND_RE = re.compile(
    r"(?<![\dA-Za-z])\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?(?![\dA-Za-z])"
    r"|(?<![\d:])\d{1,2}:\d{2}(?::\d{2})?(?![\d:])"
)
_EXT_SUFFIX_RE = re.compile(r"(?i)\s*(?:转|ext\.?|extension|x|#)\s*(\d{1,6})\s*$")
_PHONE_TEXT_RE = re.compile(
    r"(?<![\dA-Za-z])"
    r"(?:(?:\+|00)\s*86[\s.\-]*)?"
    r"(?:\(?\d{2,4}\)?[\s.\-]*){2,}\d{2,4}"
    r"(?:[\s.\-]*(?:转|ext\.?|extension|x|#)\s*\d{1,6})?"
    r"(?![\dA-Za-z])",
    re.IGNORECASE,
)
_EXPLICIT_ID_CARD_RE = re.compile(r"^\d{17}[\dXx]$")
_MASKED_ID_CARD_RE = re.compile(r"^\d{6}\*{6,8}\d{3}[\dXx]$")
_ID_CARD_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"([1-9]\d{5})"
    r"((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
    r"(\d{3}[\dXx])"
    r"(?![0-9A-Za-z])"
)
_ID_CARD_KEY_TOKENS = (
    "id_card",
    "idcard",
    "id_no",
    "idno",
    "id_number",
    "cert_no",
    "cert_num",
    "identity_no",
    "identity_card",
    "身份证",
    "证件号",
    "证件号码",
)


def _digits_count(value: str) -> int:
    return len(_DIGITS_RE.findall(value))


def is_id_card_col(col: str) -> bool:
    k = str(col or "").strip()
    if not k:
        return False
    kl = k.lower()
    return any(tok in kl or tok in k for tok in _ID_CARD_KEY_TOKENS)


def _split_extension(core: str) -> tuple[str, str]:
    """拆分显式分机或“11 位主号-分机”格式。"""
    m = _EXT_SUFFIX_RE.search(core)
    if m:
        return core[:m.start()].strip(), m.group(1)
    parts = re.split(r"[\s\-]+", core.strip())
    if len(parts) > 1 and parts[-1].isdigit() and 1 <= len(parts[-1]) <= 6:
        prefix_text = " ".join(parts[:-1])
        prefix_digits = _digits_count(prefix_text)
        if prefix_digits >= 10:
            core_prefix = core.rstrip()
            cut = core_prefix.rfind(parts[-1])
            if cut > 0:
                return core_prefix[:cut].rstrip(" -/"), parts[-1]
    return core.strip(), ""


def mask_vin(v):
    """VIN 不做脱敏（统一规范：仅脱敏手机号与 18 位身份证号）。"""
    if v is None:
        return None
    if isinstance(v, str):
        return mask_sensitive_text(v)
    return v


def mask_name(v):
    """姓名不做脱敏；仅当值本身为手机号或 18 位身份证号时执行脱敏。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v)
    if not s or not s.strip():
        return s
    st = s.strip()
    if _EXPLICIT_ID_CARD_RE.fullmatch(st) or _MASKED_ID_CARD_RE.fullmatch(st):
        return mask_id_card(st)
    if re.fullmatch(r"[0-9+\-().\s]+(?:(?:转|ext\.?|x|#)\s*\d{1,6})?", st, flags=re.IGNORECASE):
        phone_masked = mask_phone(st)
        if phone_masked != st:
            return phone_masked
        return st
    return mask_sensitive_text(s)


def mask_id_card(v):
    """脱敏 18 位居民身份证号为前 6 后 4（`420101********123X`），严格幂等。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip()
    if not s:
        return s
    if _MASKED_ID_CARD_RE.fullmatch(s):
        return s
    if _EXPLICIT_ID_CARD_RE.fullmatch(s):
        return f"{s[:6]}********{s[-4:]}"
    compact = re.sub(r"[\s-]+", "", s)
    if len(s) <= 22 and _EXPLICIT_ID_CARD_RE.fullmatch(compact):
        return f"{compact[:6]}********{compact[-4:]}"
    return mask_sensitive_text(s)


def mask_phone(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v)
    if not s or not s.strip():
        return s
    s = s.strip()
    all_digits = _digits_count(s)
    if all_digits < 7:
        return s
    if "*" in s:
        stripped = re.sub(r"\d*\*+\d*", "", s)
        if _digits_count(stripped) < 7:
            return s

    core, ext = _split_extension(s)
    core = re.sub(r"^(?:\+|00)\s*86[\s.\-]*", "", core, flags=re.IGNORECASE).strip()
    if not core:
        core = s
    if not re.fullmatch(r"[0-9+\-().\s]+", core):
        return "***"
    digits = re.sub(r"\D", "", core)
    if len(digits) >= 13 and digits.startswith("0086"):
        digits = digits[4:]
    elif len(digits) >= 13 and digits.startswith("86") and digits[2:].startswith("1"):
        digits = digits[2:]
    if len(digits) < 7:
        return s
    masked = digits[:3] + "****" + digits[-4:]
    if ext:
        return f"{masked}-{ext}"
    return masked


def mask_sensitive_text(value: str):
    """遮罩自由文本中的 18 位身份证号与手机号，保留日期/时间/VIN/姓名等所有其他文本。"""
    if not isinstance(value, str) or not value:
        return value
    protected: list[str] = []

    def stash(match: re.Match[str]) -> str:
        protected.append(match.group(0))
        return f"ZXQDT{len(protected) - 1}QXZ"

    text = _DATETIME_FIND_RE.sub(stash, value)

    # 先脱敏 18 位居民身份证号，再脱敏手机号（避免身份证号被手机正则误切）
    def stash_id_card(match: re.Match[str]) -> str:
        masked_id = f"{match.group(1)}********{match.group(3)}"
        protected.append(masked_id)
        return f"ZXQDT{len(protected) - 1}QXZ"

    text = _ID_CARD_TEXT_RE.sub(stash_id_card, text)

    def repl(match: re.Match[str]) -> str:
        token = match.group(0)
        stripped = token.strip()
        if _DATE_LIKE_RE.match(stripped):
            return token
        if _digits_count(stripped) < 7:
            return token
        masked = mask_phone(stripped)
        if masked == token or masked is None:
            return token
        return str(masked)

    masked_text = _PHONE_TEXT_RE.sub(repl, text)
    for idx, original in enumerate(protected):
        masked_text = masked_text.replace(f"ZXQDT{idx}QXZ", original)
    return masked_text


def mask_phones_in_text(value: str):
    """兼容别名：遮罩自由文本中的 18 位身份证号与手机号格式，保留日期/时间等数字串。"""
    return mask_sensitive_text(value)


def mask_person_name(v, full_detail: bool = False):
    """姓名脱敏：仅当值含手机号或 18 位身份证号时脱敏，真实人名一律原样返回。"""
    del full_detail
    return mask_name(v)


def mask_account(v):
    """主体账号脱敏：手机号或 18 位身份证号形式遮罩，普通账号保持不变。"""
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return s
    if _EXPLICIT_ID_CARD_RE.fullmatch(s) or _MASKED_ID_CARD_RE.fullmatch(s):
        return mask_id_card(s)
    if re.fullmatch(r"[0-9+\-().\s]+(?:(?:转|ext\.?|x|#)\s*\d{1,6})?", s, flags=re.IGNORECASE):
        masked = mask_phone(s)
        if masked != s:
            return masked
        return s
    return mask_sensitive_text(s)


def mask_row(ds, row: dict, full_detail: bool = False) -> dict:
    """行脱敏：仅对手机号列、身份证号列及自由文本中的手机号/18位身份证号脱敏；VIN/姓名原样返回。"""
    del full_detail
    phone_cols = set(getattr(ds, "mask_phone", ()) or ())
    name_cols = set(getattr(ds, "mask_name", ()) or ())
    out: dict = {}
    for col, val in row.items():
        if col in phone_cols:
            out[col] = mask_phone(val)
        elif is_id_card_col(col):
            out[col] = mask_id_card(val)
        elif col in name_cols:
            out[col] = mask_person_name(val, True)
        elif isinstance(val, str):
            out[col] = mask_sensitive_text(val)
        else:
            out[col] = val
    return out
