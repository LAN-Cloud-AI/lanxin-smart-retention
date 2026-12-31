"""LanClaw 云爪通知中心 Flask Web 服务与全系统统一通知 REST API（默认监听 127.0.0.1:9017）。"""

from __future__ import annotations

import argparse
import hmac
import importlib.util
import os
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
)

from lanxin_auth.core import GATEWAY_HOST
from lanxin_auth.lanclaw import ROLE_LABELS, SYSTEM_CATALOG, get_system_spec, normalize_system_id
from lanxin_auth.policy import policy_file_exists
from lanxin_auth.privacy import mask_sensitive_text

from . import backfill, config, db, directory, feishu_callback, feishu_provider, service

load_dotenv(config.PROJECT_ROOT / ".env")

ROLE_DISPLAY = {
    "admin": "超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}


def _load_linebreak_filter():
    path = config.DS_DIR / "linebreak.py"
    if not path.exists():
        return lambda value: value
    spec = importlib.util.spec_from_file_location("lanclaw_ds_linebreak", path)
    if spec is None or spec.loader is None:
        return lambda value: value
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.nobreak_tail


_nobreak_tail = _load_linebreak_filter()


def _init_auth(app: Flask, auth_overrides: dict[str, Any] | None = None):
    mode = (
        os.environ.get("LANXIN_AUTH_LANCLAW")
        or os.environ.get("LANXIN_AUTH")
        or "off"
    ).strip().lower()
    if mode not in ("on", "audit", "off", "demo"):
        raise RuntimeError(f"LANXIN_AUTH_LANCLAW 模式非法：{mode!r}")

    overrides: dict[str, Any] = {
        "default_mode": "off",
        "read_role": "user",
        "write_role": "admin",
        "user_get_paths": ["/*"],
        "public_paths": [
            "/feishu/callback",
            "/api/v1/auth/*",
            "/api/v1/notify/*",
            "/api/v1/recipients/directory",
            "/api/v1/systems/*/rules",
            "/api/v1/configs",
            "/api/v1/configs/*",
            "/api/v1/audit",
            "/api/v1/logs",
            "/api/v1/stats",
        ],
        "public_get_paths": ["/healthz", "/ds/*", "/favicon.ico"],
        "userbar": True,
    }
    if auth_overrides:
        overrides.update(auth_overrides)
    from lanxin_auth.flask_adapter import init_app as lanxin_init_app

    return lanxin_init_app(app, "lanclaw", **overrides)


def create_app(
    db_file: str | Path | None = None,
    *,
    provider: feishu_provider.FeishuProvider | None = None,
    auth_overrides: dict[str, Any] | None = None,
) -> Flask:
    app = Flask(__name__, template_folder=str(Path(__file__).resolve().parent / "templates"))
    app.config["LANCLAW_DB"] = str(db_file) if db_file is not None else ""
    if provider is None:
        sandbox_flag = (os.environ.get("LANCLAW_SANDBOX") or "").strip().lower() in ("1", "true", "yes", "on")
        real_prov = feishu_provider.FeishuProvider()
        provider = feishu_provider.SandboxFeishuProvider() if (sandbox_flag or not real_prov.is_configured) else real_prov
    app.config["LANCLAW_PROVIDER"] = provider

    ds_cache: dict[str, str] = {}

    def _ds(name: str) -> str:
        if name not in ds_cache:
            ds_cache[name] = (config.DS_DIR / name).read_text(encoding="utf-8")
        return ds_cache[name]

    app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
    app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
    app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
    app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")
    app.jinja_env.filters["nobreak_tail"] = _nobreak_tail

    _init_auth(app, auth_overrides)

    # 首次启动时确保 8 个业务系统默认规则快照已登记，并自动同步人员目录与历史姓名回填
    init_conn = db.connect(app.config["LANCLAW_DB"] or None)
    try:
        backfill.sync_all_default_system_rules(init_conn)
        try:
            directory.sync_directory_and_backfill(init_conn)
        except Exception:  # noqa: BLE001
            pass
    finally:
        init_conn.close()

    def get_conn():
        conn = getattr(g, "_lanclaw_conn", None)
        if conn is None:
            conn = db.connect(app.config["LANCLAW_DB"] or None)
            g._lanclaw_conn = conn
        return conn

    @app.teardown_appcontext
    def _close_conn(_exc):
        conn = getattr(g, "_lanclaw_conn", None)
        if conn is not None:
            conn.close()

    def current_actor() -> tuple[str, str, str]:
        sess = getattr(g, "lanxin_session", None)
        if sess is not None and getattr(sess, "via", "") != "auth-off":
            nm = str(getattr(sess, "name", "") or "user")
            dn = str(getattr(sess, "display", "") or nm)
            rl = str(getattr(sess, "role", "user") or "user")
            return nm, dn, rl
        dev_role = (os.getenv("LANCLAW_DEV_ROLE") or "admin").strip().lower()
        return "admin", "管理员", (dev_role if dev_role in ROLE_DISPLAY else "admin")

    def is_admin_actor() -> bool:
        _, _, role = current_actor()
        return role == "admin"

    def _is_unproxied_loopback() -> bool:
        if request.remote_addr not in ("127.0.0.1", "::1"):
            return False
        for hdr in ("X-Forwarded-For", "X-Real-IP", "CF-Connecting-IP", "Forwarded"):
            if request.headers.get(hdr):
                return False
        return True

    def _resolve_browser_session(*, check_access: bool = True):
        sess = getattr(g, "lanxin_session", None)
        if sess is not None and getattr(sess, "via", "") != "auth-off":
            return sess
        auth_ext = app.extensions.get("lanxin_auth")
        if auth_ext is None or auth_ext.effective_mode() == "off":
            return None
        from lanxin_auth.flask_adapter import _req as _auth_req

        req_obj = _auth_req()
        s = auth_ext.session_from(req_obj)
        if s is not None and check_access:
            need_app = bool(auth_ext.cfg.require_app or policy_file_exists(auth_ext.cfg.effective_policy_file))
            if need_app and not auth_ext.has_access(s):
                return None
        return s

    def _has_valid_service_token() -> bool:
        auth_hdr = request.headers.get("Authorization", "")
        bearer = (
            auth_hdr[7:].strip()
            if auth_hdr.lower().startswith("bearer ")
            else (request.headers.get("X-LanClaw-Token", "").strip() or request.headers.get("X-Lanxin-Token", "").strip())
        )
        allowed = config.service_api_tokens()
        if not allowed or not bearer:
            return False
        return any(hmac.compare_digest(tok.encode("utf-8"), bearer.encode("utf-8")) for tok in allowed)

    def _same_origin_browser_request(auth_ext: Any) -> bool:
        if auth_ext is None:
            return True
        from lanxin_auth.flask_adapter import _req as _auth_req

        req_obj = _auth_req()
        if auth_ext._same_origin(req_obj):
            return True
        sfs = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = (request.headers.get("Origin") or "").strip().rstrip("/")
        if not origin:
            return True
        parsed = urlparse(origin)
        o_host = (parsed.hostname or "").lower()
        o_netloc = (parsed.netloc or "").lower()
        if o_host == GATEWAY_HOST:
            return parsed.scheme == "https"
        xf_host = (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
        req_host = (request.headers.get("Host") or "").split(",")[0].strip().lower()
        if xf_host and xf_host.split(":")[0] == GATEWAY_HOST and o_netloc == xf_host:
            return True
        if req_host and o_netloc == req_host and o_host in ("127.0.0.1", "localhost"):
            return True
        return False

    def _check_write_api():
        if _has_valid_service_token():
            return None
        auth_ext = app.extensions.get("lanxin_auth")
        if auth_ext is not None and auth_ext.effective_mode() != "off":
            sess = _resolve_browser_session(check_access=False)
            if sess is not None and getattr(sess, "via", "") == "session":
                need_app = bool(auth_ext.cfg.require_app or policy_file_exists(auth_ext.cfg.effective_policy_file))
                if need_app and not auth_ext.has_access(sess):
                    return jsonify({"ok": False, "error": "无权访问通知控制台"}), 403
                if getattr(sess, "role", "") != "admin":
                    return jsonify({"ok": False, "error": "权限不足：仅超级管理员可执行该操作"}), 403
                if not _same_origin_browser_request(auth_ext):
                    return jsonify({"ok": False, "error": "跨站请求已拦截"}), 403
                return None
            if not config.service_api_tokens() and _is_unproxied_loopback():
                return None
            return jsonify({"ok": False, "error": "未授权调用"}), 401

        dev_role = (os.getenv("LANCLAW_DEV_ROLE") or "").strip().lower()
        if dev_role and dev_role != "admin":
            return jsonify({"ok": False, "error": "权限不足：仅超级管理员可执行该操作"}), 403
        if not config.service_api_tokens() and (_is_unproxied_loopback() or is_admin_actor()):
            return None
        return jsonify({"ok": False, "error": "未授权调用"}), 401

    def _check_read_api():
        if _has_valid_service_token():
            return None
        auth_ext = app.extensions.get("lanxin_auth")
        if auth_ext is None or auth_ext.effective_mode() in ("off", "audit"):
            return None
        sess = _resolve_browser_session(check_access=False)
        if sess is not None:
            need_app = bool(auth_ext.cfg.require_app or policy_file_exists(auth_ext.cfg.effective_policy_file))
            if need_app and not auth_ext.has_access(sess):
                return jsonify({"ok": False, "error": "无权访问通知控制台"}), 403
            return None
        if not config.service_api_tokens() and _is_unproxied_loopback():
            return None
        return jsonify({"ok": False, "error": "未授权调用"}), 401

    def _get_provider() -> feishu_provider.FeishuProvider:
        if app.config.get("LANCLAW_PROVIDER") is not None:
            return app.config["LANCLAW_PROVIDER"]
        return feishu_provider.FeishuProvider()

    @app.get("/ds/brand/<path:name>")
    def ds_brand(name: str):
        return send_from_directory(str(config.DS_DIR / "brand"), name)

    @app.get("/favicon.ico")
    def favicon_ico():
        return send_from_directory(str(config.DS_DIR / "brand"), "favicon.ico")

    @app.get("/healthz")
    def healthz():
        conn = get_conn()
        conn.execute("SELECT 1").fetchone()
        return jsonify({"ok": True, "service": "lanxin-lanclaw"})

    # ------------------------------------------------------------------ 页面路由
    @app.get("/")
    def index_page():
        _, display, role = current_actor()
        today = config.beijing_today_str()
        preset = (request.args.get("range") or "30d").strip()
        date_from = (request.args.get("date_from") or "").strip()
        date_to = (request.args.get("date_to") or "").strip()
        system_id = (request.args.get("system") or "").strip()

        if not date_from and not date_to:
            if preset == "today":
                date_from = date_to = today
            elif preset == "7d":
                date_from = (config.beijing_now() - timedelta(days=6)).strftime("%Y-%m-%d")
                date_to = today
            else:
                preset = "30d"
                date_from = (config.beijing_now() - timedelta(days=29)).strftime("%Y-%m-%d")
                date_to = today
        else:
            preset = "custom"

        stats = service.query_dashboard_stats(
            get_conn(),
            date_from=date_from,
            date_to=date_to,
            system_id=system_id,
        )
        export_qs = urlencode({k: v for k, v in {"date_from": stats["date_from"], "date_to": stats["date_to"], "system": system_id}.items() if v})
        return render_template(
            "index.html",
            stats=stats,
            preset=preset,
            system_filter=system_id,
            systems_catalog=list(SYSTEM_CATALOG.values()),
            export_url=f"/export/stats.xlsx?{export_qs}" if export_qs else "/export/stats.xlsx",
            actor_display=display,
            actor_role_label=ROLE_DISPLAY.get(role, role),
            can_admin=(role == "admin"),
        )

    @app.get("/logs")
    def logs_page():
        _, display, role = current_actor()
        system = (request.args.get("system") or "").strip()
        channel = (request.args.get("channel") or "").strip()
        rec_role = (request.args.get("role") or "").strip()
        status = (request.args.get("status") or "").strip()
        date_from = (request.args.get("date_from") or "").strip()
        date_to = (request.args.get("date_to") or "").strip()
        recipient = (request.args.get("recipient") or "").strip()
        q = (request.args.get("q") or "").strip()
        try:
            page = max(1, int(request.args.get("page") or "1"))
        except ValueError:
            page = 1

        data = service.query_logs(
            get_conn(),
            system=system,
            channel=channel,
            role=rec_role,
            status=status,
            date_from=date_from,
            date_to=date_to,
            recipient=recipient,
            q=q,
            page=page,
            per_page=40,
        )
        base_params = {
            k: v
            for k, v in {
                "system": system,
                "channel": channel,
                "role": rec_role,
                "status": status,
                "date_from": date_from,
                "date_to": date_to,
                "recipient": recipient,
                "q": q,
            }.items()
            if v
        }

        def page_url(p: int) -> str:
            return "/logs?" + urlencode({**base_params, "page": p})

        export_url = ("/export/logs.xlsx?" + urlencode(base_params)) if base_params else "/export/logs.xlsx"
        return render_template(
            "logs.html",
            data=data,
            filters={
                "system": system,
                "channel": channel,
                "role": rec_role,
                "status": status,
                "date_from": date_from,
                "date_to": date_to,
                "recipient": recipient,
                "q": q,
            },
            systems_catalog=list(SYSTEM_CATALOG.values()),
            role_labels=ROLE_LABELS,
            status_labels=service.STATUS_LABELS,
            page_url=page_url,
            export_url=export_url,
            actor_display=display,
            actor_role_label=ROLE_DISPLAY.get(role, role),
            can_admin=(role == "admin"),
        )

    @app.get("/systems")
    def systems_page():
        actor_name, display, role = current_actor()
        conn = get_conn()
        items = service.list_all_systems_overview(conn)
        audit_rows = service.query_rule_audit(conn, limit=30)
        staff_directory = directory.list_directory_options(conn)
        actor_resolved = directory.resolve_actor_name(conn, actor_name, display=display)
        me = directory.find_person_for_actor(conn, actor_name, actor_resolved)
        default_test_open_id = str((me or {}).get("open_id") or "")
        default_test_name = str((me or {}).get("name") or (actor_resolved if me else ""))
        return render_template(
            "systems.html",
            systems=items,
            rule_audit=audit_rows,
            feishu_ready=_get_provider().is_configured,
            actor_display=actor_resolved,
            actor_role_label=ROLE_DISPLAY.get(role, role),
            can_admin=(role == "admin"),
            staff_directory=staff_directory,
            default_test_open_id=default_test_open_id,
            default_test_name=default_test_name,
        )

    @app.get("/systems/jump/<system_id>")
    def jump_to_system_notify(system_id: str):
        spec = get_system_spec(system_id)
        host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").split(",")[0].strip().split(":")[0].lower()
        manage_path = spec.get("manage_path") or "/notifications"
        if host == GATEWAY_HOST and spec.get("gateway_prefix"):
            return redirect(f"https://{GATEWAY_HOST}{spec['gateway_prefix']}{manage_path}")
        local_url = (spec.get("local_url") or "http://127.0.0.1:9004").rstrip("/")
        return redirect(f"{local_url}{manage_path}")

    @app.get("/export/stats.xlsx")
    def export_stats():
        stats = service.query_dashboard_stats(
            get_conn(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            system_id=(request.args.get("system") or "").strip(),
        )
        content = service.export_daily_stats_xlsx(stats)
        fname = f"lanclaw_daily_stats_{config.beijing_today_str()}.xlsx"
        return Response(
            content,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.get("/export/logs.xlsx")
    def export_logs():
        res = service.query_logs(
            get_conn(),
            system=(request.args.get("system") or "").strip(),
            channel=(request.args.get("channel") or "").strip(),
            role=(request.args.get("role") or "").strip(),
            status=(request.args.get("status") or "").strip(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            recipient=(request.args.get("recipient") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            page=1,
            per_page=10000,
            max_per_page=10000,
        )
        content = service.export_logs_xlsx(res["logs"])
        fname = f"lanclaw_logs_{config.beijing_today_str()}.xlsx"
        return Response(
            content,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    # ------------------------------------------------------------------ 统一通知与查询 API
    @app.post("/feishu/callback")
    def feishu_event_callback():
        raw_body = request.get_data(cache=False)
        status, body = feishu_callback.process_http_callback(
            raw_body,
            request.headers,
            conn=get_conn(),
            provider=_get_provider(),
            hub_db_path=str(app.config.get("HUB_DB") or ""),
        )
        return jsonify(body), status

    @app.post("/api/v1/auth/send-otp")
    def api_auth_send_otp():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "invalid_payload", "message": "请求体格式无效"}), 400
        status, body = service.send_auth_otp(get_conn(), payload, provider=_get_provider())
        return jsonify(body), status

    @app.post("/api/v1/auth/resolve-open-id")
    def api_auth_resolve_open_id():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "invalid_payload", "message": "请求体格式无效"}), 400
        status, body = service.resolve_open_id_for_auth(get_conn(), payload, provider=_get_provider())
        return jsonify(body), status

    @app.post("/api/v1/notify/send")
    def api_notify_send():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体格式无效"}), 400
        result = service.dispatch_unified(get_conn(), payload, provider=_get_provider())
        return jsonify(result), (200 if result.get("ok") else 502)

    @app.post("/api/v1/notify/batch")
    def api_notify_batch():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        items = payload.get("items") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return jsonify({"ok": False, "error": "批量请求需要 items 列表"}), 400
        prov = _get_provider()
        conn = get_conn()
        results = [service.dispatch_unified(conn, item, provider=prov) for item in items if isinstance(item, dict)]
        ok_cnt = sum(1 for r in results if r.get("ok"))
        return jsonify({"ok": ok_cnt == len(results), "total": len(results), "succeeded": ok_cnt, "results": results})

    @app.post("/api/v1/notify/todo/complete")
    def api_notify_todo_complete():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        res = service.complete_todo_unified(get_conn(), payload, provider=_get_provider())
        return jsonify(res), (200 if res.get("ok") else 502)

    @app.post("/api/v1/notify/card/patch")
    def api_notify_card_patch():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        res = service.patch_card_unified(get_conn(), payload, provider=_get_provider())
        return jsonify(res), (200 if res.get("ok") else 502)

    @app.get("/api/v1/recipients/directory")
    def api_recipients_directory():
        denied = _check_read_api()
        if denied is not None:
            return denied
        items = directory.list_directory_options(get_conn())
        return jsonify({"ok": True, "count": len(items), "items": items})

    @app.post("/api/v1/notify/resolve-phones")
    def api_resolve_phones():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        phones = payload.get("phones") if isinstance(payload, dict) else []
        if not isinstance(phones, list):
            return jsonify({"ok": False, "error": "phones 必须为数组"}), 400
        try:
            resolved = _get_provider().resolve_phones(get_conn(), [str(p) for p in phones])
            return jsonify({"ok": True, "resolved": resolved})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "resolved": {}, "error": mask_sensitive_text(str(exc))}), 502

    @app.get("/api/v1/configs")
    def api_list_all_configs():
        denied = _check_read_api()
        if denied is not None:
            return denied
        configs = service.list_all_system_configs(get_conn())
        return jsonify({"ok": True, "count": len(configs), "configs": configs})

    @app.get("/api/v1/configs/<system_id>")
    @app.get("/api/v1/systems/<system_id>/rules")
    def api_get_system_config(system_id: str):
        denied = _check_read_api()
        if denied is not None:
            return denied
        cfg = service.get_system_config_registry(get_conn(), system_id)
        return jsonify({"ok": True, **cfg})

    @app.put("/api/v1/configs/<system_id>")
    @app.put("/api/v1/systems/<system_id>/rules")
    def api_sync_system_rules(system_id: str):
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        rules = payload.get("rules") if isinstance(payload, dict) else []
        if not isinstance(rules, list):
            return jsonify({"ok": False, "error": "rules 必须为列表"}), 400
        saved = service.save_system_rules_registry(
            get_conn(),
            system_id,
            rules,
            system_name=str(payload.get("system_name") or ""),
            manage_path=str(payload.get("manage_path") or "/notifications"),
            actor=str(payload.get("actor") or ""),
            change_summary=str(payload.get("change_summary") or ""),
            audit_entry=payload.get("audit_entry") if isinstance(payload.get("audit_entry"), dict) else None,
        )
        return jsonify({"ok": True, "count": len(saved["rules"]), **saved})

    @app.get("/api/v1/audit")
    def api_get_rule_audit():
        denied = _check_read_api()
        if denied is not None:
            return denied
        try:
            limit = max(1, min(int(request.args.get("limit") or "30"), 200))
        except ValueError:
            limit = 30
        items = service.query_rule_audit(
            get_conn(),
            system=(request.args.get("system") or "").strip(),
            limit=limit,
        )
        return jsonify({"ok": True, "count": len(items), "audit": items})

    @app.post("/api/v1/audit")
    def api_post_rule_audit():
        denied = _check_write_api()
        if denied is not None:
            return denied
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            return jsonify({"ok": False, "error": "请求体格式无效"}), 400
        row_id = service.insert_rule_audit(
            get_conn(),
            system_id=str(payload.get("system_id") or "lanclaw"),
            actor=str(payload.get("actor") or "管理员"),
            action=str(payload.get("action") or "update"),
            rule_id=str(payload.get("rule_id") or ""),
            rule_name=str(payload.get("rule_name") or ""),
            summary=str(payload.get("summary") or ""),
        )
        return jsonify({"ok": True, "id": row_id})

    @app.get("/api/v1/stats")
    def api_stats():
        denied = _check_read_api()
        if denied is not None:
            return denied
        stats = service.query_dashboard_stats(
            get_conn(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            system_id=(request.args.get("system") or "").strip(),
        )
        return jsonify({"ok": True, **stats})

    @app.get("/api/v1/logs")
    def api_logs():
        denied = _check_read_api()
        if denied is not None:
            return denied
        try:
            limit = max(1, min(int(request.args.get("limit") or "40"), 200))
            page = max(1, int(request.args.get("page") or "1"))
        except ValueError:
            limit, page = 40, 1
        data = service.query_logs(
            get_conn(),
            system=(request.args.get("system") or "").strip(),
            channel=(request.args.get("channel") or "").strip(),
            role=(request.args.get("role") or "").strip(),
            status=(request.args.get("status") or "").strip(),
            date_from=(request.args.get("date_from") or "").strip(),
            date_to=(request.args.get("date_to") or "").strip(),
            recipient=(request.args.get("recipient") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            page=page,
            per_page=limit,
        )
        return jsonify({"ok": True, **data})

    return app


app = create_app()


def main() -> int:
    parser = argparse.ArgumentParser(description="LanClaw 云爪通知中心")
    parser.add_argument("--host", default=os.getenv("LANCLAW_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("LANCLAW_PORT", "9017")))
    args = parser.parse_args()
    print(f"LanClaw 云爪通知中心 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
