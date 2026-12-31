"""settings 中 eligibility 归一化与旧配置兼容测试。"""

import json

import nss.settings as settings_mod
from nss.settings import load_settings


def _isolate(tmp_path, monkeypatch, raw=None):
    path = tmp_path / "settings.json"
    if raw is not None:
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings_mod, "SETTINGS_PATH", path)
    monkeypatch.setattr(settings_mod, "SETTINGS_EXAMPLE_PATH", tmp_path / "settings.example.json")


def test_defaults(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    data = load_settings()
    assert data["eligibility"] == settings_mod.DEFAULT_SETTINGS["eligibility"]
    assert data["offset_days"] == 89


def test_normalize_raw(tmp_path, monkeypatch):
    raw = {
        "eligibility": {
            "series_names": " 全新YC-7 ",
            "excluded_data_types": ["试驾车", " ", None],
        }
    }
    _isolate(tmp_path, monkeypatch, raw)
    data = load_settings()
    assert data["eligibility"] == {"series_names": ["全新YC-7"], "excluded_data_types": ["试驾车"]}


def test_invalid_eligibility_fall_back_to_defaults(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch, {"eligibility": "oops"})
    data = load_settings()
    assert data["eligibility"] == settings_mod.DEFAULT_SETTINGS["eligibility"]


def test_legacy_keys_ignored(tmp_path, monkeypatch):
    raw = {
        "national_recipients": [{"name": "云朵企微管家"}],
        "skip_store_keywords": ["虚拟店"],
        "exclusions": {"enabled": True, "series": ["YC-9"]},
        "offset_days": 30,
    }
    _isolate(tmp_path, monkeypatch, raw)
    data = load_settings()
    assert "national_recipients" not in data
    assert "skip_store_keywords" not in data
    assert "exclusions" not in data
    assert data["offset_days"] == 30
    assert data["eligibility"]["series_names"] == ["全新YC-7"]


SOURCE_ENV_KEYS = (
    "NSS_WEEKLY_BITABLE_APP_TOKEN",
    "NSS_WEEKLY_BITABLE_TABLE_ID",
    "NSS_WEEKLY_BITABLE_VIEW_ID",
    "NSS_SURVEY_BITABLE_APP_TOKEN",
    "NSS_SURVEY_BITABLE_TABLE_ID",
    "NSS_SURVEY_BITABLE_VIEW_ID",
)
NEW_SOURCE = {
    "app_token": "app_demo_nss_base",
    "table_id": "tbl_demo_nps90",
    "view_id": "vew_demo_nps90",
}


def _clear_source_env(monkeypatch):
    for name in SOURCE_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)


def test_legacy_weekly_source_ids_migrated_and_survey_follows(tmp_path, monkeypatch):
    _clear_source_env(monkeypatch)
    _isolate(tmp_path, monkeypatch, {
        "weekly_report": {
            "source": {
                "app_token": "app_demo_nss_base",
                "table_id": "tbl_demo_weekly",
                "view_id": "vewRnrIcmG",
            }
        },
    })

    data = load_settings()

    assert data["weekly_report"]["source"] == NEW_SOURCE
    # survey_participation 未单独配置时跟随周报 source，也必须使用新 id。
    assert data["survey_participation"]["source"] == NEW_SOURCE


def test_legacy_survey_source_ids_migrated_independently(tmp_path, monkeypatch):
    _clear_source_env(monkeypatch)
    _isolate(tmp_path, monkeypatch, {
        "weekly_report": {
            "source": {"table_id": "tbl_demo_custom_weekly", "view_id": "vew_demo_custom_weekly"},
        },
        "survey_participation": {
            "source": {"table_id": "tbl_demo_weekly", "view_id": "vewRnrIcmG"},
        },
    })

    data = load_settings()

    assert data["weekly_report"]["source"] == {
        "app_token": "app_demo_nss_base",
        "table_id": "tbl_demo_custom_weekly",
        "view_id": "vew_demo_custom_weekly",
    }
    assert data["survey_participation"]["source"] == NEW_SOURCE


def test_other_valid_source_ids_are_not_remapped(tmp_path, monkeypatch):
    _clear_source_env(monkeypatch)
    _isolate(tmp_path, monkeypatch, {
        "weekly_report": {
            "source": {"table_id": "tbl_demo_custom_weekly", "view_id": "vew_demo_custom_weekly"},
        },
        "survey_participation": {
            "source": {"table_id": "tbl_demo_custom_survey", "view_id": "vew_demo_custom_survey"},
        },
    })

    data = load_settings()

    assert data["weekly_report"]["source"] == {
        "app_token": "app_demo_nss_base",
        "table_id": "tbl_demo_custom_weekly",
        "view_id": "vew_demo_custom_weekly",
    }
    assert data["survey_participation"]["source"] == {
        "app_token": "app_demo_nss_base",
        "table_id": "tbl_demo_custom_survey",
        "view_id": "vew_demo_custom_survey",
    }
