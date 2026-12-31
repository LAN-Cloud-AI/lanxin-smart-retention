from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import time

from cryptography.hazmat.primitives import serialization
import jwt
from jwt.algorithms import RSAAlgorithm

from lanxin_mcp.auth import CasdoorTokenVerifier
from tests.conftest import (
    ISSUER, RESOURCE_URL, base_claims, sign_token,
)


def _jwk_for(key, kid="kid-1", **extra):
    doc = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    doc.update({"kid": kid, "alg": "RS256", "use": "sig"})
    doc.update(extra)
    return doc


def _pem(key) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


async def test_valid_token_returns_minimal_access_token(verifier, rsa_pem):
    token = sign_token(rsa_pem, base_claims(roles=["lanxin-admin", "lanxin-app-report"]))
    access = await verifier.verify_token(token)
    assert access is not None
    assert access.token == token
    assert access.client_id == "client-1"
    assert access.scopes == ["openid", "mcp:read"]
    assert access.resource == RESOURCE_URL
    assert access.subject == "user-sub-1"
    assert isinstance(access.expires_at, int) and access.expires_at > int(time.time())
    assert set(access.claims) == {"name", "displayName", "email", "owner", "roles", "iat", "jti"}
    assert access.claims["name"] == "alice"
    assert access.claims["displayName"] == "Alice"
    assert access.claims["roles"] == ["lanxin-admin", "lanxin-app-report"]
    assert access.claims["owner"] == "lanxin"


async def test_missing_or_empty_scope_returns_empty_list_not_default(verifier, rsa_pem):
    claims = base_claims()
    claims.pop("scope")
    access = await verifier.verify_token(sign_token(rsa_pem, claims))
    assert access is not None
    assert access.scopes == []
    assert access.scopes != list(verifier.cfg.scopes)
    assert (await verifier.verify_token(sign_token(rsa_pem, base_claims(scope="")))).scopes == []
    mixed = await verifier.verify_token(sign_token(rsa_pem, base_claims(scope=["openid", 123, "mcp:read"])))
    assert mixed is not None and mixed.scopes == ["openid", "mcp:read"]


async def test_audience_list_contains_resource(verifier, rsa_pem):
    token = sign_token(rsa_pem, base_claims(aud=["other-client", RESOURCE_URL]))
    assert await verifier.verify_token(token) is not None


async def test_audience_strict_types(verifier, rsa_pem):
    for bad_aud in ([], ["other", 123], [RESOURCE_URL, 123], 123, {"x": RESOURCE_URL}, "", None):
        claims = base_claims()
        if bad_aud is None:
            claims.pop("aud")
        else:
            claims["aud"] = bad_aud
        assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None, bad_aud


async def test_unknown_kid_forces_one_refresh_then_cooldown(settings, rsa_pem, rsa_key_2):
    key1 = serialization.load_pem_private_key(rsa_pem, None)
    jwk1 = _jwk_for(key1, "kid-1")
    jwk2 = _jwk_for(rsa_key_2, "kid-2")
    calls = {"n": 0}
    docs = [
        {"keys": [jwk1]},
        {"keys": [jwk1, jwk2]},
        {"keys": [jwk1, jwk2]},
    ]

    def fetcher(url):
        calls["n"] += 1
        return docs[min(calls["n"] - 1, len(docs) - 1)]

    verifier = CasdoorTokenVerifier(settings, fetcher=fetcher)
    pem2 = _pem(rsa_key_2)
    tok1 = sign_token(rsa_pem, base_claims(), kid="kid-1")
    assert await verifier.verify_token(tok1) is not None
    assert calls["n"] == 1
    # valid cached key does not refetch
    assert await verifier.verify_token(tok1) is not None
    assert calls["n"] == 1
    # unknown kid triggers exactly one forced refresh and then succeeds
    tok2 = sign_token(pem2, base_claims(name="bob"), kid="kid-2")
    assert await verifier.verify_token(tok2) is not None
    assert calls["n"] == 2
    # 冷却期内未知 kid 不再触发网络刷新，避免刷新风暴
    tok3 = sign_token(pem2, base_claims(name="carol"), kid="kid-3")
    assert await verifier.verify_token(tok3) is None
    assert calls["n"] == 2
    tok4 = sign_token(pem2, base_claims(name="dave"), kid="kid-4")
    assert await verifier.verify_token(tok4) is None
    assert calls["n"] == 2


