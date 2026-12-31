"""内置标准 OAuth 2.0 Authorization Server（RFC 8414 / RFC 7591 DCR / Authorization Code + PKCE S256 / Refresh Token 轮换）。

直接复用统一网关共享的 `lx_sso` 登录 Cookie（支持飞书 OTP / 飞书一键登录 / 密码三合一与强制设密闭环），
向全员开放 MCP 连接，但权限始终与系统实时权限完全一致（非超管全只读，唯独超管全写）。
严禁在源码/模板中硬编码任何真实公网域名或手机号字面量。
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
from html import escape
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import Settings
from .identity import normalize_account_key
from .policy import APP_LABELS, ROLE_LABELS, principal_from_claims
from .revocation import RevocationFileError, load_revocation_file

logger = logging.getLogger(__name__)

_SSO_TOKEN_PREFIX = "lanxin_sso_v1"
_JWT_DERIVE_LABEL = b"lanxin-mcp-oauth-jwt-v1"
_CSRF_PREFIX = "lanxin-mcp-consent-csrf-v1"

ACCESS_TOKEN_TTL = 12 * 3600       # 12 小时
REFRESH_TOKEN_TTL = 30 * 86400     # 30 天
AUTH_CODE_TTL = 120                # 120 秒一次性授权码

_DESKTOP_REDIRECT_SCHEMES = frozenset({
    "cursor", "trae", "claude", "windsurf", "vscode", "cherrystudio",
})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def derive_oauth_jwt_key(sso_secret: str) -> bytes:
    """由共享 `LANXIN_AUTH_SSO_SECRET` 派生独立 HS256 JWT 签名密钥。"""
    return hmac.new(str(sso_secret).encode("utf-8"), _JWT_DERIVE_LABEL, hashlib.sha256).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_lx_sso_cookie(sso_secret: str, token: str, *, now: float | None = None) -> dict[str, Any] | None:
    """验签统一网关 `lx_sso` Cookie（与 `lanxin_auth.core.verify_sso_token` 算法完全一致）。"""
    if not sso_secret or not token or "." not in token:
        return None
    try:
        body, mac = token.rsplit(".", 1)
        expected = hmac.new(
            sso_secret.encode("utf-8"),
            (_SSO_TOKEN_PREFIX + "." + body).encode("utf-8"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(_b64e(expected), mac):
            return None
        payload = json.loads(_b64d(body).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        ts = time.time() if now is None else float(now)
        if float(payload.get("exp") or 0) <= ts:
            return None
        return payload
    except Exception:  # noqa: BLE001
        return None


def _is_revoked_sso(cfg: Settings, sso_payload: dict[str, Any]) -> bool:
    path = (cfg.revoke_file or "").strip()
    if not path:
        return False
    try:
        revocations = load_revocation_file(path)
    except (FileNotFoundError, RevocationFileError, Exception):  # noqa: BLE001
        return True
    account = normalize_account_key(sso_payload.get("name") or sso_payload.get("sub") or "")
    rev_ts = max(revocations.get(account, 0.0), revocations.get("*", 0.0))
    if rev_ts <= 0:
        return False
    iat = float(sso_payload.get("iat") or 0)
    return iat <= 0 or iat <= rev_ts


def is_allowed_redirect_uri(uri: Any) -> bool:
    """校验 RFC 7591 DCR / OAuth 2.0 `redirect_uri`（支持回环、HTTPS 与主流桌面 AI 客户端 scheme）。"""
    if not isinstance(uri, str):
        return False
    text = uri.strip()
    if not text or len(text) > 1024 or any(ord(ch) < 33 for ch in text):
        return False
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if parsed.fragment:
        return False
    if scheme == "https":
        return bool(parsed.netloc and parsed.hostname)
    if scheme == "http":
        return bool(parsed.netloc and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS)
    if scheme in _DESKTOP_REDIRECT_SCHEMES:
        return bool(parsed.netloc or parsed.path)
    return False


def _verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    ver = str(code_verifier or "").strip()
    chal = str(code_challenge or "").strip()
    if not ver or len(ver) < 43 or len(ver) > 128 or not chal:
        return False
    digest = hashlib.sha256(ver.encode("ascii")).digest()
    return hmac.compare_digest(_b64e(digest), chal)


def _append_query(url: str, params: dict[str, str]) -> str:
    parsed = urlparse(url)
    existing = list(parse_qsl(parsed.query, keep_blank_values=True))
    existing.extend((k, v) for k, v in params.items() if v is not None)
    return urlunparse(parsed._replace(query=urlencode(existing)))


class OAuthStateStore:
    """持久化 DCR 客户端、一次性 PKCE 授权码与轮换 Refresh Token（原子 0600 落盘，支持内存模式）。"""

    def __init__(self, path: str = "", *, clock=time.time) -> None:
        self.path = str(path or "").strip()
        self.clock = clock
        self._lock = threading.RLock()
        self._mem: dict[str, Any] = {"clients": {}, "codes": {}, "refresh_tokens": {}}

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"clients": {}, "codes": {}, "refresh_tokens": {}}

    @staticmethod
    def _prune(doc: dict[str, Any], now: float) -> None:
        for key in ("clients", "codes", "refresh_tokens"):
            if not isinstance(doc.get(key), dict):
                doc[key] = {}
        for ckey in list(doc["codes"].keys()):
            rec = doc["codes"].get(ckey)
            if not isinstance(rec, dict) or float(rec.get("exp") or 0) <= now:
                doc["codes"].pop(ckey, None)
        for rkey in list(doc["refresh_tokens"].keys()):
            rec = doc["refresh_tokens"].get(rkey)
            if not isinstance(rec, dict) or float(rec.get("exp") or 0) <= now:
                doc["refresh_tokens"].pop(rkey, None)

    def _with_doc(self, fn, *, write: bool = True) -> Any:
        now = float(self.clock())
        with self._lock:
            if not self.path:
                doc = json.loads(json.dumps(self._mem))
                self._prune(doc, now)
                res = fn(doc, now)
                if write:
                    self._mem = doc
                return res
            abs_p = os.path.abspath(os.path.expanduser(self.path))
            parent = os.path.dirname(abs_p)
            os.makedirs(parent, exist_ok=True)
            with open(abs_p + ".lock", "a", encoding="utf-8") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    with open(abs_p, encoding="utf-8") as f:
                        raw = json.load(f)
                    doc = raw if isinstance(raw, dict) else self._empty()
                except (FileNotFoundError, ValueError, OSError):
                    doc = self._empty()
                self._prune(doc, now)
                res = fn(doc, now)
                if write:
                    fd, tmp = tempfile.mkstemp(prefix=".mcp-oauth-", dir=parent)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump(doc, f, ensure_ascii=False, sort_keys=True)
                        os.chmod(tmp, 0o600)
                        os.replace(tmp, abs_p)
                    except BaseException:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                        raise
                return res

    def register_client(
        self,
        *,
        client_name: str,
        redirect_uris: list[str],
        token_endpoint_auth_method: str = "none",
        scope: str = "",
    ) -> dict[str, Any]:
        cid = "mcp_" + secrets.token_urlsafe(18)
        auth_method = token_endpoint_auth_method if token_endpoint_auth_method in (
            "none", "client_secret_post", "client_secret_basic"
        ) else "none"
        csec = secrets.token_urlsafe(24) if auth_method != "none" else ""

        def _reg(doc: dict[str, Any], now: float) -> dict[str, Any]:
            rec: dict[str, Any] = {
                "client_id": cid,
                "client_name": (client_name or "MCP 客户端").strip()[:80],
                "redirect_uris": list(redirect_uris),
                "token_endpoint_auth_method": auth_method,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": scope,
                "client_id_issued_at": int(now),
            }
            if csec:
                rec["client_secret"] = csec
                rec["client_secret_expires_at"] = 0
            doc["clients"][cid] = rec
            return dict(rec)

        return self._with_doc(_reg, write=True)

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        cid = str(client_id or "").strip()
        if not cid:
            return None

        def _get(doc: dict[str, Any], _now: float):
            rec = doc["clients"].get(cid)
            return dict(rec) if isinstance(rec, dict) else None

        return self._with_doc(_get, write=False)

    def create_auth_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        scopes: list[str],
        user_claims: dict[str, Any],
    ) -> str:
        code = secrets.token_urlsafe(32)

        def _save(doc: dict[str, Any], now: float) -> str:
            doc["codes"][code] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "scopes": list(scopes),
                "user_claims": dict(user_claims),
                "exp": now + AUTH_CODE_TTL,
            }
            return code

        return self._with_doc(_save, write=True)

    def consume_auth_code(self, code: str) -> dict[str, Any] | None:
        key = str(code or "").strip()
        if not key:
            return None

        def _pop(doc: dict[str, Any], now: float):
            rec = doc["codes"].pop(key, None)
            if not isinstance(rec, dict) or float(rec.get("exp") or 0) <= now:
                return None
            return dict(rec)

        return self._with_doc(_pop, write=True)

    def create_refresh_token(
        self,
        *,
        client_id: str,
        scopes: list[str],
        user_claims: dict[str, Any],
    ) -> str:
        rt = "mhrt_" + secrets.token_urlsafe(32)

        def _save(doc: dict[str, Any], now: float) -> str:
            doc["refresh_tokens"][rt] = {
                "client_id": client_id,
                "scopes": list(scopes),
                "user_claims": dict(user_claims),
                "exp": now + REFRESH_TOKEN_TTL,
                "iat": now,
            }
            return rt

        return self._with_doc(_save, write=True)

    def rotate_refresh_token(self, token: str, *, client_id: str) -> tuple[dict[str, Any] | None, str]:
        old = str(token or "").strip()
        if not old:
            return None, ""
        new_rt = "mhrt_" + secrets.token_urlsafe(32)

        def _rotate(doc: dict[str, Any], now: float):
            rec = doc["refresh_tokens"].get(old)
            if not isinstance(rec, dict) or float(rec.get("exp") or 0) <= now:
                doc["refresh_tokens"].pop(old, None)
                return None, ""
            if str(rec.get("client_id") or "") != client_id:
                return None, ""
            doc["refresh_tokens"].pop(old, None)
            doc["refresh_tokens"][new_rt] = {
                "client_id": client_id,
                "scopes": list(rec.get("scopes") or []),
                "user_claims": dict(rec.get("user_claims") or {}),
                "exp": now + REFRESH_TOKEN_TTL,
                "iat": now,
            }
            return dict(rec), new_rt

        return self._with_doc(_rotate, write=True)

    def revoke_token(self, token: str) -> None:
        key = str(token or "").strip()
        if not key:
            return

        def _del(doc: dict[str, Any], _now: float) -> None:
            doc["refresh_tokens"].pop(key, None)
            doc["codes"].pop(key, None)

        self._with_doc(_del, write=True)


def build_as_metadata(cfg: Settings) -> dict[str, Any]:
    origin = cfg.resource_origin
    return {
        "issuer": origin,
        "authorization_endpoint": f"{origin}/mcp/oauth/authorize",
        "token_endpoint": f"{origin}/mcp/oauth/token",
        "registration_endpoint": f"{origin}/mcp/oauth/register",
        "revocation_endpoint": f"{origin}/mcp/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": list(cfg.scopes),
    }


def _cors_json_headers(*, methods: str = "GET, POST, OPTIONS") -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": methods,
        "Access-Control-Allow-Headers": "Authorization, Content-Type, MCP-Protocol-Version",
        "Access-Control-Max-Age": "600",
    }


def _csrf_token(sso_secret: str, sso_cookie: str, client_id: str, code_challenge: str) -> str:
    msg = f"{_CSRF_PREFIX}|{sso_cookie}|{client_id}|{code_challenge}".encode("utf-8")
    return hmac.new(sso_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _roles_from_sso_payload(cfg: Settings, sso_payload: dict[str, Any]) -> list[str]:
    prefix = cfg.role_prefix or "lanxin-"
    role = str(sso_payload.get("role") or "user")
    ga = bool(sso_payload.get("ga")) or role == "admin"
    gr = bool(sso_payload.get("gr")) or role == "readonly_admin"
    roles: list[str] = []
    if ga:
        roles.append(prefix + "admin")
    elif gr:
        roles.append(prefix + "readonly-admin")
    elif role == "supervisor":
        roles.append(prefix + "supervisor")
    elif role == "store":
        roles.append(prefix + "store")
    for app_id in sso_payload.get("ap") or []:
        if isinstance(app_id, str) and app_id:
            roles.append(f"{prefix}app-{app_id}")
    return list(dict.fromkeys(roles))


def _mint_access_jwt(cfg: Settings, user_claims: dict[str, Any], scopes: list[str], client_id: str, *, now: float) -> str:
    key = derive_oauth_jwt_key(cfg.sso_secret)
    exp = int(now) + ACCESS_TOKEN_TTL
    payload = {
        "iss": cfg.resource_origin,
        "aud": cfg.resource_url,
        "tokenType": "access-token",
        "owner": cfg.org,
        "sub": str(user_claims.get("sub") or user_claims.get("name") or ""),
        "name": str(user_claims.get("name") or ""),
        "displayName": str(user_claims.get("displayName") or user_claims.get("name") or ""),
        "email": str(user_claims.get("email") or ""),
        "roles": list(user_claims.get("roles") or []),
        "role": str(user_claims.get("role") or "user"),
        "ga": bool(user_claims.get("ga")),
        "gr": bool(user_claims.get("gr")),
        "ap": list(user_claims.get("ap") or []),
        "azp": client_id,
        "scope": " ".join(scopes),
        "iat": int(now),
        "exp": exp,
        "jti": secrets.token_urlsafe(16),
    }
    return jwt.encode(payload, key, algorithm="HS256")


def _extract_client_auth(request: Request, form_data: dict[str, Any]) -> tuple[str, str]:
    auth_hdr = request.headers.get("authorization") or ""
    if auth_hdr.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
            cid, _, csec = decoded.partition(":")
            return cid.strip(), csec
        except Exception:  # noqa: BLE001
            return "", ""
    return str(form_data.get("client_id") or "").strip(), str(form_data.get("client_secret") or "")


def _verify_client_secret(client: dict[str, Any], provided_secret: str) -> bool:
    method = str(client.get("token_endpoint_auth_method") or "none")
    if method == "none":
        return True
    expected = str(client.get("client_secret") or "")
    if not expected:
        return True
    return hmac.compare_digest(expected.encode("utf-8"), str(provided_secret or "").encode("utf-8"))


def _render_consent_html(
    *,
    client_name: str,
    user_display: str,
    role_label: str,
    app_labels: list[str],
    is_admin: bool,
    hidden_fields: dict[str, str],
) -> str:
    perm_badge = (
        "超级管理员：全系统读写权限"
        if is_admin
        else "只读访问（与本人系统权限实时同步）"
    )
    badge_bg = "#eff6ff" if is_admin else "#f0fdf4"
    badge_bd = "#bfdbfe" if is_admin else "#bbf7d0"
    badge_fg = "#1d4ed8" if is_admin else "#166534"
    tags_html = "".join(
        f'<span class="mc-tag">{escape(lbl)}</span>' for lbl in app_labels
    ) or '<span class="mc-tag">基础门户</span>'
    hidden_html = "\n".join(
        f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
        for k, v in hidden_fields.items()
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
  <title>授权连接 · 兰芯保客 MCP</title>
  <style>
    html, body {{ height: 100%; margin: 0; background: #f5f7fa; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; color: #0f172a; }}
    .mc-shell {{ min-height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 28px 16px; box-sizing: border-box; }}
    .mc-card {{ width: 100%; max-width: 440px; background: #ffffff; border-radius: 16px; box-shadow: 0 12px 36px rgba(15, 23, 42, 0.08); padding: 32px 28px 28px; box-sizing: border-box; }}
    .mc-head {{ text-align: center; margin-bottom: 22px; }}
    .mc-head h1 {{ margin: 0; font-size: 21px; font-weight: 600; line-height: 1.35; color: #0f172a; }}
    .mc-client {{ margin-top: 8px; font-size: 14px; line-height: 1.5; color: #334155; }}
    .mc-info {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 12px; padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; margin-bottom: 16px; }}
    .mc-row {{ display: flex; justify-content: space-between; align-items: center; gap: 12px; font-size: 13.5px; line-height: 1.5; }}
    .mc-label {{ color: #475569; flex: none; }}
    .mc-val {{ color: #0f172a; font-weight: 600; text-align: right; }}
    .mc-scope {{ padding: 10px 14px; border-radius: 10px; font-size: 13.5px; font-weight: 500; line-height: 1.5; background: {badge_bg}; border: 1px solid {badge_bd}; color: {badge_fg}; margin-bottom: 16px; }}
    .mc-apps-title {{ font-size: 13px; font-weight: 600; color: #334155; margin-bottom: 8px; }}
    .mc-tags {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 22px; }}
    .mc-tag {{ display: inline-flex; align-items: center; padding: 3px 10px; border-radius: 999px; font-size: 12.5px; line-height: 1.4; background: #f1f5f9; color: #1e293b; border: 1px solid #e2e8f0; }}
    .mc-actions {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }}
    .mc-btn {{ height: 44px; border-radius: 10px; font-size: 14.5px; font-weight: 600; cursor: pointer; border: 1px solid transparent; transition: background-color 150ms ease, border-color 150ms ease; }}
    .mc-btn-primary {{ background: #1677ff; color: #ffffff; }}
    .mc-btn-primary:hover {{ background: #0958d9; }}
    .mc-btn-cancel {{ background: #f8fafc; border-color: #cbd5e1; color: #0f172a; }}
    .mc-btn-cancel:hover {{ background: #f1f5f9; border-color: #94a3b8; }}
    .mc-foot {{ margin-top: 20px; text-align: center; font-size: 12px; color: #475569; }}
  </style>
</head>
<body>
  <main class="mc-shell">
    <section class="mc-card" aria-label="授权连接兰芯保客 MCP">
      <div class="mc-head">
        <h1>授权连接兰芯保客 MCP</h1>
        <div class="mc-client">应用 <strong>{escape(client_name)}</strong> 请求以您的身份访问云驰售后工作台数据</div>
      </div>
      <div class="mc-info">
        <div class="mc-row"><span class="mc-label">当前登录人</span><span class="mc-val">{escape(user_display)}</span></div>
        <div class="mc-row"><span class="mc-label">用户群体</span><span class="mc-val">{escape(role_label)}</span></div>
      </div>
      <div class="mc-scope">{escape(perm_badge)}</div>
      <div class="mc-apps-title">当前可访问系统</div>
      <div class="mc-tags">{tags_html}</div>
      <form method="post" action="/mcp/oauth/authorize">
        {hidden_html}
        <div class="mc-actions">
          <button type="submit" name="decision" value="deny" class="mc-btn mc-btn-cancel">取消</button>
          <button type="submit" name="decision" value="approve" class="mc-btn mc-btn-primary">同意授权</button>
        </div>
      </form>
    </section>
    <footer class="mc-foot">兰芯智能保客 · 安全授权中心</footer>
  </main>
</body>
</html>"""


