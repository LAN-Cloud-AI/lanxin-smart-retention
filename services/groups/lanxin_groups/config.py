"""配置读取与路径管理。"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DS_DIR = PROJECT_ROOT / "ds"

load_dotenv(PROJECT_ROOT / ".env")

BEIJING_TZ = timezone(timedelta(hours=8))

STANDARD_REGIONS = (
    "华北区",
    "华东区",
    "华南区",
    "华中区",
    "西南区",
    "西北区",
)

REGION_SLUGS = {
    "华北区": "region-huabei",
    "华东区": "region-huadong",
    "华南区": "region-huanan",
    "华中区": "region-huazhong",
    "西南区": "region-xinan",
    "西北区": "region-xibei",
}

STORE_FUNC_SLUGS = {
    "用户中心": "func-user-center",
    "交付服务中心": "func-delivery-center",
    "服务中心": "func-service-center",
    "授权服务中心": "func-authorized-service",
    "体验中心": "func-experience-center",
    "综合服务中心": "func-integrated-service",
    "综合中心": "func-integrated-center",
    "维修中心": "func-repair-center",
    "城市展厅": "func-city-showroom",
}

_REGION_ALIASES = {
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中一区": "华中区",
    "华中二区": "华中区",
    "华中": "华中区",
    "华北": "华北区",
    "华东": "华东区",
    "华南": "华南区",
    "西南": "西南区",
    "西北": "西北区",
    "武汉特区": "华中区",
    "华中战区": "华中区",
    "华北战区": "华北区",
    "华东战区": "华东区",
    "华南战区": "华南区",
    "西南战区": "西南区",
    "西北战区": "西北区",
    "东北战区": "华北区",
}


def normalize_region(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text in STANDARD_REGIONS:
        return text
    return _REGION_ALIASES.get(text, text)


def now_beijing() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def db_path(override: str | Path | None = None) -> Path:
    raw = str(override) if override is not None else os.getenv("GROUPS_DB", "").strip()
    if raw:
        return Path(raw).expanduser()
    return PROJECT_ROOT / "data" / "store_groups.sqlite3"


def notify_rules_path(db_override: str | Path | None = None) -> Path:
    raw = os.getenv("GROUPS_NOTIFY_RULES_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return db_path(db_override).resolve().parent / "lanclaw_notify_rules.json"


def export_path(override: str | Path | None = None) -> Path:
    raw = str(override) if override is not None else (
        os.getenv("GROUPS_EXPORT_PATH") or os.getenv("LANXIN_GROUPS_EXPORT_PATH") or ""
    ).strip()
    if raw:
        return Path(raw).expanduser()
    return PROJECT_ROOT / "data" / "store_groups.json"


def contacts_export_path() -> Path | None:
    env_raw = os.getenv("LANXIN_CONTACTS_EXPORT_PATH")
    if env_raw is not None and env_raw.strip():
        p = Path(env_raw.strip()).expanduser()
        return p if p.is_file() else None
    for raw in (
        "/var/lib/lanxin-retention/data/contacts/store_directory.json",
        str(PROJECT_ROOT.parent / "lanxin-contacts" / "data" / "store_directory.json"),
    ):
        if Path(raw).expanduser().is_file():
            return Path(raw).expanduser()
    return None


def contacts_db_path() -> Path | None:
    env_raw = os.getenv("LANXIN_CONTACTS_DB_PATH")
    if env_raw is not None and env_raw.strip():
        p = Path(env_raw.strip()).expanduser()
        return p if p.is_file() else None
    for raw in (
        "/var/lib/lanxin-retention/data/contacts/contacts.sqlite3",
        str(PROJECT_ROOT.parent / "lanxin-contacts" / "data" / "contacts.sqlite3"),
    ):
        if Path(raw).expanduser().is_file():
            return Path(raw).expanduser()
    return None


def contacts_url() -> str:
    return os.getenv("LANXIN_CONTACTS_URL", "").strip().rstrip("/")


def public_base_url() -> str:
    return (os.getenv("LANXIN_PUBLIC_BASE_URL") or "https://portal.example.invalid").strip().rstrip("/")


def source_db_paths() -> dict[str, Path | None]:
    def pick(env_key: str, *fallbacks: str) -> Path | None:
        raw = os.getenv(env_key, "").strip()
        candidates = ([raw] if raw else []) + list(fallbacks)
        for item in candidates:
            if item and Path(item).expanduser().is_file():
                return Path(item).expanduser()
        return None

    return {
        "timeout": pick(
            "LANXIN_TIMEOUT_DB_PATH",
            "/home/ubuntu/lanxin-prod/store-timeout-cleaner/timeout.db",
            str(PROJECT_ROOT.parent / "lanxin-Mid-platform- digitalization" / "store-timeout-cleaner" / "timeout.db"),
        ),
        "stores": pick(
            "LANXIN_STORES_DB_PATH",
            "/var/lib/lanxin-retention/data/stores/stores.sqlite3",
        ),
        "ykyd": pick(
            "LANXIN_YKYD_DB_PATH",
            "/var/lib/lanxin-retention/data/ykyd/ykyd.sqlite3",
        ),
        "reportdb": pick(
            "LANXIN_REPORTDB_PATH",
            "/var/lib/lanxin-retention/data/reportdb/reportdb.sqlite3",
        ),
        "scrm_cache": pick(
            "LANXIN_SCRM_CACHE_DB_PATH",
            "/var/lib/lanxin-retention/data/scrm_cache.sqlite3",
        ),
    }


def dms_hub_dir() -> Path | None:
    """定位 DMS 数据同步控制台共享中台目录（显式配置 LANXIN_DMS_DATA_DIR 时严格按配置路径解析）。"""
    raw = os.getenv("LANXIN_DMS_DATA_DIR", "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_dir() else None
    for cand in (
        Path("/var/lib/lanxin-retention/data/dms-hub"),
        PROJECT_ROOT.parent / "lanxin_dms_sync" / "data" / "dms_hub",
        PROJECT_ROOT.parent / "lanxin-Mid-platform- digitalization" / "报表项目" / "data" / "dms_hub",
    ):
        if cand.is_dir():
            return cand
    return None


def nss_data_dir() -> Path | None:
    """定位 NSS 问卷提醒数据目录（用于平滑迁移既有交付车辆与自定义分群，显式配置 LANXIN_NSS_DATA_DIR 时严格按配置解析）。"""
    raw = os.getenv("LANXIN_NSS_DATA_DIR")
    if raw is not None and raw.strip():
        p = Path(raw.strip()).expanduser()
        return p if p.is_dir() else None
    for cand in (
        Path("/home/ubuntu/lanxin-prod/NSS_Questionnaire_Reminder/data"),
        Path("/var/lib/lanxin-retention/data/nss"),
        PROJECT_ROOT.parent / "NSS_Questionnaire_Reminder" / "data",
    ):
        if cand.is_dir():
            return cand
    return None


def _fetch_dms_dataset_xlsx(
    import_dir: Path,
    dataset_keys: tuple[str, ...],
    local_filename: str,
) -> Path | None:
    """当本地未挂载共享目录但配置了 LANXIN_DMS_URL 时，从 DMS 数据同步控制台下载指定数据集工作簿。"""
    hub_url = os.getenv("LANXIN_DMS_URL", "").strip().rstrip("/")
    if not hub_url:
        return None
    import urllib.request

    headers: dict[str, str] = {}
    tok = os.getenv("LANXIN_DMS_TOKEN", "").strip()
    if tok:
        headers["X-Lanxin-Token"] = tok
        headers["Authorization"] = f"Bearer {tok}"

    for key in dataset_keys:
        clean_key = str(key or "").strip()
        if not clean_key:
            continue
        try:
            req = urllib.request.Request(
                f"{hub_url}/api/v1/datasets/{clean_key}/xlsx",
                headers=headers,
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=25.0) as resp:
                content = resp.read()
            if len(content) < 4 or content[:2] != b"PK":
                continue
            import_dir.mkdir(parents=True, exist_ok=True)
            dst = import_dir / local_filename
            tmp = import_dir / f".{local_filename}.{os.getpid()}.tmp"
            tmp.write_bytes(content)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dst)
            return dst
        except Exception:
            continue
    return None


def _fetch_relations_xlsx_from_hub_http(import_dir: Path) -> Path | None:
    """当本地未挂载共享目录但配置了 LANXIN_DMS_URL 时，从 DMS 数据同步控制台下载最新客户车辆关系工作簿。"""
    return _fetch_dms_dataset_xlsx(
        import_dir,
        ("customer_vehicle_relations", "owner_customer_vehicles"),
        "customer_vehicle_relations_hub.xlsx",
    )


def owner_csv_paths(*, force_http: bool = False) -> dict[str, Path | None]:
    """查找车主档案三表（车辆档案 / 客户信息 / 客户车辆关系）及历史 CSV 导入文件。

    优先合并 DMS 数据中台目录与本地导入目录中修改时间最新的工作簿；
    若未挂载共享目录且配置了 LANXIN_DMS_URL，自动通过 HTTP 拉取最新三表工作簿。
    """
    import_dir = Path(
        os.getenv("GROUPS_IMPORTS_DIR", "").strip()
        or "/var/lib/lanxin-retention/data/store-groups/imports"
    ).expanduser()
    hub_dir = dms_hub_dir()

    def find_one(
        env_key: str,
        patterns: tuple[str, ...],
        *,
        extra_dirs: tuple[Path | None, ...] = (),
        skip_hub_cache: bool = False,
    ) -> Path | None:
        raw = os.getenv(env_key, "").strip()
        if raw:
            p = Path(raw).expanduser()
            if p.is_file():
                return p
        matches: list[Path] = []
        seen: set[str] = set()
        for base in (*extra_dirs, import_dir, PROJECT_ROOT / "data" / "imports"):
            if base is None or not base.is_dir():
                continue
            for pat in patterns:
                for cand in base.glob(pat):
                    if cand.is_file() and not cand.name.startswith((".", "~$")):
                        if skip_hub_cache and cand.name.endswith("_hub.xlsx"):
                            continue
                        key = str(cand.resolve())
                        if key not in seen:
                            seen.add(key)
                            matches.append(cand)
        if matches:
            # 优先取修改时间最新的导出文件
            matches.sort(key=lambda x: x.stat().st_mtime, reverse=True)
            return matches[0]
        return None

    vf_xlsx = find_one(
        "LANXIN_VEHICLE_FILES_XLSX",
        (
            "owner_vehicle_files_latest.xlsx",
            "owner_vehicle_files_hub.xlsx",
            "vehicle_files_latest.xlsx",
            "车辆档案*.xlsx",
            "*车辆档案*.xlsx",
        ),
        extra_dirs=(hub_dir,),
        skip_hub_cache=force_http,
    )
    if vf_xlsx is None:
        vf_xlsx = _fetch_dms_dataset_xlsx(
            import_dir,
            ("owner_vehicle_files", "vehicle_files"),
            "owner_vehicle_files_hub.xlsx",
        )

    ci_xlsx = find_one(
        "LANXIN_CUSTOMER_INFO_XLSX",
        (
            "owner_customer_info_latest.xlsx",
            "owner_customer_info_hub.xlsx",
            "customer_info_latest.xlsx",
            "客户信息*.xlsx",
            "客户档案*.xlsx",
            "*客户信息*.xlsx",
        ),
        extra_dirs=(hub_dir,),
        skip_hub_cache=force_http,
    )
    if ci_xlsx is None:
        ci_xlsx = _fetch_dms_dataset_xlsx(
            import_dir,
            ("owner_customer_info", "customer_info"),
            "owner_customer_info_hub.xlsx",
        )

    rel_xlsx = find_one(
        "LANXIN_CUSTOMER_VEHICLE_XLSX",
        (
            "owner_customer_vehicles_latest.xlsx",
            "customer_vehicle_relations_latest.xlsx",
            "customer_vehicle_relations_hub.xlsx",
            "客户车辆关系*.xlsx",
            "*车辆关系*.xlsx",
            "customer_vehicles*.xlsx",
        ),
        extra_dirs=(hub_dir,),
        skip_hub_cache=force_http,
    )
    if rel_xlsx is None:
        rel_xlsx = _fetch_relations_xlsx_from_hub_http(import_dir)

    return {
        "vehicle_files_xlsx": vf_xlsx,
        "customer_info_xlsx": ci_xlsx,
        "relations_xlsx": rel_xlsx,
        "vehicles_csv": find_one(
            "LANXIN_OWNER_VEHICLES_CSV",
            ("全量车主群体-已交车*.csv", "*已交车*.csv", "owner_vehicles*.csv"),
        ),
        "users_csv": find_one(
            "LANXIN_OWNER_USERS_CSV",
            ("云驰全量车主-用户群体*.csv", "*用户群体*.csv", "owner_users*.csv"),
        ),
    }
