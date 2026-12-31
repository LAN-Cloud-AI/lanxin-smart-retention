"""Casdoor / OIDC 访问令牌校验（RS256 + JWKS 缓存 + 严格声明检查）。"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import time
from typing import Any, Callable

import httpx
import jwt
from mcp.server.auth.provider import AccessToken, TokenVerifier

from .config import DEFAULT_JWKS_TTL, Settings
from .identity import normalize_account_key, username_from_claims
from .oauth_provider import derive_oauth_jwt_key
from .revocation import RevocationFileError, load_revocation_file

logger = logging.getLogger(__name__)

JWKS_FETCH_TIMEOUT = 5.0
JWKS_MAX_BYTES = 1024 * 1024
JWKS_MIN_FORCED_REFRESH_INTERVAL = 30.0
JWKS_FAILURE_BACKOFF_BASE = 5.0
JWKS_FAILURE_BACKOFF_MAX = 300.0
JWKS_NEGATIVE_KID_TTL = 30.0
JWKS_MAX_NEGATIVE_KIDS = 128


class _InvalidToken(Exception):
    """内部校验失败；reason 为固定短语，绝不包含 token 原文或密钥。"""


async def _default_fetch_jwks(url: str) -> dict[str, Any]:
    """异步获取 JWKS：不跟随重定向、限制超时与响应体大小。"""
    timeout = httpx.Timeout(JWKS_FETCH_TIMEOUT)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        async with client.stream("GET", url, headers={"Accept": "application/json"}) as resp:
            if resp.status_code != 200:
                raise ValueError(f"JWKS HTTP status {resp.status_code}")
            declared = resp.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > JWKS_MAX_BYTES:
                        raise ValueError("JWKS response too large")
                except ValueError as exc:
                    if "too large" in str(exc):
                        raise
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > JWKS_MAX_BYTES:
                    raise ValueError("JWKS response too large")
                chunks.append(chunk)
    data = b"".join(chunks).decode("utf-8")
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ValueError("JWKS response is not an object")
    return parsed


class CasdoorTokenVerifier(TokenVerifier):
    """校验 Casdoor 签发的 access-token。

    - JWKS 按 TTL 缓存；强制刷新有全局冷却、失败退避与有界负缓存，并合并并发刷新；
    - 仅接受 RS256；
    - 严格校验 iss / exp / nbf(leeway=30) / tokenType / aud / owner / isForbidden / isDeleted / 撤销文件。
    """

    def __init__(
        self,
        cfg: Settings,
        fetcher: Callable[..., Any] | None = None,
        *,
        jwks_fetcher: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self._fetcher = fetcher or jwks_fetcher or _default_fetch_jwks
        self._clock = clock or time.monotonic
        self._keys: dict[str, dict[str, Any]] = {}
        self._fetched_at: float = 0.0
        self._has_fetched = False
        self._lock = asyncio.Lock()
        self._last_forced_refresh_at: float | None = None
        self._backoff_until: float = 0.0
        self._failure_count = 0
        self._negative_kids: dict[str, float] = {}
        ttl = float(cfg.jwks_ttl)
        self._ttl = ttl if math.isfinite(ttl) and ttl > 0 else DEFAULT_JWKS_TTL

    @staticmethod
    def _fetcher_wants_url(fetcher: Callable[..., Any]) -> bool:
        try:
            sig = inspect.signature(fetcher)
        except (TypeError, ValueError):
            return True
        for param in sig.parameters.values():
            if param.kind in (inspect.Parameter.POSITIONAL_ONLY,
                              inspect.Parameter.POSITIONAL_OR_KEYWORD,
                              inspect.Parameter.VAR_POSITIONAL):
                return True
        return False

    async def _call_fetcher(self) -> dict[str, dict[str, Any]]:
        wants_url = self._fetcher_wants_url(self._fetcher)
        if inspect.iscoroutinefunction(self._fetcher):
            async def _invoke():
                result = self._fetcher(self.cfg.jwks_url) if wants_url else self._fetcher()
                if inspect.isawaitable(result):
                    result = await result
                return result

            result = await _invoke()
        else:
            # 同步自定义 fetch 放到线程执行，避免阻塞事件循环。
            def _sync_call():
                return self._fetcher(self.cfg.jwks_url) if wants_url else self._fetcher()

            result = await asyncio.to_thread(_sync_call)
            if inspect.isawaitable(result):
                result = await result

        if not isinstance(result, dict):
            raise ValueError("JWKS payload is not an object")
        raw_keys = result.get("keys")
        if not isinstance(raw_keys, list):
            raise ValueError("JWKS payload missing keys list")
        keys: dict[str, dict[str, Any]] = {}
        seen_kids: set[str] = set()
        for idx, item in enumerate(raw_keys):
            if not isinstance(item, dict):
                raise ValueError("JWKS key is not an object")
            kid_val = item.get("kid")
            if kid_val is not None:
                if not isinstance(kid_val, str) or not kid_val.strip():
                    raise ValueError("invalid JWKS kid")
                kid = kid_val
                if kid in seen_kids:
                    raise ValueError("duplicate JWKS kid")
                seen_kids.add(kid)
                key_id = kid
            else:
                key_id = f"__nokid_{idx}__"
            use = item.get("use")
            if use is not None:
                if not isinstance(use, str):
                    raise ValueError("invalid JWKS use")
                if use != "sig":
                    continue
            key_ops = item.get("key_ops")
            if key_ops is not None:
                if not isinstance(key_ops, list) or not all(isinstance(x, str) for x in key_ops):
                    raise ValueError("invalid JWKS key_ops")
                if "verify" not in key_ops:
                    continue
            keys[key_id] = item
        return keys

    async def _refresh_locked(self, now: float, *, forced: bool) -> None:
        try:
            keys = await asyncio.wait_for(self._call_fetcher(), timeout=JWKS_FETCH_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            self._failure_count += 1
            backoff = min(
                JWKS_FAILURE_BACKOFF_BASE * (2 ** min(self._failure_count - 1, 20)),
                JWKS_FAILURE_BACKOFF_MAX,
            )
            self._backoff_until = now + backoff
            if forced:
                self._last_forced_refresh_at = now
            logger.warning("lanxin_mcp JWKS fetch failed: %s", type(exc).__name__)
            raise _InvalidToken("jwks_unavailable") from exc
        self._keys = keys
        self._fetched_at = now
        self._has_fetched = True
        self._failure_count = 0
        self._backoff_until = 0.0
        if forced:
            self._last_forced_refresh_at = now

    async def _get_keys(self, force: bool = False, kid: Any = None) -> tuple[dict[str, dict[str, Any]], bool]:
        kid_key = str(kid) if kid is not None else None
        if kid_key is not None and len(kid_key) > 256:
            kid_key = kid_key[:256]
        async with self._lock:
            now = self._clock()
            if not force:
                if self._has_fetched and (now - self._fetched_at) < self._ttl:
                    return self._keys, False
                if now < self._backoff_until:
                    raise _InvalidToken("jwks_unavailable")
                await self._refresh_locked(now, forced=False)
                return self._keys, True

            if kid_key is not None:
                until = self._negative_kids.get(kid_key)
                if until is not None and now < until:
                    return self._keys, False
            if (
                self._last_forced_refresh_at is not None
                and (now - self._last_forced_refresh_at) < JWKS_MIN_FORCED_REFRESH_INTERVAL
            ):
                return self._keys, False
            if now < self._backoff_until:
                return self._keys, False
            await self._refresh_locked(now, forced=True)
            return self._keys, True

    async def _remember_unknown(self, kid: Any, *, mark_cooldown: bool = False) -> None:
        if kid is None:
            return
        key = str(kid)[:128]
        async with self._lock:
            now = self._clock()
            self._negative_kids.pop(key, None)
            self._negative_kids[key] = now + JWKS_NEGATIVE_KID_TTL
            expired = [k for k, expiry in self._negative_kids.items() if expiry <= now]
            for k in expired:
                self._negative_kids.pop(k, None)
            while len(self._negative_kids) > JWKS_MAX_NEGATIVE_KIDS:
                oldest = next(iter(self._negative_kids))
                self._negative_kids.pop(oldest, None)
            if mark_cooldown:
                self._last_forced_refresh_at = now

    @staticmethod
    def _select_key(keys: dict[str, dict[str, Any]], kid: Any) -> dict[str, Any] | None:
        if kid is not None:
            return keys.get(str(kid))
        if len(keys) == 1:
            return next(iter(keys.values()))
        return None

    def _check_revocation(self, claims: dict[str, Any]) -> None:
        path = (self.cfg.revoke_file or "").strip()
        if not path:
            return
        try:
            revocations = load_revocation_file(path)
        except FileNotFoundError as exc:
            logger.warning("lanxin_mcp revoke file unavailable: %s", type(exc).__name__)
            raise _InvalidToken("revoke_file_unreadable") from exc
        except RevocationFileError as exc:
            logger.warning("lanxin_mcp revoke file invalid: %s", type(exc).__name__)
            raise _InvalidToken("revoke_file_invalid") from exc
        except Exception as exc:  # noqa: BLE001 - 损坏/不可读/不存在一律 fail-closed
            logger.warning("lanxin_mcp revoke file unavailable: %s", type(exc).__name__)
            raise _InvalidToken("revoke_file_unreadable") from exc

        account = normalize_account_key(username_from_claims(claims))
        rev_ts = max(revocations.get(account, 0.0), revocations.get("*", 0.0))
        if rev_ts > 0:
            if "iat" not in claims or claims.get("iat") is None:
                raise _InvalidToken("revoked_missing_iat")
            raw_iat = claims.get("iat")
            if isinstance(raw_iat, bool) or not isinstance(raw_iat, (int, float)):
                raise _InvalidToken("revoked_invalid_iat")
            iat = float(raw_iat)
            if not math.isfinite(iat) or iat <= 0:
                raise _InvalidToken("revoked_invalid_iat")
            if iat <= rev_ts:
                raise _InvalidToken("revoked")

    @staticmethod
    def _parse_scopes(claims: dict[str, Any]) -> list[str]:
        """只解析 JWT 实际声明的 scope；缺失/空值返回空列表，绝不回填默认 scope。"""
        raw = claims.get("scope")
        if raw is None:
            raw = claims.get("scopes")
        if isinstance(raw, str):
            parts = raw.replace(",", " ").split()
        elif isinstance(raw, list):
            parts = [item.strip() for item in raw if isinstance(item, str) and item.strip()]
        else:
            parts = []
        return list(dict.fromkeys(parts))

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await self._verify(token)
        except _InvalidToken as exc:
            logger.debug("lanxin_mcp token rejected: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001 - 任何异常都按无效 token 处理，不泄漏细节
            logger.debug("lanxin_mcp token rejected: %s", type(exc).__name__)
            return None

    async def _verify(self, token: str) -> AccessToken:
        if not isinstance(token, str) or not token.strip():
            raise _InvalidToken("empty")
        token = token.strip()
        try:
            header = jwt.get_unverified_header(token)
        except Exception as exc:  # noqa: BLE001
            raise _InvalidToken("bad_header") from exc
        if not isinstance(header, dict):
            raise _InvalidToken("bad_alg")
        alg = header.get("alg")
        if alg == "HS256" and (self.cfg.sso_secret or "").strip():
            key = derive_oauth_jwt_key(self.cfg.sso_secret)
            try:
                claims = jwt.decode(
                    token,
                    key=key,
                    algorithms=["HS256"],
                    leeway=30,
                    options={
                        "verify_signature": True,
                        "verify_exp": True,
                        "verify_nbf": True,
                        "verify_iat": False,
                        "verify_aud": False,
                        "verify_iss": False,
                        "require": ["exp", "iss"],
                    },
                )
            except Exception as exc:  # noqa: BLE001
                raise _InvalidToken("jwt_decode_failed") from exc
            if not isinstance(claims, dict):
                raise _InvalidToken("bad_claims")
            allowed_iss = {self.cfg.issuer, self.cfg.resource_origin}
            if claims.get("iss") not in allowed_iss:
                raise _InvalidToken("bad_iss")
        elif alg == "RS256":
            kid = header.get("kid")
            keys, fetched_now = await self._get_keys(force=False)
            jwk = self._select_key(keys, kid)
            if jwk is None and not fetched_now:
                keys, _ = await self._get_keys(force=True, kid=kid)
                jwk = self._select_key(keys, kid)
            if jwk is None:
                await self._remember_unknown(kid, mark_cooldown=fetched_now)
                raise _InvalidToken("unknown_kid")
            if jwk.get("kty") != "RSA":
                raise _InvalidToken("bad_key_type")
            if jwk.get("alg") not in (None, "RS256"):
                raise _InvalidToken("bad_key_alg")
            if jwk.get("use") not in (None, "sig"):
                raise _InvalidToken("bad_key_use")
            key_ops = jwk.get("key_ops")
            if key_ops is not None and (not isinstance(key_ops, list) or "verify" not in key_ops):
                raise _InvalidToken("bad_key_ops")

            try:
                public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            except Exception as exc:  # noqa: BLE001
                raise _InvalidToken("bad_jwk") from exc
            try:
                claims = jwt.decode(
                    token,
                    key=public_key,
                    algorithms=["RS256"],
                    issuer=self.cfg.issuer,
                    leeway=30,
                    options={
                        "verify_signature": True,
                        "verify_exp": True,
                        "verify_nbf": True,
                        "verify_iat": False,
                        "verify_aud": False,
                        "verify_iss": True,
                        "require": ["exp", "iss"],
                    },
                )
            except Exception as exc:  # noqa: BLE001
                raise _InvalidToken("jwt_decode_failed") from exc
            if not isinstance(claims, dict):
                raise _InvalidToken("bad_claims")
            if claims.get("iss") != self.cfg.issuer:
                raise _InvalidToken("bad_iss")
        else:
            raise _InvalidToken("bad_alg")
        if claims.get("tokenType") != "access-token":
            raise _InvalidToken("bad_token_type")

        aud = claims.get("aud")
        if isinstance(aud, str):
            if not aud:
                raise _InvalidToken("bad_aud")
            audiences = [aud]
        elif isinstance(aud, list):
            if not aud or not all(isinstance(item, str) for item in aud):
                raise _InvalidToken("bad_aud")
            audiences = list(aud)
        else:
            raise _InvalidToken("bad_aud")
        if self.cfg.resource_url not in audiences:
            raise _InvalidToken("bad_aud")

        if claims.get("owner") != self.cfg.org:
            raise _InvalidToken("bad_owner")
        for field in ("isForbidden", "isDeleted"):
            if field in claims:
                state = claims.get(field)
                if not isinstance(state, bool):
                    raise _InvalidToken("bad_status_claim")
                if state:
                    raise _InvalidToken("forbidden_or_deleted")

        self._check_revocation(claims)

        raw_exp = claims.get("exp")
        if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)):
            raise _InvalidToken("bad_exp")
        exp_value = float(raw_exp)
        if not math.isfinite(exp_value):
            raise _InvalidToken("bad_exp")
        expires_at = int(exp_value)

        identity_name = (
            claims.get("name") or claims.get("preferred_username") or claims.get("sub") or ""
        )
        minimal_claims: dict[str, Any] = {
            "name": identity_name,
            "displayName": claims.get("displayName") or identity_name or "",
            "email": claims.get("email") or "",
            "owner": claims.get("owner") or "",
            "roles": claims.get("roles") if isinstance(claims.get("roles"), list) else [],
            "iat": claims.get("iat"),
            "jti": claims.get("jti"),
        }
        if alg == "HS256":
            if isinstance(claims.get("role"), str) and claims["role"]:
                minimal_claims["role"] = claims["role"]
            if "ga" in claims:
                minimal_claims["ga"] = bool(claims.get("ga"))
            if "gr" in claims:
                minimal_claims["gr"] = bool(claims.get("gr"))
            if isinstance(claims.get("ap"), list):
                minimal_claims["ap"] = list(claims["ap"])
        return AccessToken(
            token=token,
            client_id=str(claims.get("azp") or ""),
            scopes=self._parse_scopes(claims),
            expires_at=expires_at,
            resource=self.cfg.resource_url,
            subject=str(claims.get("sub") or claims.get("name") or ""),
            claims=minimal_claims,
        )


DualTokenVerifier = CasdoorTokenVerifier
