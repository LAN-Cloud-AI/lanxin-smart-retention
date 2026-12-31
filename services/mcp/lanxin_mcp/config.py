"""环境变量配置。所有敏感值与域名均通过环境变量注入，仓库内不含真实域名或密钥。"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
from urllib.parse import urlparse

from .revocation import load_revocation_file

DEFAULT_JWKS_URL = "http://127.0.0.1:8000/.well-known/jwks"
DEFAULT_ORG = "lanxin"
DEFAULT_ROLE_PREFIX = "lanxin-"
DEFAULT_JWKS_TTL = 3600.0
DEFAULT_SCOPES = ("openid", "profile", "offline_access", "mcp:read")
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_HUB_INTERNAL_URL = "http://127.0.0.1:9004"
DEFAULT_REPORT_INTERNAL_URL = "http://127.0.0.1:9013"
DEFAULT_CONTACTS_INTERNAL_URL = "http://127.0.0.1:9015"
DEFAULT_GROUPS_INTERNAL_URL = "http://127.0.0.1:9016"
DEFAULT_LANCLAW_INTERNAL_URL = "http://127.0.0.1:9017"
DEFAULT_CLEANER_INTERNAL_URL = "http://127.0.0.1:5001"
DEFAULT_DMS_INTERNAL_URL = "http://127.0.0.1:9003"


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value else default


def _csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _parse_float(raw: str, default: float) -> float:
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def _is_loopback_host(hostname: str | None) -> bool:
    return (hostname or "").lower() in _LOCAL_HOSTS


def _validate_public_url(
    name: str,
    value: str,
    *,
    allowed_paths: set[str] | None = None,
    allow_query: bool = False,
) -> None:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise ValueError(f"{name} 必须是合法的 URL")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{name} 必须是合法的 http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} 不允许包含用户信息")
    if parsed.fragment:
        raise ValueError(f"{name} 不允许包含 URL 片段")
    if parsed.query and not allow_query:
        raise ValueError(f"{name} 不允许包含查询参数")
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise ValueError(f"{name} 生产环境必须使用 HTTPS（仅回环地址允许 HTTP）")
    if allowed_paths is not None and parsed.path not in allowed_paths:
        raise ValueError(f"{name} 路径必须为 {'/'.join(sorted(allowed_paths))}")
    try:
        parsed.port  # noqa: B018 - 触发非法端口校验
    except ValueError as exc:
        raise ValueError(f"{name} 端口非法") from exc


def _validate_url(name: str, value: str) -> None:
    _validate_public_url(name, value, allow_query=True)


def _validate_origin_pattern(name: str, value: str) -> None:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        raise ValueError(f"{name} 必须是合法的 Origin")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{name} 必须是合法的 http(s) Origin")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} 不允许包含用户信息")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"{name} 只能是 scheme://host[:port] 形式")
    if parsed.netloc.endswith(":*"):
        host_part = parsed.netloc[:-2]
        if ":" in host_part and not host_part.startswith("["):
            raise ValueError(f"{name} 通配端口格式非法")
    else:
        try:
            parsed.port  # noqa: B018
        except ValueError as exc:
            raise ValueError(f"{name} 端口非法") from exc


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    resource_url: str
    issuer: str
    jwks_url: str = DEFAULT_JWKS_URL
    org: str = DEFAULT_ORG
    role_prefix: str = DEFAULT_ROLE_PREFIX
    allowed_hosts: list[str] = field(default_factory=list)
    revoke_file: str = ""
    role_overrides_file: str = ""
    policy_file: str = ""
    sso_secret: str = field(default="", repr=False)
    oauth_state_path: str = ""
    auth_lib_path: str = ""
    reportdb_path: str = ""
    stores_db_path: str = ""
    contacts_export_path: str = ""
    contacts_db_path: str = ""
    groups_export_path: str = ""
    groups_db_path: str = ""
    hub_db_path: str = ""
    lanclaw_db_path: str = ""
    cleaner_db_path: str = ""
    accident_data_dir: str = ""
    dms_data_dir: str = ""
    public_base_url: str = ""
    nss_data_dir: str = ""
    vip_data_dir: str = ""
    audit_log: str = ""
    jwks_ttl: float = DEFAULT_JWKS_TTL
    scopes: list[str] = field(default_factory=lambda: list(DEFAULT_SCOPES))
    required_scopes: list[str] = field(default_factory=list)
    require_revoke_file: bool = False
    allowed_origins: list[str] = field(default_factory=list)
    # 内部本机环回地址（超管写工具调用各系统已有鉴权写接口）
    hub_internal_url: str = DEFAULT_HUB_INTERNAL_URL
    report_internal_url: str = DEFAULT_REPORT_INTERNAL_URL
    contacts_internal_url: str = DEFAULT_CONTACTS_INTERNAL_URL
    groups_internal_url: str = DEFAULT_GROUPS_INTERNAL_URL
    lanclaw_internal_url: str = DEFAULT_LANCLAW_INTERNAL_URL
    cleaner_internal_url: str = DEFAULT_CLEANER_INTERNAL_URL
    dms_internal_url: str = DEFAULT_DMS_INTERNAL_URL
    # 内部服务令牌（不打印/不落日志）
    lanclaw_token: str = field(default="", repr=False)
    groups_token: str = field(default="", repr=False)
    contacts_token: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        _validate_public_url("LANXIN_MCP_RESOURCE_URL", self.resource_url, allowed_paths={"/mcp"})
        _validate_public_url("LANXIN_MCP_ISSUER", self.issuer)
        _validate_public_url("LANXIN_MCP_JWKS_URL", self.jwks_url, allow_query=True)
        if self.public_base_url:
            _validate_public_url("LANXIN_PUBLIC_BASE_URL", self.public_base_url)
        if not math.isfinite(float(self.jwks_ttl)) or float(self.jwks_ttl) <= 0:
            raise ValueError("LANXIN_MCP_JWKS_TTL 必须是有限正数")
        for origin in self.allowed_origins:
            _validate_origin_pattern("LANXIN_MCP_ALLOWED_ORIGINS", origin)

    def validate_runtime(self) -> None:
        """生产启动时校验撤销文件与审计日志配置（fail-closed）。"""
        if self.require_revoke_file and not (self.revoke_file or "").strip():
            raise ValueError("已要求撤销文件，但 LANXIN_AUTH_REVOKE_FILE 为空")
        revoke = (self.revoke_file or "").strip()
        if revoke:
            try:
                load_revocation_file(revoke)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"LANXIN_AUTH_REVOKE_FILE 配置无效: {type(exc).__name__}") from exc
        audit = (self.audit_log or "").strip()
        if audit:
            p = Path(audit).expanduser()
            if "\x00" in audit:
                raise ValueError("LANXIN_MCP_AUDIT_LOG 路径非法")
            try:
                if p.is_symlink():
                    raise ValueError("审计日志路径不能是符号链接")
                if p.exists() and not p.is_file():
                    raise ValueError("审计日志路径必须是常规文件")
                if p.parent.is_symlink():
                    raise ValueError("审计日志父路径不能是符号链接")
                if not p.parent.exists() or not p.parent.is_dir():
                    raise ValueError("审计日志父路径不存在或不是目录")
            except OSError as exc:
                raise ValueError(f"LANXIN_MCP_AUDIT_LOG 路径不可用: {type(exc).__name__}") from exc

    @property
    def effective_policy_file(self) -> str:
        explicit = (self.policy_file or "").strip()
        if explicit:
            return explicit
        ov = (self.role_overrides_file or "").strip()
        if ov:
            return str(Path(ov).expanduser().parent / "permissions-policy.json")
        return ""

    @property
    def resource_origin(self) -> str:
        parsed = urlparse(self.resource_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def resource_host(self) -> str:
        return urlparse(self.resource_url).netloc

    @property
    def segments_base_url(self) -> str:
        base = (self.public_base_url or self.resource_origin).strip().rstrip("/")
        return f"{base}/segments" if base else ""

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        """从环境变量构造配置。env 仅在单测中传入，生产使用 os.environ。"""
        if env is None:
            get = lambda name, default="": _env(name, default)  # noqa: E731
            get_csv = lambda name, default="": _csv(_env(name, default))  # noqa: E731
            get_float = lambda name, default: _parse_float(_env(name), default)  # noqa: E731
        else:
            def get(name: str, default: str = "") -> str:
                value = env.get(name)
                if value is None:
                    return default
                value = str(value).strip()
                return value if value else default

            def get_csv(name: str, default: str = "") -> list[str]:
                return _csv(get(name, default))

            def get_float(name: str, default: float) -> float:
                return _parse_float(get(name), default)

        resource_url = get("LANXIN_MCP_RESOURCE_URL")
        issuer = get("LANXIN_MCP_ISSUER")
        if not resource_url:
            raise ValueError("缺少必填环境变量 LANXIN_MCP_RESOURCE_URL")
        if not issuer:
            raise ValueError("缺少必填环境变量 LANXIN_MCP_ISSUER")
        _validate_public_url("LANXIN_MCP_RESOURCE_URL", resource_url, allowed_paths={"/mcp"})
        _validate_public_url("LANXIN_MCP_ISSUER", issuer)

        jwks_url = get("LANXIN_MCP_JWKS_URL", DEFAULT_JWKS_URL)
        _validate_public_url("LANXIN_MCP_JWKS_URL", jwks_url, allow_query=True)

        allowed_raw = get_csv("LANXIN_MCP_ALLOWED_HOSTS")
        if allowed_raw:
            allowed_hosts = allowed_raw
        else:
            parsed = urlparse(resource_url)
            defaults = ["127.0.0.1:*", "localhost:*"]
            if parsed.netloc:
                defaults.append(parsed.netloc)
            if parsed.hostname and parsed.hostname not in defaults:
                defaults.append(parsed.hostname)
            allowed_hosts = list(dict.fromkeys(h for h in defaults if h))

        scopes = get_csv("LANXIN_MCP_SCOPES") or list(DEFAULT_SCOPES)
        required_scopes = get_csv("LANXIN_MCP_REQUIRED_SCOPES")
        allowed_origins = get_csv("LANXIN_MCP_ALLOWED_ORIGINS")
        for origin in allowed_origins:
            _validate_origin_pattern("LANXIN_MCP_ALLOWED_ORIGINS", origin)
        require_revoke = _parse_bool(
            get("LANXIN_AUTH_REQUIRE_REVOKE_FILE") or get("LANXIN_MCP_REQUIRE_REVOKE_FILE")
        )
        role_overrides_file = get("LANXIN_AUTH_ROLE_OVERRIDES_FILE")
        policy_file = get("LANXIN_AUTH_POLICY_FILE")
        if not policy_file and role_overrides_file:
            policy_file = str(Path(role_overrides_file).expanduser().parent / "permissions-policy.json")

        cfg = cls(
            resource_url=resource_url,
            issuer=issuer,
            jwks_url=jwks_url,
            org=get("LANXIN_MCP_ORG", DEFAULT_ORG),
            role_prefix=get("LANXIN_MCP_ROLE_PREFIX", DEFAULT_ROLE_PREFIX),
            allowed_hosts=allowed_hosts,
            revoke_file=get("LANXIN_AUTH_REVOKE_FILE"),
            role_overrides_file=role_overrides_file,
            policy_file=policy_file,
            sso_secret=get("LANXIN_AUTH_SSO_SECRET"),
            oauth_state_path=get("LANXIN_MCP_OAUTH_STATE_PATH"),
            auth_lib_path=get("LANXIN_AUTH_LIB_PATH"),
            reportdb_path=get("LANXIN_REPORTDB_PATH"),
            stores_db_path=get("LANXIN_STORES_DB_PATH"),
            contacts_export_path=get("LANXIN_CONTACTS_EXPORT_PATH"),
            contacts_db_path=get("LANXIN_CONTACTS_DB_PATH"),
            groups_export_path=get("LANXIN_GROUPS_EXPORT_PATH"),
            groups_db_path=get("LANXIN_GROUPS_DB_PATH"),
            hub_db_path=get("LANXIN_HUB_DB"),
            lanclaw_db_path=get("LANXIN_LANCLAW_DB_PATH") or get("LANCLAW_DB"),
            cleaner_db_path=get("LANXIN_CLEANER_DB_PATH"),
            accident_data_dir=get("LANXIN_ACCIDENT_DATA_DIR"),
            dms_data_dir=get("LANXIN_DMS_DATA_DIR"),
            public_base_url=get("LANXIN_PUBLIC_BASE_URL"),
            nss_data_dir=get("LANXIN_NSS_DATA_DIR"),
            vip_data_dir=get("LANXIN_VIP_DATA_DIR"),
            audit_log=get("LANXIN_MCP_AUDIT_LOG"),
            jwks_ttl=get_float("LANXIN_MCP_JWKS_TTL", DEFAULT_JWKS_TTL),
            scopes=scopes,
            required_scopes=required_scopes,
            require_revoke_file=require_revoke,
            allowed_origins=allowed_origins,
            hub_internal_url=get("LANXIN_HUB_INTERNAL_URL", DEFAULT_HUB_INTERNAL_URL),
            report_internal_url=get("LANXIN_REPORT_INTERNAL_URL", DEFAULT_REPORT_INTERNAL_URL),
            contacts_internal_url=get("LANXIN_CONTACTS_INTERNAL_URL", DEFAULT_CONTACTS_INTERNAL_URL),
            groups_internal_url=get("LANXIN_GROUPS_INTERNAL_URL", DEFAULT_GROUPS_INTERNAL_URL),
            lanclaw_internal_url=get("LANXIN_LANCLAW_INTERNAL_URL", DEFAULT_LANCLAW_INTERNAL_URL),
            cleaner_internal_url=get("LANXIN_CLEANER_INTERNAL_URL", DEFAULT_CLEANER_INTERNAL_URL),
            dms_internal_url=get("LANXIN_DMS_INTERNAL_URL", DEFAULT_DMS_INTERNAL_URL),
            lanclaw_token=get("LANXIN_LANCLAW_TOKEN"),
            groups_token=get("LANXIN_GROUPS_TOKEN"),
            contacts_token=get("LANXIN_CONTACTS_TOKEN"),
        )
        cfg.validate_runtime()
        return cfg


def load_settings() -> Settings:
    return Settings.from_env()
