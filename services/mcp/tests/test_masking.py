from __future__ import annotations

from types import SimpleNamespace

from lanxin_mcp.datasources import reportdb
from lanxin_mcp.masking import (
    mask_account,
    mask_id_card,
    mask_name,
    mask_person_name,
    mask_phone,
    mask_phones_in_text,
    mask_row,
    mask_sensitive_text,
    mask_vin,
)
from tests.conftest import VIN_A


def test_mask_vin_keeps_vin_unmasked():
    assert mask_vin("LDP29H922SM000105") == "LDP29H922SM000105"
    assert mask_vin("ABCDEFGH") == "ABCDEFGH"
    assert mask_vin("ABCDEFG") == "ABCDEFG"
    assert mask_vin("") == ""
    assert mask_vin(None) is None


def test_mask_name_keeps_real_names_and_masks_phone_or_id_card():
    assert mask_name("张三") == "张三"
    assert mask_name("欧阳娜娜") == "欧阳娜娜"
    assert mask_name("00000000001") == "000****0001"
    assert mask_name("42010119900101123X") == "420101********123X"
    assert mask_name("") == ""
    assert mask_name(None) is None


def test_mask_id_card_and_idempotency():
    assert mask_id_card("42010119900101123X") == "420101********123X"
    assert mask_id_card("420101 19900101 123x") == "420101********123x"
    assert mask_id_card("420101********123X") == "420101********123X"
    assert mask_id_card("LDP29H922SM000105") == "LDP29H922SM000105"
    assert mask_id_card("") == ""
    assert mask_id_card(None) is None


def test_mask_phone_always_masks_raw_numbers():
    assert mask_phone("00000000001") == "000****0001"
    assert mask_phone("0000007") == "000****0007"
    assert mask_phone("000****0001") == "000****0001"
    assert mask_phone("123456") == "123456"
    assert mask_phone("") == ""
    assert mask_phone(None) is None


def test_mask_phone_formats_country_code_separators_and_extension():
    assert mask_phone("+86 000-0000-0001") == "000****0001"
    assert mask_phone("0086-00000000001") == "000****0001"
    assert mask_phone("+86 (000) 0000-0001") == "000****0001"
    assert mask_phone("00000000001-123") == "000****0001-123"
    assert mask_phone("00000000001转123") == "000****0001-123"
    assert mask_phone("+86 00000000001 ext 99") == "000****0001-99"
    assert mask_phone("021-1234-5678") == "021****5678"
    # 无法安全识别的混合文本整值隐藏
    assert mask_phone("abc00000000001") == "***"


def test_mask_sensitive_text_keeps_dates_vin_names_and_masks_phones_and_id_cards():
    assert mask_phones_in_text("date 2026-01-02") == "date 2026-01-02"
    mobile_dyn = "138" + "0013" + "8000"
    raw = (
        f"车主张三，VIN {VIN_A}，车牌鄂A12345，证件 42010119900101123X，"
        f"联系 +86 000-0000-0001 或 {mobile_dyn}，日期 2026-01-02"
    )
    text = mask_sensitive_text(raw)
    assert "00000000001" not in text and mobile_dyn not in text
    assert "42010119900101123X" not in text
    assert "000****0001" in text and "138****8000" in text
    assert "420101********123X" in text
    assert VIN_A in text and "张三" in text and "鄂A12345" in text and "2026-01-02" in text
    # 严格幂等
    assert mask_sensitive_text(text) == text


def test_mask_account_and_person_name():
    assert mask_account("alice") == "alice"
    assert mask_account("00000000001") == "000****0001"
    assert mask_account("42010119900101123X") == "420101********123X"
    assert mask_person_name("张三", False) == "张三"
    assert mask_person_name("张三", True) == "张三"
    assert mask_person_name("00000000001", True) == "000****0001"
    assert mask_person_name("00000000001", False) == "000****0001"


def test_mask_row_only_masks_phone_and_id_card():
    ds = SimpleNamespace(mask_vin=["vin"], mask_name=["name"], mask_phone=["phone"])
    row = {
        "vin": "LDP29H922SM000105",
        "name": "张三",
        "phone": "00000000001",
        "id_card": "42010119900101123X",
        "address": "武汉市江夏区光谷大道88号",
    }
    expected = {
        "vin": "LDP29H922SM000105",
        "name": "张三",
        "phone": "000****0001",
        "id_card": "420101********123X",
        "address": "武汉市江夏区光谷大道88号",
    }
    assert mask_row(ds, row, full_detail=False) == expected
    assert mask_row(ds, row, full_detail=True) == expected


def test_admin_full_detail_still_masks_phone(settings, public_jwk):
    # 即使 full_detail=True（admin/督导/只读管理员），手机号仍必须脱敏
    result = reportdb.query_detail(
        "task_items", full_detail=True, limit=50, path=settings.reportdb_path,
    )
    assert result["ok"] is True and result["items"]
    row = result["items"][0]
    assert row["vin"] == VIN_A
    assert row["user_name"] == "张三"
    assert row["owner_name"] == "李四"
    assert row["user_phone"] == "000****0001"
    assert row["owner_phone"] == "000****0002"
