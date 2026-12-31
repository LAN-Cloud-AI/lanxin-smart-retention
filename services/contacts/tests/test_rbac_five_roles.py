"""兰芯联络人五级用户群体权限、督导区域写范围隔离与 1360px/24px 版式对齐单测。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from lanxin_contacts import db, ops, web
from lanxin_auth.policy import DEFAULT_ROLE_TEMPLATES, save_account_binding, save_role_template


def _fake_resolver(phones):
    return {str(p): f"ou_{str(p)[-4:]}" for p in phones if p}


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in HTML"
    return m.group(1)


def _seed_two_regions(db_file: Path, exp_file: Path) -> None:
    conn = db.connect(db_file)
    ops.create_supervisor(
        conn,
        name="张华东",
        phone="13800001111",
        regions=["华东区"],
        sync_stores=False,
        actor="系统初始化",
        actor_role="admin",
        resolver=_fake_resolver,
    )
    ops.create_supervisor(
        conn,
        name="李华中",
        phone="13800002222",
        regions=["华中1区"],
        sync_stores=False,
        actor="系统初始化",
        actor_role="admin",
        resolver=_fake_resolver,
    )
    ops.create_store(
        conn,
        code="MSCSHA001",
        name="云驰汽车上海体验中心",
        region="华东区",
        province="上海市",
        city="上海市",
        district="浦东新区",
        supervisor={"name": "张华东", "phone": "13800001111"},
        service_managers=[{"name": "王沪", "phone": "13900001111"}],
        actor="系统初始化",
        actor_role="admin",
        resolver=_fake_resolver,
    )
    ops.create_store(
        conn,
        code="YC-SH01",
        name="云驰汽车武汉光谷用户中心",
        region="华中1区",
        province="湖北省",
        city="武汉市",
        district="洪山区",
        supervisor={"name": "李华中", "phone": "13800002222"},
        service_managers=[{"name": "赵鄂", "phone": "13900002222"}],
        actor="系统初始化",
        actor_role="admin",
        resolver=_fake_resolver,
    )
    conn.close()


def test_contacts_five_tier_rbac_supervisor_region_scoping_and_1360px_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_file = tmp_path / "contacts_rbac.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    pol_file = tmp_path / "permissions-policy.json"
    _seed_two_regions(db_file, exp_file)

    for r in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, r, DEFAULT_ROLE_TEMPLATES[r]["apps"])
    save_account_binding(pol_file, "sup_east", regions=["华东区"])
    save_account_binding(pol_file, "store_wh", store_codes=["YC-SH01"])

    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "on")
    monkeypatch.setenv("LANXIN_AUTH_ISSUER", "https://sso.example.invalid")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_ID", "cid-c")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_SECRET", "csec-c")
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS_BASE_URL", "https://portal.example.invalid/contacts")
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS_SESSION_SECRET", "c" * 48)
    monkeypatch.setenv("LANXIN_AUTH_POLICY_FILE", str(pol_file))
    monkeypatch.setenv("LANXIN_CONTACTS_EXPORT_PATH", str(exp_file))

    app = web.create_app(db_file=db_file, export_file=exp_file, phone_resolver=_fake_resolver)
    auth = app.extensions["lanxin_auth"]
    c = app.test_client()
    origin_hdr = {"Origin": "https://portal.example.invalid"}

    def _login(name: str, display: str, role: str, *, ga: bool = False, gr: bool = False):
        ck = auth._sign({
            "app": "contacts",
            "sub": f"sub-{name}",
            "name": name,
            "dn": display,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["contacts"],
            "ga": ga,
            "gr": gr,
            "iat": auth.cfg.clock(),
        })
        c.set_cookie(auth.cfg.cookie_name, ck)

    # 1) admin：全读写 + 通知管理可见 + 1360px/24px 版式（已移除旧 1320px 覆盖）
    _login("adm", "刘超管", "admin", ga=True)
    home_adm = c.get("/").get_data(as_text=True)
    assert "max-width: 1320px" not in home_adm
    assert "mc-nav ds-nav" in home_adm
    assert 'href="/notifications"' in home_adm
    assert c.get("/notifications").status_code == 200
    assert c.post("/api/v1/resolve-open-ids", headers=origin_hdr, json={}).status_code == 200

    # 2) readonly_admin：全量只读（含通知管理 GET 200），所有写操作 403，隐藏新增/编辑/更多按钮
    _login("ro", "王只读", "readonly_admin", gr=True)
    home_ro = c.get("/").get_data(as_text=True)
    body_ro = home_ro.split("<body", 1)[1]
    assert 'href="/notifications"' in body_ro
    assert 'href="/stores/new"' not in body_ro
    assert "/stores/MSCSHA001/edit" not in body_ro
    assert "mc-more-trigger" not in body_ro
    assert c.get("/notifications").status_code == 200
    assert c.post("/api/notifications/rules", headers=origin_hdr, json={"name": "x"}).status_code == 403
    assert c.post("/api/v1/stores", headers=origin_hdr, json={"code": "RO1", "name": "x", "region": "华东区"}).status_code == 403
    assert c.put("/api/v1/stores/MSCSHA001", headers=origin_hdr, json={"name": "改名"}).status_code == 403

    # 3) supervisor（仅绑定 华东区）：全国门店可读，仅华东区门店可写；跨区(华中1区)、全局同步、督导CRUD、/notifications 全 403
    _login("sup_east", "张华东", "supervisor")
    home_sup = c.get("/").get_data(as_text=True)
    assert "MSCSHA001" in home_sup
    assert "YC-SH01" in home_sup
    # 导航栏隐藏通知管理
    assert 'href="/notifications"' not in home_sup
    # 仅华东区门店行展示编辑与更多，华中区门店行隐藏
    assert "/stores/MSCSHA001/edit" in home_sup
    assert "/stores/YC-SH01/edit" not in home_sup
    # 单店详情页：华东区展示编辑与退网，华中区隐藏
    assert "/stores/MSCSHA001/edit" in c.get("/stores/MSCSHA001").get_data(as_text=True)
    assert "/stores/YC-SH01/edit" not in c.get("/stores/YC-SH01").get_data(as_text=True)
    # 后端权限严格校验：本区可编辑，跨区 403
    assert c.get("/stores/MSCSHA001/edit").status_code == 200
    assert c.get("/stores/YC-SH01/edit").status_code == 403
    assert c.put("/api/v1/stores/MSCSHA001", headers=origin_hdr, json={"note": "华东本区更新"}).status_code == 200
    assert c.put("/api/v1/stores/YC-SH01", headers=origin_hdr, json={"note": "跨区非法更新"}).status_code == 403
    # 禁止将本区门店改归属到非本区
    assert c.put("/api/v1/stores/MSCSHA001", headers=origin_hdr, json={"region": "华中1区"}).status_code == 403
    # 禁止跨区新增、跨区退网、全局飞书同步、督导增删改、访问通知管理
    assert c.post("/api/v1/stores", headers=origin_hdr, json={"code": "SHNEW01", "name": "上海新店", "region": "华东区"}).status_code == 201
    assert c.post("/api/v1/stores", headers=origin_hdr, json={"code": "WHNEW01", "name": "武汉跨区店", "region": "华中1区"}).status_code == 403
    assert c.post("/api/v1/stores/YC-SH01/retire", headers=origin_hdr, json={"reason": "跨区退网"}).status_code == 403
    assert c.post("/api/v1/resolve-open-ids", headers=origin_hdr, json={}).status_code == 403
    assert c.post("/api/v1/supervisors", headers=origin_hdr, json={"name": "越权督导"}).status_code == 403
    assert c.get("/notifications").status_code == 403
    assert c.get("/api/notifications/config").status_code == 403

    # 新增门店表单仅展示督导所辖区域选项且隐藏自定义区域入口
    new_form_html = c.get("/stores/new").get_data(as_text=True)
    assert "华东区" in new_form_html
    assert "华中1区" not in new_form_html
    assert 'value="__custom__"' not in new_form_html

    # 4) store & user：只读可查通讯录，零写入，隐藏并 403 拦截 /notifications
    for uname, disp, role in (("store_wh", "武汉门店账号", "store"), ("u_plain", "普通用户", "user")):
        _login(uname, disp, role)
        html = c.get("/").get_data(as_text=True)
        body = html.split("<body", 1)[1]
        assert "MSCSHA001" in body and "YC-SH01" in body
        assert 'href="/notifications"' not in body
        assert 'href="/stores/new"' not in body
        assert "mc-more-trigger" not in body
        assert c.get("/notifications").status_code == 403
        assert c.get("/api/notifications/config").status_code == 403
        assert c.post("/api/v1/stores", headers=origin_hdr, json={"code": "X1", "name": "x", "region": "华东区"}).status_code == 403
        assert c.put("/api/v1/stores/YC-SH01", headers=origin_hdr, json={"note": "x"}).status_code == 403