def register_oauth_routes(server: Any, cfg: Settings, *, clock=time.time) -> OAuthStateStore:
    """当 `cfg.sso_secret` 非空时，在 MCPServer 上挂载标准 OAuth 2.0 AS 全部路由。"""
    store = OAuthStateStore(cfg.oauth_state_path, clock=clock)
    metadata = build_as_metadata(cfg)

    async def as_metadata(request: Request) -> Response:
        headers = {**_cors_json_headers(methods="GET, OPTIONS"), "Cache-Control": "public, max-age=3600"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        return JSONResponse(metadata, headers=headers)

    async def register_client(request: Request) -> Response:
        headers = _cors_json_headers(methods="POST, OPTIONS")
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "请求体必须为 JSON"}, status_code=400, headers=headers)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400, headers=headers)
        raw_uris = body.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 20:
            return JSONResponse({"error": "invalid_redirect_uri", "error_description": "redirect_uris 不能为空"}, status_code=400, headers=headers)
        clean_uris: list[str] = []
        for u in raw_uris:
            if not is_allowed_redirect_uri(u):
                return JSONResponse(
                    {"error": "invalid_redirect_uri", "error_description": "回调地址协议或域名不被允许"},
                    status_code=400,
                    headers=headers,
                )
            clean_uris.append(u.strip())
        auth_method = str(body.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            auth_method = "none"
        rec = store.register_client(
            client_name=str(body.get("client_name") or "MCP 客户端"),
            redirect_uris=clean_uris,
            token_endpoint_auth_method=auth_method,
            scope=str(body.get("scope") or " ".join(cfg.scopes)),
        )
        return JSONResponse(rec, status_code=201, headers={**headers, "Cache-Control": "no-store"})

    def _validate_authz_params(params: dict[str, str]) -> tuple[dict[str, Any] | None, str]:
        client_id = str(params.get("client_id") or "").strip()
        redirect_uri = str(params.get("redirect_uri") or "").strip()
        response_type = str(params.get("response_type") or "").strip()
        code_challenge = str(params.get("code_challenge") or "").strip()
        code_challenge_method = str(params.get("code_challenge_method") or "").strip()
        if response_type != "code":
            return None, "不支持的 response_type（仅支持 code）"
        client = store.get_client(client_id)
        if client is None:
            return None, "无效的客户端标识（client_id 未注册）"
        if redirect_uri not in (client.get("redirect_uris") or []):
            return None, "回调地址与客户端注册记录不一致"
        if not code_challenge or len(code_challenge) < 43 or code_challenge_method != "S256":
            return None, "缺少合法的 PKCE S256 参数"
        return client, ""

    async def authorize(request: Request) -> Response:
        if request.method == "GET":
            params = {k: v for k, v in request.query_params.items()}
        else:
            form = await request.form()
            params = {k: str(v) for k, v in form.items()}

        client, err = _validate_authz_params(params)
        if err or client is None:
            return JSONResponse({"error": "invalid_request", "error_description": err}, status_code=400)

        sso_cookie = str(request.cookies.get("lx_sso") or "").strip()
        sso_data = verify_lx_sso_cookie(cfg.sso_secret, sso_cookie, now=clock())
        if sso_data is not None and _is_revoked_sso(cfg, sso_data):
            sso_data = None

        current_rel = "/mcp/oauth/authorize?" + urlencode({
            k: params[k]
            for k in ("client_id", "redirect_uri", "response_type", "scope", "state", "code_challenge", "code_challenge_method", "resource")
            if params.get(k)
        })
        if sso_data is None:
            login_url = f"{cfg.resource_origin}/_auth/login?next={quote(current_rel, safe='')}"
            return RedirectResponse(login_url, status_code=302, headers={"Cache-Control": "no-store"})
        if bool(sso_data.get("npw")):
            sp_url = f"{cfg.resource_origin}/_auth/set-password?next={quote(current_rel, safe='')}"
            return RedirectResponse(sp_url, status_code=302, headers={"Cache-Control": "no-store"})

        user_claims = {
            "sub": str(sso_data.get("sub") or sso_data.get("name") or ""),
            "name": str(sso_data.get("name") or ""),
            "displayName": str(sso_data.get("dn") or sso_data.get("name") or ""),
            "email": str(sso_data.get("em") or ""),
            "role": str(sso_data.get("role") or "user"),
            "ga": bool(sso_data.get("ga")),
            "gr": bool(sso_data.get("gr")),
            "ap": list(sso_data.get("ap") or []),
            "roles": _roles_from_sso_payload(cfg, sso_data),
        }
        principal = principal_from_claims(user_claims, cfg=cfg)
        if principal is None:
            return JSONResponse({"error": "access_denied", "error_description": "无法识别当前账号身份"}, status_code=403)

        expected_csrf = _csrf_token(cfg.sso_secret, sso_cookie, params["client_id"], params["code_challenge"])
        requested_scopes = [
            s for s in str(params.get("scope") or "").replace(",", " ").split() if s
        ] or list(cfg.scopes)
        allowed_scopes = [s for s in requested_scopes if s in set(cfg.scopes)] or list(cfg.scopes)

        if request.method == "GET":
            display_name = principal.display_name or "当前用户"
            if display_name.isdigit() and len(display_name) >= 7:
                display_name = "内部成员"
            app_labels = [
                APP_LABELS[a] for a in sorted(principal.apps) if a in APP_LABELS and a != "hub"
            ]
            html = _render_consent_html(
                client_name=str(client.get("client_name") or "MCP 客户端"),
                user_display=display_name,
                role_label=ROLE_LABELS.get(principal.global_role, principal.global_role),
                app_labels=app_labels,
                is_admin=principal.mcp_write_enabled,
                hidden_fields={
                    "client_id": params["client_id"],
                    "redirect_uri": params["redirect_uri"],
                    "response_type": "code",
                    "code_challenge": params["code_challenge"],
                    "code_challenge_method": "S256",
                    "scope": " ".join(allowed_scopes),
                    "state": params.get("state", ""),
                    "csrf_token": expected_csrf,
                },
            )
            return HTMLResponse(html, status_code=200, headers={"Cache-Control": "no-store"})

        # POST 授权确认
        got_csrf = str(params.get("csrf_token") or "")
        if not got_csrf or not hmac.compare_digest(expected_csrf, got_csrf):
            return JSONResponse({"error": "invalid_request", "error_description": "授权表单校验失败，请重新发起连接"}, status_code=403)
        state = str(params.get("state") or "")
        redirect_uri = params["redirect_uri"]
        if str(params.get("decision") or "").strip().lower() != "approve":
            err_params = {"error": "access_denied", "error_description": "用户取消授权"}
            if state:
                err_params["state"] = state
            return RedirectResponse(_append_query(redirect_uri, err_params), status_code=302, headers={"Cache-Control": "no-store"})

        code = store.create_auth_code(
            client_id=params["client_id"],
            redirect_uri=redirect_uri,
            code_challenge=params["code_challenge"],
            scopes=allowed_scopes,
            user_claims=user_claims,
        )
        ok_params = {"code": code}
        if state:
            ok_params["state"] = state
        return RedirectResponse(_append_query(redirect_uri, ok_params), status_code=302, headers={"Cache-Control": "no-store"})

    async def token_endpoint(request: Request) -> Response:
        headers = {**_cors_json_headers(methods="POST, OPTIONS"), "Cache-Control": "no-store", "Pragma": "no-cache"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        ct = (request.headers.get("content-type") or "").lower()
        if "application/json" in ct:
            try:
                raw_data = await request.json()
                form_data = raw_data if isinstance(raw_data, dict) else {}
            except Exception:  # noqa: BLE001
                form_data = {}
        else:
            form = await request.form()
            form_data = {k: str(v) for k, v in form.items()}

        grant_type = str(form_data.get("grant_type") or "").strip()
        client_id, client_secret = _extract_client_auth(request, form_data)
        client = store.get_client(client_id)
        if client is None or not _verify_client_secret(client, client_secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers=headers)

        now = float(clock())
        if grant_type == "authorization_code":
            code = str(form_data.get("code") or "").strip()
            redirect_uri = str(form_data.get("redirect_uri") or "").strip()
            code_verifier = str(form_data.get("code_verifier") or "").strip()
            rec = store.consume_auth_code(code)
            if rec is None:
                return JSONResponse({"error": "invalid_grant", "error_description": "授权码无效或已过期"}, status_code=400, headers=headers)
            if rec["client_id"] != client_id or rec["redirect_uri"] != redirect_uri:
                return JSONResponse({"error": "invalid_grant", "error_description": "客户端或回调地址不匹配"}, status_code=400, headers=headers)
            if not _verify_pkce_s256(code_verifier, rec["code_challenge"]):
                return JSONResponse({"error": "invalid_grant", "error_description": "PKCE 校验失败"}, status_code=400, headers=headers)
            scopes = list(rec.get("scopes") or cfg.scopes)
            uclaims = dict(rec.get("user_claims") or {})
            access_token = _mint_access_jwt(cfg, uclaims, scopes, client_id, now=now)
            refresh_token = store.create_refresh_token(client_id=client_id, scopes=scopes, user_claims=uclaims)
            return JSONResponse(
                {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL,
                    "refresh_token": refresh_token,
                    "scope": " ".join(scopes),
                },
                status_code=200,
                headers=headers,
            )

        if grant_type == "refresh_token":
            rt = str(form_data.get("refresh_token") or "").strip()
            rec, new_rt = store.rotate_refresh_token(rt, client_id=client_id)
            if rec is None or not new_rt:
                return JSONResponse({"error": "invalid_grant", "error_description": "刷新令牌无效或已过期"}, status_code=400, headers=headers)
            uclaims = dict(rec.get("user_claims") or {})
            if _is_revoked_sso(cfg, {"name": uclaims.get("name"), "iat": rec.get("iat", 0)}):
                store.revoke_token(new_rt)
                return JSONResponse({"error": "invalid_grant", "error_description": "账号会话已撤销，请重新登录"}, status_code=400, headers=headers)
            scopes = list(rec.get("scopes") or cfg.scopes)
            access_token = _mint_access_jwt(cfg, uclaims, scopes, client_id, now=now)
            return JSONResponse(
                {
                    "access_token": access_token,
                    "token_type": "Bearer",
                    "expires_in": ACCESS_TOKEN_TTL,
                    "refresh_token": new_rt,
                    "scope": " ".join(scopes),
                },
                status_code=200,
                headers=headers,
            )

        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400, headers=headers)

    async def revoke_endpoint(request: Request) -> Response:
        headers = {**_cors_json_headers(methods="POST, OPTIONS"), "Cache-Control": "no-store"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        ct = (request.headers.get("content-type") or "").lower()
        if "application/json" in ct:
            try:
                raw_data = await request.json()
                form_data = raw_data if isinstance(raw_data, dict) else {}
            except Exception:  # noqa: BLE001
                form_data = {}
        else:
            form = await request.form()
            form_data = {k: str(v) for k, v in form.items()}
        tok = str(form_data.get("token") or "").strip()
        if tok:
            store.revoke_token(tok)
        return JSONResponse({}, status_code=200, headers=headers)

    server.custom_route("/.well-known/oauth-authorization-server", methods=["GET", "OPTIONS"])(as_metadata)
    server.custom_route("/.well-known/oauth-authorization-server/mcp", methods=["GET", "OPTIONS"])(as_metadata)
    server.custom_route("/.well-known/openid-configuration", methods=["GET", "OPTIONS"])(as_metadata)
    server.custom_route("/mcp/oauth/register", methods=["POST", "OPTIONS"])(register_client)
    server.custom_route("/mcp/oauth/authorize", methods=["GET", "POST"])(authorize)
    server.custom_route("/mcp/oauth/token", methods=["POST", "OPTIONS"])(token_endpoint)
    server.custom_route("/mcp/oauth/revoke", methods=["POST", "OPTIONS"])(revoke_endpoint)
    return store