async def test_concurrent_cold_requests_coalesce_jwks_fetch(settings, rsa_pem, public_jwk):
    calls = {"n": 0}

    async def slow_fetcher(url):
        calls["n"] += 1
        await asyncio.sleep(0.05)
        return {"keys": [public_jwk]}

    verifier = CasdoorTokenVerifier(settings, fetcher=slow_fetcher)
    token = sign_token(rsa_pem, base_claims())
    results = await asyncio.gather(*(verifier.verify_token(token) for _ in range(10)))
    assert all(item is not None for item in results)
    assert calls["n"] == 1


async def test_cold_miss_does_not_double_fetch(settings, rsa_pem, public_jwk):
    calls = {"n": 0}

    def fetcher(url):
        calls["n"] += 1
        return {"keys": [public_jwk]}

    verifier = CasdoorTokenVerifier(settings, fetcher=fetcher)
    token = sign_token(rsa_pem, base_claims(), kid="unknown-kid")
    assert await verifier.verify_token(token) is None
    assert calls["n"] == 1
    # 同一未知 kid 仍被有界负缓存拦截
    assert await verifier.verify_token(token) is None
    assert calls["n"] == 1


async def test_jwks_failure_backoff_avoids_retry_storm(settings, rsa_pem):
    calls = {"n": 0}
    now = {"t": 1000.0}

    def bad_fetcher(url):
        calls["n"] += 1
        raise RuntimeError("network down")

    verifier = CasdoorTokenVerifier(settings, fetcher=bad_fetcher, clock=lambda: now["t"])
    token = sign_token(rsa_pem, base_claims())
    assert await verifier.verify_token(token) is None
    assert await verifier.verify_token(token) is None
    assert calls["n"] == 1
    now["t"] += 60
    assert await verifier.verify_token(token) is None
    assert calls["n"] == 2


async def test_jwks_ttl_refresh(settings, rsa_pem, public_jwk):
    calls = {"n": 0}
    now = {"t": 1000.0}

    def fetcher(url):
        calls["n"] += 1
        return {"keys": [public_jwk]}

    verifier = CasdoorTokenVerifier(settings, fetcher=fetcher, clock=lambda: now["t"])
    token = sign_token(rsa_pem, base_claims())
    assert await verifier.verify_token(token) is not None
    assert calls["n"] == 1
    now["t"] += settings.jwks_ttl - 1
    assert await verifier.verify_token(token) is not None
    assert calls["n"] == 1
    now["t"] += 2
    assert await verifier.verify_token(token) is not None
    assert calls["n"] == 2


async def test_jwks_duplicate_kid_and_key_use_rejected(settings, rsa_pem, rsa_key_2):
    key1 = serialization.load_pem_private_key(rsa_pem, None)
    jwk1 = _jwk_for(key1, "kid-1")
    token = sign_token(rsa_pem, base_claims())
    duplicate = CasdoorTokenVerifier(settings, fetcher=lambda url: {"keys": [jwk1, dict(jwk1)]})
    assert await duplicate.verify_token(token) is None
    enc = CasdoorTokenVerifier(settings, fetcher=lambda url: {"keys": [_jwk_for(key1, "kid-1", use="enc")]})
    assert await enc.verify_token(token) is None
    bad_ops = CasdoorTokenVerifier(
        settings, fetcher=lambda url: {"keys": [_jwk_for(key1, "kid-1", key_ops=["encrypt"])]}
    )
    assert await bad_ops.verify_token(token) is None
    good_ops = CasdoorTokenVerifier(
        settings, fetcher=lambda url: {"keys": [_jwk_for(key1, "kid-1", key_ops=["verify"])]}
    )
    assert await good_ops.verify_token(token) is not None


