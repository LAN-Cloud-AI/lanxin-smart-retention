"""LanClaw 飞书 WebSocket 长连接事件/回调守护进程（`python -m lanclaw.ws_runner`）。

与 HTTP 回调（`POST /feishu/callback`）完全共用 `lanclaw.feishu_callback` 中的
`build_url_preview` 与 `handle_bot_menu_event`，支持在飞书开发者后台一键启用「使用长连接接收事件/回调」
而无需额外配置回调 URL 或公网验证 Token。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from dotenv import load_dotenv

from . import config, db, feishu_callback
from .feishu_provider import FeishuProvider

load_dotenv(config.PROJECT_ROOT / ".env")

logger = logging.getLogger("lanclaw.ws_runner")


def _extract_preview_url(event_obj: Any) -> str:
    ev = getattr(event_obj, "event", event_obj)
    ctx = getattr(ev, "context", None)
    if ctx is not None:
        u = getattr(ctx, "url", "")
        if u:
            return str(u).strip()
    if isinstance(ev, dict):
        c = ev.get("context") if isinstance(ev.get("context"), dict) else {}
        return str(c.get("url") or ev.get("url") or "").strip()
    return str(getattr(ev, "url", "") or "").strip()


def _extract_bot_menu_fields(event_obj: Any) -> tuple[str, str]:
    ev = getattr(event_obj, "event", event_obj)
    if isinstance(ev, dict):
        event_key = str(ev.get("event_key") or "").strip()
        op = ev.get("operator") if isinstance(ev.get("operator"), dict) else {}
        op_id = op.get("operator_id") if isinstance(op.get("operator_id"), dict) else {}
        open_id = str(op_id.get("open_id") or ev.get("open_id") or "").strip()
        return event_key, open_id
    event_key = str(getattr(ev, "event_key", "") or "").strip()
    op = getattr(ev, "operator", None)
    op_id = getattr(op, "operator_id", None) if op is not None else None
    open_id = str(getattr(op_id, "open_id", "") or getattr(ev, "open_id", "") or "").strip()
    return event_key, open_id


def _to_url_preview_response(preview_dict: dict[str, Any], lark_mod: Any | None = None) -> Any:
    """将 `build_url_preview` 字典转换为 `P2URLPreviewGetResponse`（兼容不同版本 `lark-oapi`）。"""
    try:
        from lark_oapi.event.callback.model.p2_url_preview_get import P2URLPreviewGetResponse

        if lark_mod is not None and hasattr(lark_mod, "JSON") and hasattr(lark_mod.JSON, "unmarshal"):
            return lark_mod.JSON.unmarshal(json.dumps(preview_dict, ensure_ascii=False), P2URLPreviewGetResponse)
        return P2URLPreviewGetResponse(preview_dict)
    except Exception:  # noqa: BLE001
        return preview_dict


def build_ws_event_handler(
    *,
    lark_mod: Any | None = None,
    provider: FeishuProvider | None = None,
    db_file: str = "",
    hub_db_path: str = "",
    encrypt_key: str | None = None,
    verification_token: str | None = None,
) -> Any:
    """构造 `lark_oapi.EventDispatcherHandler`，注册 `url.preview.get` 与 `application.bot.menu_v6`。"""
    if lark_mod is None:
        try:
            import lark_oapi as lark_mod  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("未安装 lark-oapi，请先在 LanClaw 虚拟环境执行: pip install lark-oapi") from exc

    prov = provider or FeishuProvider()
    eff_ekey = config.feishu_encrypt_key() if encrypt_key is None else str(encrypt_key).strip()
    eff_vtok = config.feishu_verification_token() if verification_token is None else str(verification_token).strip()

    def _on_url_preview(data: Any) -> Any:
        url = _extract_preview_url(data)
        icon_key = ""
        conn = None
        try:
            conn = db.connect(db_file or None)
            icon_key = prov.ensure_brand_icon_key(conn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ws_runner icon lookup failed: %s", exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        preview = feishu_callback.build_url_preview(
            url,
            hub_db_path=hub_db_path,
            icon_image_key=icon_key,
        )
        return _to_url_preview_response(preview, lark_mod)

    def _on_bot_menu(data: Any) -> None:
        event_key, open_id = _extract_bot_menu_fields(data)
        feishu_callback.handle_bot_menu_event(event_key, open_id, provider=prov)

    builder = lark_mod.EventDispatcherHandler.builder(eff_ekey, eff_vtok)
    if hasattr(builder, "register_p2_url_preview_get"):
        builder = builder.register_p2_url_preview_get(_on_url_preview)
    if hasattr(builder, "register_p2_application_bot_menu_v6"):
        builder = builder.register_p2_application_bot_menu_v6(_on_bot_menu)
    return builder.build()


def run_ws_client(
    *,
    db_file: str = "",
    hub_db_path: str = "",
    log_level: str = "INFO",
) -> None:
    try:
        import lark_oapi as lark  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("未安装 lark-oapi，请先执行: pip install lark-oapi") from exc

    app_id, app_secret = config.feishu_credentials()
    if not app_id or not app_secret:
        raise RuntimeError("未配置 LANCLAW_FEISHU_APP_ID / LANCLAW_FEISHU_APP_SECRET，无法启动飞书长连接")

    prov = FeishuProvider(app_id, app_secret)
    # 预热云驰蓝标 image_key（不阻断启动）
    conn = db.connect(db_file or None)
    try:
        prov.ensure_brand_icon_key(conn)
    finally:
        conn.close()

    handler = build_ws_event_handler(
        lark_mod=lark,
        provider=prov,
        db_file=db_file,
        hub_db_path=hub_db_path,
    )
    lvl = getattr(lark.LogLevel, str(log_level or "INFO").upper(), lark.LogLevel.INFO)
    cli = lark.ws.Client(
        app_id,
        app_secret,
        event_handler=handler,
        log_level=lvl,
    )
    logger.info("Starting LanClaw Feishu WebSocket long-connection runner...")
    cli.start()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LanClaw 飞书 WebSocket 长连接事件/回调守护进程")
    parser.add_argument("--db", default="", help="可选覆盖 LanClaw SQLite 路径")
    parser.add_argument("--hub-db", default="", help="可选覆盖 Hub SQLite 路径（用于公开公告链接预览）")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    try:
        run_ws_client(db_file=args.db, hub_db_path=args.hub_db, log_level=args.log_level)
    except RuntimeError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
