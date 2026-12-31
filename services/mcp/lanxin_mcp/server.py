"""MCP Server（工具/资源按角色过滤与审计）与 Starlette ASGI 应用。"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import ProtectedResourceMetadata
from mcp.server.auth.json_response import PydanticJSONResponse
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .audit import now_iso, summarize_args, summarize_error, write_audit
from .auth import CasdoorTokenVerifier, DualTokenVerifier
from .config import Settings, load_settings
from .datasources import reportdb as reportdb_ds
from .datasources import stores as stores_ds
from .docs_page import is_demo_tokens_enabled, mint_demo_token, render_docs_html
from .masking import mask_account
from .oauth_provider import register_oauth_routes
from .policy import (
    ROLES,
    TOOL_POLICIES,
    LanxinPrincipal,
    can_call_tool,
    principal_from_access_token,
)
from .tools import register_all_tools
from .tools.common import bind_principal, reset_principal

logger = logging.getLogger(__name__)

RESOURCE_URIS = ("lanxin://stores", "lanxin://reports/latest-summary")
_CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
_CORS_ALLOW_HEADERS = "Accept, Authorization, Content-Type, MCP-Protocol-Version, Mcp-Session-Id"
_CORS_EXPOSE_HEADERS = "WWW-Authenticate, MCP-Protocol-Version, Mcp-Session-Id"


def can_read_resource(principal: LanxinPrincipal | None, uri: str) -> bool:
    if principal is None:
        return False
    if uri == "lanxin://stores":
        return can_call_tool(principal, "list_stores")
    if uri == "lanxin://reports/latest-summary":
        return can_call_tool(principal, "report_summary")
    return False


def _extract_tool_payload(result: Any) -> dict[str, Any] | None:
    candidates: list[Any] = []
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        candidates.append(structured)
    elif isinstance(structured, str):
        try:
            candidates.append(json.loads(structured))
        except (ValueError, TypeError):
            pass
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            try:
                candidates.append(json.loads(text))
            except (ValueError, TypeError):
                pass
    for payload in candidates:
        if isinstance(payload, dict):
            if "ok" in payload:
                return payload
            inner = payload.get("result")
            if isinstance(inner, dict) and "ok" in inner:
                return inner
    return None


def _business_ok_from_result(result: Any) -> bool:
    if bool(getattr(result, "is_error", False)):
        return False
    payload = _extract_tool_payload(result)
    if isinstance(payload, dict) and "ok" in payload:
        return bool(payload.get("ok"))
    return True


def _result_error_text(result: Any) -> str:
    content = getattr(result, "content", None) or []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text:
            return text
    return "protocol_error"


def _resource_business_ok(result: Any) -> bool:
    items = result if isinstance(result, (list, tuple)) else []
    for item in items:
        content = getattr(item, "content", None)
        if isinstance(content, bytes):
            try:
                content = content.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if isinstance(content, str):
            try:
                payload = json.loads(content)
            except (ValueError, TypeError):
                continue
            if isinstance(payload, dict) and "ok" in payload:
                return bool(payload.get("ok"))
    return True


class LanxinMCPServer(MCPServer):
    """按当前 OAuth 用户裁剪工具/资源清单，并对工具调用做权限强制与审计。"""

    def __init__(self, cfg: Settings | None = None, *, token_verifier: TokenVerifier | None = None,
                 **kwargs: Any) -> None:
        self.cfg = cfg or load_settings()
        self.cfg.validate_runtime()
        kwargs.setdefault("name", "lanxin-mcp")
        kwargs.setdefault("version", "0.2.0")
        kwargs.setdefault(
            "instructions",
            "兰芯保客 MCP 服务：权限与当前用户在「兰芯智能保客」系统的实际权限实时同步；"
            "除超级管理员拥有全系统读写权限外，其余角色均为只读查询。",
        )
        if "auth" not in kwargs:
            effective_issuer = (
                self.cfg.resource_origin if (self.cfg.sso_secret or "").strip() else self.cfg.issuer
            )
            kwargs["auth"] = AuthSettings(
                issuer_url=effective_issuer,
                resource_server_url=self.cfg.resource_url,
                scopes_supported=list(self.cfg.scopes),
                required_scopes=list(self.cfg.required_scopes),
                validate_token_resource=False,
            )
        kwargs["token_verifier"] = token_verifier or DualTokenVerifier(self.cfg)
        super().__init__(**kwargs)
        register_all_tools(self, self.cfg)
        self._register_resources()

    def _principal(self) -> LanxinPrincipal | None:
        return principal_from_access_token(get_access_token(), cfg=self.cfg)

    @staticmethod
    def _audit_identity(principal: LanxinPrincipal | None) -> tuple[str, str]:
        actor = mask_account(principal.username if principal else "") or ""
        role = principal.global_role if principal else ""
        if role not in ROLES:
            role = ""
        return actor, role

    def _register_resources(self) -> None:
        cfg = self.cfg
        path_kwargs = {
            "contacts_export_path": cfg.contacts_export_path,
            "contacts_db_path": cfg.contacts_db_path,
            "reportdb_path": cfg.reportdb_path,
            "stores_db_path": cfg.stores_db_path,
            "vip_data_dir": cfg.vip_data_dir,
            "nss_data_dir": cfg.nss_data_dir,
        }

        @self.resource(
            "lanxin://stores",
            name="stores",
            title="门店清单汇总",
            description="门店清单汇总（按区域/省份统计，含门店基础信息；需 hub 或任一业务系统权限）。",
            mime_type="application/json",
        )
        async def stores_resource() -> str:
            data = await asyncio.to_thread(stores_ds.query_stores, **path_kwargs)
            items = data.get("items") or []
            by_region = Counter(item.get("region") or "未分区" for item in items)
            by_province = Counter(item.get("province") or "未知" for item in items)
            payload = {
                "ok": True,
                "source": data.get("source", "none"),
                "total": len(items),
                "active_only": True,
                "by_region": dict(sorted(by_region.items())),
                "by_province": dict(sorted(by_province.items())),
                "stores": [
                    {
                        "code": item.get("code", ""),
                        "name": item.get("name", ""),
                        "region": item.get("region", ""),
                        "province": item.get("province", ""),
                        "city": item.get("city", ""),
                        "district": item.get("district", ""),
                        "supervisor": item.get("supervisor", ""),
                    }
                    for item in items
                ],
            }
            return json.dumps(payload, ensure_ascii=False)

        @self.resource(
            "lanxin://reports/latest-summary",
            name="latest-summary",
            title="最新汇总报表",
            description="reportdb 最新快照的汇总报表（需 report 系统权限）。",
            mime_type="application/json",
        )
        async def latest_summary_resource() -> str:
            data = await asyncio.to_thread(
                reportdb_ds.get_report_summary,
                table_key="summary", date=None, region_mode="store", path=cfg.reportdb_path,
            )
            return json.dumps(data, ensure_ascii=False)

    async def list_tools(self):
        tools = await super().list_tools()
        principal = self._principal()
        return [tool for tool in tools if can_call_tool(principal, tool.name)]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None):
        principal = self._principal()
        actor, global_role = self._audit_identity(principal)
        registered = name in TOOL_POLICIES
        logged_tool = name if registered else "<unknown>"
        is_write_tool = bool(registered and TOOL_POLICIES[name].is_write)
        args_summary = summarize_args(arguments, tool_name=name if registered else None)
        start = time.perf_counter()

        async def audit(*, ok: bool, protocol_ok: bool, business_ok: bool,
                        error_code: str = "", error_text: str = "") -> None:
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            entry: dict[str, Any] = {
                "ts": now_iso(),
                "kind": "tool",
                "actor": actor,
                "global_role": global_role,
                "tool": logged_tool,
                "is_write": is_write_tool,
                "args": args_summary,
                "duration_ms": duration_ms,
                "protocol_ok": bool(protocol_ok),
                "business_ok": bool(business_ok),
                "ok": bool(ok),
            }
            if error_code:
                entry["error_code"] = error_code
            if error_text:
                entry["error"] = summarize_error(error_text)
            await write_audit(self.cfg.audit_log, entry)

        if not can_call_tool(principal, name):
            message = f"无权调用该工具：{name}"
            await audit(
                ok=False, protocol_ok=False, business_ok=False,
                error_code="forbidden_tool",
                error_text=message if registered else "无权调用该工具",
            )
            raise ToolError(message)

        token = bind_principal(principal)
        try:
            try:
                result = await super().call_tool(name, arguments, context)
            except ToolError as exc:
                await audit(
                    ok=False, protocol_ok=False, business_ok=False,
                    error_code="tool_error", error_text=str(exc),
                )
                raise
            except Exception as exc:  # noqa: BLE001
                await audit(
                    ok=False, protocol_ok=False, business_ok=False,
                    error_code="internal_error", error_text=f"{type(exc).__name__}: {exc}",
                )
                raise
        finally:
            reset_principal(token)

        protocol_ok = not bool(getattr(result, "is_error", False))
        business_ok = _business_ok_from_result(result) if protocol_ok else False
        ok = protocol_ok and business_ok
        if ok:
            error_code = ""
            error_text = ""
        elif not protocol_ok:
            error_code = "protocol_error"
            error_text = _result_error_text(result)
        else:
            error_code = "business_error"
            error_text = "business_error"
        await audit(
            ok=ok, protocol_ok=protocol_ok, business_ok=business_ok,
            error_code=error_code, error_text=error_text,
        )
        return result

    async def list_resources(self):
        resources = await super().list_resources()
        principal = self._principal()
        return [res for res in resources if can_read_resource(principal, str(res.uri))]

    async def read_resource(self, uri: Any, context: Any = None):
        principal = self._principal()
        actor, global_role = self._audit_identity(principal)
        uri_text = str(uri)
        logged_uri = uri_text if uri_text in RESOURCE_URIS else "<unknown>"
        start = time.perf_counter()

        async def audit(*, ok: bool, protocol_ok: bool, business_ok: bool,
                        error_code: str = "", error_text: str = "") -> None:
            duration_ms = round((time.perf_counter() - start) * 1000, 1)
            entry: dict[str, Any] = {
                "ts": now_iso(),
                "kind": "resource",
                "actor": actor,
                "global_role": global_role,
                "resource": logged_uri,
                "uri": logged_uri,
                "duration_ms": duration_ms,
                "protocol_ok": bool(protocol_ok),
                "business_ok": bool(business_ok),
                "ok": bool(ok),
            }
            if error_code:
                entry["error_code"] = error_code
            if error_text:
                entry["error"] = summarize_error(error_text)
            await write_audit(self.cfg.audit_log, entry)

        if not can_read_resource(principal, uri_text):
            message = f"无权读取该资源：{uri}"
            await audit(
                ok=False, protocol_ok=False, business_ok=False,
                error_code="forbidden_resource",
                error_text=message if logged_uri != "<unknown>" else "无权读取该资源",
            )
            raise ResourceError(message)

        try:
            result = await super().read_resource(uri, context)
        except ResourceError as exc:
            await audit(
                ok=False, protocol_ok=False, business_ok=False,
                error_code="resource_error", error_text=str(exc),
            )
            raise
        except Exception as exc:  # noqa: BLE001
            await audit(
                ok=False, protocol_ok=False, business_ok=False,
                error_code="internal_error", error_text=f"{type(exc).__name__}: {exc}",
            )
            raise
        business_ok = _resource_business_ok(result)
        await audit(ok=business_ok, protocol_ok=True, business_ok=business_ok,
                    error_code="" if business_ok else "business_error",
                    error_text="" if business_ok else "business_error")
        return result


def _allowed_origins(cfg: Settings) -> list[str]:
    explicit = list(getattr(cfg, "allowed_origins", []) or [])
    if explicit:
        origins = [*explicit, cfg.resource_origin]
        return list(dict.fromkeys(origins))
    origins = [cfg.resource_origin]
    parsed = urlparse(cfg.resource_url)
    if (parsed.hostname or "") in ("127.0.0.1", "localhost", "::1"):
        origins.extend(["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"])
    return list(dict.fromkeys(origins))


def _cors_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, MCP-Protocol-Version",
        "Access-Control-Max-Age": "600",
    }


def _is_allowed(value: str, allowlist: list[str]) -> bool:
    value_lower = value.lower()
    entries = {entry.lower() for entry in allowlist}
    if value_lower in entries:
        return True
    base, colon, port = value_lower.rpartition(":")
    return bool(colon and port.isascii() and port.isdigit() and f"{base}:*" in entries)


class McpCorsMiddleware:
    """为 /mcp 提供显式 Origin 白名单 CORS 与预检处理，保留内层 Host/Origin 校验。"""

    def __init__(self, app: Any, *, allowed_origins: list[str], allowed_hosts: list[str]) -> None:
        self.app = app
        self.allowed_origins = list(allowed_origins)
        self.allowed_hosts = list(allowed_hosts)

    @staticmethod
    async def _plain(send: Any, status: int, body: str = "") -> None:
        raw = body.encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(raw)).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": raw})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") != "/mcp":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        hosts = headers.getlist("host")
        if scope.get("method") == "OPTIONS" and origin and headers.get("access-control-request-method"):
            if len(hosts) != 1 or not _is_allowed(hosts[0], self.allowed_hosts):
                await self._plain(send, 421, "Invalid Host header")
                return
            if not _is_allowed(origin, self.allowed_origins):
                await self._plain(send, 403, "Disallowed CORS origin")
                return
            requested_method = headers.get("access-control-request-method", "").upper()
            if requested_method not in ("GET", "POST", "DELETE", "OPTIONS"):
                await self._plain(send, 400, "Disallowed CORS method")
                return
            response_headers = [
                (b"access-control-allow-origin", origin.encode("latin-1")),
                (b"access-control-allow-methods", _CORS_ALLOW_METHODS.encode()),
                (b"access-control-allow-headers", _CORS_ALLOW_HEADERS.encode()),
                (b"access-control-expose-headers", _CORS_EXPOSE_HEADERS.encode()),
                (b"access-control-max-age", b"600"),
                (b"vary", b"Origin, Access-Control-Request-Method, Access-Control-Request-Headers"),
                (b"content-length", b"0"),
            ]
            await send({"type": "http.response.start", "status": 204, "headers": response_headers})
            await send({"type": "http.response.body", "body": b""})
            return
        if origin and _is_allowed(origin, self.allowed_origins):
            async def send_with_cors(message: dict[str, Any]) -> None:
                if message.get("type") == "http.response.start":
                    response_headers = list(message.get("headers", []))
                    response_headers.extend([
                        (b"access-control-allow-origin", origin.encode("latin-1")),
                        (b"access-control-expose-headers", _CORS_EXPOSE_HEADERS.encode()),
                        (b"vary", b"Origin"),
                    ])
                    message = {**message, "headers": response_headers}
                await send(message)

            await self.app(scope, receive, send_with_cors)
            return
        await self.app(scope, receive, send)


def create_app(cfg: Settings | None = None, *, token_verifier: TokenVerifier | None = None) -> Starlette:
    """创建 Starlette ASGI 应用：/mcp + RFC 9728 PRM（含根路径别名）+ /healthz。"""
    cfg = cfg or load_settings()
    cfg.validate_runtime()
    server = LanxinMCPServer(cfg, token_verifier=token_verifier)

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(cfg.allowed_hosts),
        allowed_origins=_allowed_origins(cfg),
    )

    auth = server.settings.auth
    metadata = ProtectedResourceMetadata(
        resource=auth.resource_server_url if auth and auth.resource_server_url else AnyHttpUrl(cfg.resource_url),
        authorization_servers=[auth.issuer_url] if auth else [AnyHttpUrl(cfg.issuer)],
        scopes_supported=list(cfg.scopes),
    )

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True, "service": "lanxin-mcp"})

    async def index_redirect(request: Request) -> Response:
        return RedirectResponse(url="/docs", status_code=302)

    async def docs_view(request: Request) -> Response:
        return HTMLResponse(render_docs_html(cfg))

    async def demo_token_view(request: Request) -> Response:
        if not is_demo_tokens_enabled():
            return JSONResponse({"error": "demo_tokens_disabled"}, status_code=403)
        role_key = request.query_params.get("role") or request.cookies.get("lx_demo_role") or "admin"
        try:
            data = mint_demo_token(cfg, role_key)
            return JSONResponse(data)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def ds_brand_file(request: Request) -> Response:
        from pathlib import Path
        name = request.path_params.get("name", "")
        if not name or "/" in name or ".." in name:
            return Response(status_code=404)
        fp = Path(__file__).resolve().parent / "ds" / "brand" / name
        if not fp.is_file():
            return Response(status_code=404)
        return FileResponse(fp)

    async def prm_alias(request: Request) -> Response:
        headers = {**_cors_headers(), "Cache-Control": "public, max-age=3600"}
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        return PydanticJSONResponse(content=metadata, headers=headers)

    server.custom_route("/", methods=["GET"])(index_redirect)
    server.custom_route("/docs", methods=["GET"])(docs_view)
    server.custom_route("/docs/healthz", methods=["GET"])(healthz)
    server.custom_route("/demo/token", methods=["GET"])(demo_token_view)
    server.custom_route("/ds/brand/{name}", methods=["GET"])(ds_brand_file)
    server.custom_route("/healthz", methods=["GET"])(healthz)
    server.custom_route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"])(prm_alias)
    if (cfg.sso_secret or "").strip():
        register_oauth_routes(server, cfg)

    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=transport_security,
    )
    return McpCorsMiddleware(
        app,
        allowed_origins=_allowed_origins(cfg),
        allowed_hosts=list(cfg.allowed_hosts),
    )


def main() -> None:  # pragma: no cover - 本地运行入口
    import uvicorn

    cfg = load_settings()
    app = create_app(cfg)
    uvicorn.run(app, host="127.0.0.1", port=9014)


if __name__ == "__main__":  # pragma: no cover
    main()