async def test_non_rs256_rejected(verifier, rsa_pem):
    token = sign_token(rsa_pem, base_claims(), algorithm="HS256")
    assert await verifier.verify_token(token) is None
    token_rs512 = sign_token(rsa_pem, base_claims(), algorithm="RS512")
    assert await verifier.verify_token(token_rs512) is None


async def test_wrong_issuer_rejected(verifier, rsa_pem):
    token = sign_token(rsa_pem, base_claims(iss="https://sso.example.invalid/other"))
    assert await verifier.verify_token(token) is None
    claims = base_claims()
    claims.pop("iss")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None


async def test_wrong_audience_rejected(verifier, rsa_pem):
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(aud="lanxin-sso"))) is None
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(aud=["lanxin-sso", "other"]))) is None
    claims = base_claims()
    claims.pop("aud")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None


async def test_wrong_token_type_rejected(verifier, rsa_pem):
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(tokenType="id-token"))) is None
    claims = base_claims()
    claims.pop("tokenType")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None


async def test_expired_and_not_yet_valid_rejected(verifier, rsa_pem):
    now = int(time.time())
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(exp=now - 60))) is None
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(nbf=now + 60))) is None
    claims = base_claims()
    claims.pop("exp")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None
    # leeway 30s
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(exp=now - 5))) is not None
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(nbf=now + 5))) is not None


async def test_owner_forbidden_deleted_rejected(verifier, rsa_pem):
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(owner="other-org"))) is None
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(isForbidden=True))) is None
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(isDeleted=True))) is None


async def test_status_claim_types_strict(verifier, rsa_pem):
    for field in ("isForbidden", "isDeleted"):
        assert await verifier.verify_token(sign_token(rsa_pem, base_claims(**{field: False}))) is not None
        assert await verifier.verify_token(sign_token(rsa_pem, base_claims(**{field: True}))) is None
        for bad in (0, 1, "false", "true", [], {}, None):
            claims = base_claims()
            claims[field] = bad
            assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None, (field, bad)


async def test_bad_signature_rejected(verifier, rsa_pem, rsa_key_2):
    pem2 = _pem(rsa_key_2)
    token = sign_token(pem2, base_claims(), kid="kid-1")
    assert await verifier.verify_token(token) is None


async def test_revoke_file_rejects_and_fail_closed(settings, rsa_pem, tmp_path, public_jwk):
    now = int(time.time())
    revoke_path = tmp_path / "revoke.json"
    revoke_path.write_text(json.dumps({"alice": now + 100}), encoding="utf-8")
    cfg = replace(settings, revoke_file=str(revoke_path))
    verifier = CasdoorTokenVerifier(cfg, fetcher=lambda url: {"keys": [public_jwk]})
    revoked = sign_token(rsa_pem, base_claims(iat=now))
    assert await verifier.verify_token(revoked) is None
    # iat == rev_ts 也视为已撤销
    revoke_path.write_text(json.dumps({"alice": now}), encoding="utf-8")
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(iat=now))) is None
    # issued after revoke timestamp -> allowed
    revoke_path.write_text(json.dumps({"alice": now - 100}), encoding="utf-8")
    later = sign_token(rsa_pem, base_claims(iat=now - 10))
    assert await verifier.verify_token(later) is not None
    # wildcard revocation
    revoke_path.write_text(json.dumps({"*": now + 100}), encoding="utf-8")
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(iat=now))) is None
    # 大小写归一化后的账号键匹配
    revoke_path.write_text(json.dumps({"ALICE": now + 100}), encoding="utf-8")
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(iat=now))) is None
    # corrupt file -> fail closed
    revoke_path.write_text("{broken", encoding="utf-8")
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims())) is None
    # non-dict -> fail closed
    revoke_path.write_text("[]", encoding="utf-8")
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims())) is None
    # configured but missing -> fail closed
    cfg_missing = replace(settings, revoke_file=str(tmp_path / "does-not-exist.json"))
    verifier_missing = CasdoorTokenVerifier(cfg_missing, fetcher=lambda url: {"keys": [public_jwk]})
    assert await verifier_missing.verify_token(sign_token(rsa_pem, base_claims())) is None


