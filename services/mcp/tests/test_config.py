from __future__ import annotations

import json

import pytest

from lanxin_mcp.config import Settings, load_settings


def test_from_env_requires_resource_and_issuer():
    with pytest.raises(ValueError):
        Settings.from_env({})
    with pytest.raises(ValueError):
        Settings.from_env({"LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp"})
    with pytest.raises(ValueError):
        Settings.from_env({"LANXIN_MCP_ISSUER": "https://sso.example.invalid"})
    with pytest.raises(ValueError):
        Settings.from_env({"LANXIN_MCP_RESOURCE_URL": "not-a-url", "LANXIN_MCP_ISSUER": "https://sso.example.invalid"})


def test_from_env_defaults():
    cfg = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
    })
    assert cfg.resource_url == "https://mcp.example.invalid/mcp"
    assert cfg.issuer == "https://sso.example.invalid"
    assert cfg.jwks_url == "http://127.0.0.1:8000/.well-known/jwks"
    assert cfg.org == "lanxin"
    assert cfg.role_prefix == "lanxin-"
    assert cfg.jwks_ttl == 3600.0
    assert cfg.scopes == ["openid", "profile", "offline_access", "mcp:read"]
    assert cfg.required_scopes == []
    assert "127.0.0.1:*" in cfg.allowed_hosts
    assert "localhost:*" in cfg.allowed_hosts
    assert "mcp.example.invalid" in cfg.allowed_hosts
    assert "testserver" not in cfg.allowed_hosts
    assert cfg.resource_origin == "https://mcp.example.invalid"
    assert cfg.resource_host == "mcp.example.invalid"
    assert cfg.revoke_file == "" and cfg.audit_log == ""


def test_from_env_overrides_and_invalid_ttl(tmp_path):
    revoke = tmp_path / "revoke.json"
    revoke.write_text(json.dumps({"alice": 1700000000}), encoding="utf-8")
    cfg = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "http://127.0.0.1:9014/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        "LANXIN_MCP_JWKS_URL": "http://127.0.0.1:8000/jwks",
        "LANXIN_MCP_ORG": "org2",
        "LANXIN_MCP_ROLE_PREFIX": "pref-",
        "LANXIN_MCP_ALLOWED_HOSTS": "127.0.0.1:*,mcp.example.invalid",
        "LANXIN_AUTH_REVOKE_FILE": str(revoke),
        "LANXIN_AUTH_ROLE_OVERRIDES_FILE": "/tmp/overrides.json",
        "LANXIN_AUTH_LIB_PATH": "/tmp/lanxin-auth",
        "LANXIN_REPORTDB_PATH": "/tmp/reportdb.sqlite3",
        "LANXIN_STORES_DB_PATH": "/tmp/stores.sqlite3",
        "LANXIN_NSS_DATA_DIR": "/tmp/nss",
        "LANXIN_VIP_DATA_DIR": "/tmp/vip",
        "LANXIN_MCP_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        "LANXIN_MCP_JWKS_TTL": "not-a-number",
        "LANXIN_MCP_SCOPES": "openid, mcp:read, custom",
        "LANXIN_MCP_REQUIRED_SCOPES": "mcp:read, custom",
        "LANXIN_MCP_ALLOWED_ORIGINS": "https://app.example.invalid,http://localhost:*",
    })
    assert cfg.org == "org2" and cfg.role_prefix == "pref-"
    assert cfg.allowed_hosts == ["127.0.0.1:*", "mcp.example.invalid"]
    assert cfg.jwks_ttl == 3600.0
    assert cfg.scopes == ["openid", "mcp:read", "custom"]
    assert cfg.required_scopes == ["mcp:read", "custom"]
    assert cfg.allowed_origins == ["https://app.example.invalid", "http://localhost:*"]
    assert cfg.revoke_file == str(revoke)
    assert cfg.role_overrides_file == "/tmp/overrides.json"
    assert cfg.auth_lib_path == "/tmp/lanxin-auth"
    assert cfg.reportdb_path == "/tmp/reportdb.sqlite3"
    assert cfg.stores_db_path == "/tmp/stores.sqlite3"
    assert cfg.nss_data_dir == "/tmp/nss"
    assert cfg.vip_data_dir == "/tmp/vip"
    assert cfg.audit_log == str(tmp_path / "audit.jsonl")
    cfg2 = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "http://127.0.0.1:9014/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        "LANXIN_MCP_JWKS_TTL": "120",
    })
    assert cfg2.jwks_ttl == 120.0
    assert "127.0.0.1:9014" in cfg2.allowed_hosts
    assert "127.0.0.1" in cfg2.allowed_hosts


@pytest.mark.parametrize("raw_ttl", ["inf", "-inf", "nan", "0", "-5"])
def test_from_env_nonfinite_or_nonpositive_ttl_falls_back_to_finite_default(raw_ttl):
    cfg = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        "LANXIN_MCP_JWKS_TTL": raw_ttl,
    })
    assert cfg.jwks_ttl == 3600.0


def test_settings_rejects_direct_nonfinite_ttl():
    with pytest.raises(ValueError):
        Settings(resource_url="https://mcp.example.invalid/mcp", issuer="https://sso.example.invalid", jwks_ttl=float("inf"))


@pytest.mark.parametrize("resource_url", [
    "http://mcp.example.invalid/mcp",
    "https://user:pass@mcp.example.invalid/mcp",
    "https://mcp.example.invalid/mcp#frag",
    "https://mcp.example.invalid/other",
    "https://mcp.example.invalid/mcp?x=1",
])
def test_resource_url_must_be_canonical_mcp_url(resource_url):
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": resource_url,
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        })


@pytest.mark.parametrize("issuer", [
    "http://sso.example.invalid",
    "https://user:pass@sso.example.invalid",
    "https://sso.example.invalid#frag",
    "https://sso.example.invalid?x=1",
])
def test_issuer_must_be_https_without_userinfo_fragment_or_query(issuer):
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": issuer,
        })


def test_jwks_url_transport_constraint():
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
            "LANXIN_MCP_JWKS_URL": "http://sso.example.invalid/.well-known/jwks",
        })
    cfg = Settings.from_env({
        "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
        "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
        "LANXIN_MCP_JWKS_URL": "https://sso.example.invalid/.well-known/jwks",
    })
    assert cfg.jwks_url == "https://sso.example.invalid/.well-known/jwks"


def test_revoke_file_validated_at_startup(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
            "LANXIN_AUTH_REVOKE_FILE": str(missing),
        })
    bad = tmp_path / "bad.json"
    bad.write_text('{"alice": NaN}', encoding="utf-8")
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
            "LANXIN_AUTH_REVOKE_FILE": str(bad),
        })
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
            "LANXIN_AUTH_REQUIRE_REVOKE_FILE": "true",
        })


def test_audit_log_symlink_rejected_at_startup(tmp_path):
    target = tmp_path / "target.jsonl"
    target.write_text("", encoding="utf-8")
    link = tmp_path / "audit.jsonl"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        Settings.from_env({
            "LANXIN_MCP_RESOURCE_URL": "https://mcp.example.invalid/mcp",
            "LANXIN_MCP_ISSUER": "https://sso.example.invalid",
            "LANXIN_MCP_AUDIT_LOG": str(link),
        })


def test_load_settings_reads_environment(monkeypatch):
    monkeypatch.setenv("LANXIN_MCP_RESOURCE_URL", "https://mcp.example.invalid/mcp")
    monkeypatch.setenv("LANXIN_MCP_ISSUER", "https://sso.example.invalid")
    cfg = load_settings()
    assert cfg.resource_url == "https://mcp.example.invalid/mcp"