async def test_revoke_file_rejects_nonfinite_nonpositive_and_duplicate_keys(settings, rsa_pem, tmp_path, public_jwk):
    now = int(time.time())
    revoke_path = tmp_path / "revoke.json"
    cfg = replace(settings, revoke_file=str(revoke_path))
    verifier = CasdoorTokenVerifier(cfg, fetcher=lambda url: {"keys": [public_jwk]})
    token = sign_token(rsa_pem, base_claims(iat=now))
    for content in (
        '{"alice": NaN}',
        '{"alice": Infinity}',
        '{"alice": -Infinity}',
        '{"alice": 0}',
        '{"alice": -1}',
        '{"Alice": ' + str(now + 100) + ', "alice": ' + str(now + 100) + '}',
        '{"alice": true}',
        '{"alice": "9999999999"}',
        '{"alice": 9999999999, "alice": 9999999999}',
    ):
        revoke_path.write_text(content, encoding="utf-8")
        assert await verifier.verify_token(token) is None, content


async def test_revoke_file_rejects_invalid_iat_values(settings, rsa_pem, tmp_path, public_jwk):
    now = int(time.time())
    revoke_path = tmp_path / "revoke.json"
    revoke_path.write_text(json.dumps({"*": now + 100}), encoding="utf-8")
    cfg = replace(settings, revoke_file=str(revoke_path))
    verifier = CasdoorTokenVerifier(cfg, fetcher=lambda url: {"keys": [public_jwk]})
    for bad_iat in (float("nan"), float("inf"), "1700000000", True, 0, -1):
        claims = base_claims()
        claims["iat"] = bad_iat
        assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None, bad_iat
    claims = base_claims()
    claims.pop("iat")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is None


async def test_jwks_fetch_failure_rejects(settings, rsa_pem):
    def bad_fetcher(url):
        raise RuntimeError("network down")

    verifier = CasdoorTokenVerifier(settings, fetcher=bad_fetcher)
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims())) is None


async def test_token_without_iat_revocation_entry_allowed(settings, rsa_pem, tmp_path, public_jwk):
    revoke_path = tmp_path / "revoke.json"
    revoke_path.write_text(json.dumps({"other": int(time.time())}), encoding="utf-8")
    cfg = replace(settings, revoke_file=str(revoke_path))
    verifier = CasdoorTokenVerifier(cfg, fetcher=lambda url: {"keys": [public_jwk]})
    claims = base_claims()
    claims.pop("iat")
    assert await verifier.verify_token(sign_token(rsa_pem, claims)) is not None


async def test_fetcher_without_url_argument_supported(settings, rsa_pem, public_jwk):
    verifier = CasdoorTokenVerifier(settings, fetcher=lambda: {"keys": [public_jwk]})
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims())) is not None


async def test_future_iat_still_checked_against_revocation_only(settings, rsa_pem, public_jwk, tmp_path):
    now = int(time.time())
    revoke_path = tmp_path / "revoke.json"
    revoke_path.write_text(json.dumps({"alice": now + 100}), encoding="utf-8")
    cfg = replace(settings, revoke_file=str(revoke_path))
    verifier = CasdoorTokenVerifier(cfg, fetcher=lambda url: {"keys": [public_jwk]})
    # iat 晚于撤销时间 -> 未撤销（不额外因 iat 在未来而拒绝）
    assert await verifier.verify_token(sign_token(rsa_pem, base_claims(iat=now + 200))) is not None
