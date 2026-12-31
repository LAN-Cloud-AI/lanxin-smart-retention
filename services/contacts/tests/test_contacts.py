"""兰芯联络人（lanxin-contacts）全量测试：数据层、种子导入、原子导出、飞书解析、Web 与四级角色鉴权。"""

from __future__ import annotations

import io
import json
import os
import re
import stat
import sys
from pathlib import Path

import openpyxl
import pytest

ROOT = Path(__file__).resolve().parent.parent
AUTH_ROOT = ROOT.parent / "lanxin-1" / "lanxin-auth"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if AUTH_ROOT.exists() and str(AUTH_ROOT) not in sys.path:
    sys.path.insert(0, str(AUTH_ROOT))

from lanxin_contacts import db, export, ops, seed, web  # noqa: E402


def _fake_resolver(phones: list[str]) -> dict[str, str]:
    return {p: f"ou_hc_{p[-4:]}" for p in phones if p.startswith("13") or p.startswith("18") or p.startswith("15")}


def _sample_bitable_ndjson(tmp_path: Path) -> Path:
    rows = [
        {
            "record_id": "rec1",
            "店代码": "YC-SH01",
            "店名称": "云驰汽车武汉光谷用户中心",
            "区域": "华中1区",
            "门店省": "湖北省",
            "门店市": "武汉市",
            "门店区": "江夏区",
            "督导": [{"id": "ou_lark_old_1", "name": "许三林"}],
            "督导手机号": "18100001111",
            "门店售后业务负责人 1": [{"id": "ou_lark_old_2", "name": "金铃伟"}],
            "售后业务负责人手机号 1": "13500002222",
            "门店售后业务负责人 2": [{"id": "ou_lark_old_3", "name": "陈二"}],
            "售后业务负责人手机号 2": "13800003333",
        },
        {
            "record_id": "rec2",
            "店代码": "MSCAHS002",
            "店名称": "\n云驰汽车安庆宜秀零售中心",
            "区域": "华中2区",
            "门店省": "安徽省",
            "门店市": "安庆市",
            "门店区": "宜秀区",
            "督导": [{"id": "ou_lark_old_1", "name": "许三林"}],
            "督导手机号": "18100001111",
            "门店售后业务负责人 1": [],
            "售后业务负责人手机号 1": None,
        },
        {
            "record_id": "rec3",
            "店代码": "MSCSDS001",
            "店名称": "云驰汽车青岛市北零售中心",
            "区域": "华北区",
            "门店省": "山东省",
            "门店市": "青岛市",
            "门店区": "市北区",
            "督导": [{"id": "ou_lark_old_4", "name": "张德文"}],
            "督导手机号": "13900004444",
            "门店售后业务负责人 1": [{"id": "ou_lark_old_5", "name": "林培瑄"}],
            "售后业务负责人手机号 1": "18600005555",
        },
    ]
    p = tmp_path / "bitable.ndjson"
    p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return p


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="_csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in form HTML"
    return m.group(1)


def test_region_normalization():
    for raw in ("华中1区", "华中2区", "华中一区", "华中二区", "华中 1 区", "华中2", "华中"):
        assert ops.normalize_region(raw) == "华中区"
    assert ops.normalize_region("华北") == "华北区"
    assert ops.normalize_region("华南区") == "华南区"
    assert ops.normalize_region("西南区") == "西南区"


def test_seed_from_bitable_merges_huazhong_strips_newline_and_resolves_lanclaw(tmp_path: Path):
    ndjson = _sample_bitable_ndjson(tmp_path)
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    try:
        res = seed.seed_database(
            conn,
            ndjson,
            keep_open_ids=False,
            resolve_feishu=True,
            export_out=exp_file,
            resolver=_fake_resolver,
        )
        assert res["imported"] == 3
        assert res["regions"] == ["华中区", "华北区"]
        assert res["missing_manager_count"] == 1
        assert res["exported"] is True

        s1 = ops.get_store(conn, "YC-SH01")
        assert s1 is not None
        assert s1["region"] == "华中区"
        assert s1["supervisor"]["phone"] == "18100001111"
        assert s1["supervisor"]["open_id"] == "ou_hc_1111"  # NOT lark-cli open_id
        assert len(s1["service_managers"]) == 2
        assert s1["service_managers"][0]["open_id"] == "ou_hc_2222"
        assert s1["service_managers"][1]["open_id"] == "ou_hc_3333"

        s2 = ops.get_store(conn, "MSCAHS002")
        assert s2 is not None
        assert s2["name"] == "云驰汽车安庆宜秀零售中心"
        assert s2["region"] == "华中区"
        assert s2["service_managers"] == []

        # 导出文件权限 0600 且结构兼容下游
        mode = stat.S_IMODE(os.stat(exp_file).st_mode)
        assert mode == 0o600
        exported = json.loads(exp_file.read_text(encoding="utf-8"))
        assert exported["source"] == "lanxin-contacts"
        assert exported["store_count"] == 3
        assert exported["regions"] == ["华中区", "华北区"]
        assert len(exported["stores"]) == 3

        # 重复导入默认拒绝
        with pytest.raises(RuntimeError, match="拒绝覆盖导入"):
            seed.seed_database(conn, ndjson)
    finally:
        conn.close()


def test_crud_retire_restore_and_audit(tmp_path: Path):
    conn = db.connect(tmp_path / "contacts.sqlite3")
    exp_file = tmp_path / "store_directory.json"
    try:
        created, warnings = ops.create_store(
            conn,
            code="mschub901",
            name=" 云驰武汉测试中心 ",
            region="华中 2 区",
            province="湖北省",
            city="武汉市",
            district="汉阳区",
            supervisor={"name": "许三林", "phone": "+86 181-0000-1111"},
            service_managers=[
                {"name": "张三", "phone": "13800001234"},
                {"name": "李四", "phone": "13900005678"},
                {"name": "张三", "phone": "13800001234"},  # duplicate should dedupe
            ],
            actor="alice",
            actor_role="supervisor",
            resolver=_fake_resolver,
        )
        assert warnings == []
        assert created["code"] == "MSCHUB901"
        assert created["region"] == "华中区"
        assert created["supervisor"]["phone"] == "18100001111"
        assert created["supervisor"]["open_id"] == "ou_hc_1111"
        assert len(created["service_managers"]) == 2

        # 手机号格式错误应拦截
        with pytest.raises(ops.ValidationError, match="手机号格式不正确"):
            ops.update_store(
                conn,
                "MSCHUB901",
                name="云驰武汉测试中心",
                region="华中区",
                supervisor={"name": "许三林", "phone": "12345"},
                actor="alice",
                actor_role="supervisor",
            )

        # 编辑并更换负责人手机号，应重新解析 open_id
        updated, _ = ops.update_store(
            conn,
            "MSCHUB901",
            name="云驰武汉光谷新店",
            region="华中区",
            province="湖北省",
            city="武汉市",
            district="洪山区",
            supervisor={"name": "许三林", "phone": "18100001111"},
            service_managers=[{"name": "王五", "phone": "15900009999"}],
            actor="alice",
            actor_role="supervisor",
            resolver=_fake_resolver,
        )
        assert updated["name"] == "云驰武汉光谷新店"
        assert updated["service_managers"][0]["phone"] == "15900009999"
        assert updated["service_managers"][0]["open_id"] == "ou_hc_9999"

        # 退网原因现为选填（留空亦允许，专项用例见 test_geo_and_retire.py）；此处测试带原因退网
        retired = ops.retire_store(conn, "MSCHUB901", reason="终止授权", actor="alice", actor_role="supervisor")
        assert retired["status"] == "retired"
        assert retired["retired_reason"] == "终止授权"

        # 退网后不在默认在网导出中
        payload = export.export_directory(conn, exp_file)
        assert payload["store_count"] == 0
        assert payload["retired_count"] == 1
        assert payload["stores"] == []
        with_retired = export.build_directory_payload(conn, include_retired=True)
        assert len(with_retired["stores"]) == 1

        # 恢复在网
        restored = ops.restore_store(conn, "MSCHUB901", reason="重新签约", actor="admin1", actor_role="admin")
        assert restored["status"] == "active"
        payload2 = export.export_directory(conn, exp_file)
        assert payload2["store_count"] == 1
        assert payload2["version"] == 2

        logs = ops.list_audit_logs(conn, store_code="MSCHUB901")
        assert [lg["action"] for lg in logs] == ["restore_store", "retire_store", "update_store", "create_store"]
    finally:
        conn.close()


def test_web_permissions_unmasked_phones_and_exports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    seed.seed_database(
        conn,
        _sample_bitable_ndjson(tmp_path),
        keep_open_ids=False,
        resolve_feishu=True,
        export_out=exp_file,
        resolver=_fake_resolver,
    )
    conn.close()

    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "off")
    app = web.create_app(db_file=db_file, export_file=exp_file, phone_resolver=_fake_resolver)

    # 1) 普通用户 user：可只读查看姓名与状态（界面不暴露手机号），禁止写操作
    monkeypatch.setenv("CONTACTS_DEV_USER", "viewer1")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "user")
    client = app.test_client()
    r = client.get("/")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "许三林" in body
    assert "金铃伟" in body
    assert "18100001111" not in body
    assert "13500002222" not in body
    assert "****" not in body
    assert "新增门店" not in body

    detail_resp = client.get("/stores/YC-SH01")
    assert detail_resp.status_code == 200
    detail_html = detail_resp.get_data(as_text=True)
    assert "许三林" in detail_html and "18100001111" not in detail_html
    assert client.get("/supervisors").status_code == 200
    assert client.get("/audit").status_code == 200
    assert client.get("/stores/new").status_code == 403
    assert client.get("/stores/YC-SH01/edit").status_code == 403
    assert client.post("/api/v1/stores", json={"code": "TEST01", "name": "测试", "region": "华中区"}).status_code == 403

    # 导出 Excel 与 CSV 均对手机号与 18 位身份证号脱敏，其他字段（姓名、店名、区域等）不做脱敏
    r_xlsx = client.get("/export.xlsx")
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.data))
    ws = wb.active
    vals = [cell for row in ws.iter_rows(values_only=True) for cell in row if cell]
    assert "181****1111" in vals
    assert "135****2222" in vals
    assert "18100001111" not in vals
    assert "13500002222" not in vals
    assert "许三林" in vals
    assert "金铃伟" in vals

    r_csv = client.get("/export.csv")
    assert r_csv.status_code == 200
    csv_text = r_csv.get_data(as_text=True)
    assert "181****1111" in csv_text
    assert "18100001111" not in csv_text
    assert "许三林" in csv_text

    # 面向浏览器的 JSON API 脱敏手机号，磁盘 store_directory.json 保持原号码供后台飞书解析
    browser_dir = client.get("/api/v1/directory").get_json()
    hub_browser = next(s for s in browser_dir["stores"] if s["code"] == "YC-SH01")
    assert hub_browser["supervisor"]["phone"] == "181****1111"
    assert hub_browser["service_managers"][0]["phone"] == "135****2222"
    assert "18100001111" not in json.dumps(browser_dir, ensure_ascii=False)
    disk_dir0 = json.loads(exp_file.read_text(encoding="utf-8"))
    hub_disk0 = next(s for s in disk_dir0["stores"] if s["code"] == "YC-SH01")
    assert hub_disk0["supervisor"]["phone"] == "18100001111"

    # 2) 只读管理员 readonly_admin：同样只读不脱敏，不可写
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "readonly_admin")
    assert client.get("/").status_code == 200
    assert client.get("/stores/new").status_code == 403
    assert client.post("/api/v1/stores/YC-SH01/retire", json={"reason": "测试"}).status_code == 403

    # 3) 督导 supervisor：完整编辑权（新增 / 编辑 / 退网 / 恢复）
    monkeypatch.setenv("CONTACTS_DEV_USER", "xusanlin")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "supervisor")
    r_new = client.get("/stores/new")
    assert r_new.status_code == 200
    csrf = _extract_csrf(r_new.get_data(as_text=True))

    # 缺少 CSRF 应拒
    r_bad_csrf = client.post("/stores/new", data={"code": "MSCHUB888", "name": "无令牌店", "region": "华中区"})
    assert r_bad_csrf.status_code == 400

    # 带 CSRF 新增门店
    r_create = client.post(
        "/stores/new",
        data={
            "_csrf": csrf,
            "code": "MSCHUB888",
            "name": "云驰汽车襄阳新店",
            "region": "华中1区",
            "province": "湖北省",
            "city": "襄阳市",
            "district": "襄州区",
            "supervisor_name": "许三林",
            "supervisor_phone": "18100001111",
            "manager_name_1": "赵六",
            "manager_phone_1": "13600008888",
        },
        follow_redirects=False,
    )
    assert r_create.status_code == 303
    assert r_create.headers["Location"].endswith("/stores/MSCHUB888")

    # API 查询验证 & 导出文件已自动更新
    api_dir = client.get("/api/v1/directory").get_json()
    assert api_dir["store_count"] == 4
    codes = {s["code"] for s in api_dir["stores"]}
    assert "MSCHUB888" in codes
    disk_dir = json.loads(exp_file.read_text(encoding="utf-8"))
    assert disk_dir["store_count"] == 4

    # 督导退网
    detail_html = client.get("/stores/MSCHUB888").get_data(as_text=True)
    csrf2 = _extract_csrf(detail_html)
    r_retire = client.post("/stores/MSCHUB888/retire", data={"_csrf": csrf2, "reason": "督导提交退网"})
    assert r_retire.status_code == 303
    assert client.get("/api/v1/directory").get_json()["store_count"] == 3
    assert len(client.get("/api/v1/directory?include_retired=1").get_json()["stores"]) == 4

    # 4) 系统 Admin：恢复在网 & 编辑
    monkeypatch.setenv("CONTACTS_DEV_USER", "sysadmin")
    monkeypatch.setenv("CONTACTS_DEV_ROLE", "admin")
    r_restore = client.post("/api/v1/stores/MSCHUB888/restore", json={"reason": "管理员恢复"})
    assert r_restore.status_code == 200
    assert client.get("/api/v1/directory").get_json()["store_count"] == 4


def test_lanxin_auth_integration_all_four_roles_and_service_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证真实 lanxin_auth 中间件下的四级角色与只读 service token 行为。"""
    lanxin_auth_core = pytest.importorskip("lanxin_auth.core")
    db_file = tmp_path / "contacts.sqlite3"
    exp_file = tmp_path / "store_directory.json"
    conn = db.connect(db_file)
    seed.seed_database(conn, _sample_bitable_ndjson(tmp_path), keep_open_ids=False, export_out=exp_file)
    conn.close()

    svc_tok = "contacts-sync-readonly-token-1234567890"
    secret = "s" * 48
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS", "on")
    monkeypatch.setenv("LANXIN_AUTH_ISSUER", "https://sso.example.invalid")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("LANXIN_AUTH_CLIENT_SECRET", "csec")
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS_BASE_URL", "https://contacts.example.invalid")
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS_SESSION_SECRET", secret)
    monkeypatch.setenv("LANXIN_AUTH_CONTACTS_SERVICE_TOKENS", f"sync:user:{svc_tok}")

    app = web.create_app(db_file=db_file, export_file=exp_file, phone_resolver=_fake_resolver)
    auth = app.extensions["lanxin_auth"]
    client = app.test_client()

    # 未登录：健康检查公开，页面 302，API 401
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 302
    assert client.get("/api/v1/directory").status_code == 401

    # 只读 service token：可读 /api/v1/directory（保留原始手机号供后台飞书解析），不能写
    r_svc = client.get("/api/v1/directory", headers={"X-Lanxin-Token": svc_tok})
    assert r_svc.status_code == 200
    svc_payload = r_svc.get_json()
    assert svc_payload["store_count"] == 3
    svc_hub = next(s for s in svc_payload["stores"] if s["code"] == "YC-SH01")
    assert svc_hub["supervisor"]["phone"] == "18100001111"
    r_svc_w = client.post(
        "/api/v1/stores",
        headers={"X-Lanxin-Token": svc_tok},
        json={"code": "SVC01", "name": "非法", "region": "华中区"},
    )
    assert r_svc_w.status_code == 403

    def _cookie_for(name: str, role: str, ga: bool = False) -> str:
        return auth._sign({
            "app": "contacts",
            "sub": name,
            "name": name,
            "dn": name,
            "em": "",
            "role": role,
            "exp": auth.cfg.clock() + 3600,
            "rv": auth.cfg.clock() + 3600,
            "ap": ["contacts"],
            "ga": ga,
            "gr": role == "readonly_admin",
            "iat": auth.cfg.clock(),
        })

    # user: GET 200, POST 403；浏览器会话访问 /api/v1/directory 必须脱敏手机号
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("u1", "user"))
    assert client.get("/").status_code == 200
    user_home = client.get("/").get_data(as_text=True)
    assert "许三林" in user_home and "18100001111" not in user_home
    user_dir = client.get("/api/v1/directory").get_json()
    assert "18100001111" not in json.dumps(user_dir, ensure_ascii=False)
    user_hub = next(s for s in user_dir["stores"] if s["code"] == "YC-SH01")
    assert user_hub["supervisor"]["phone"] == "181****1111"
    assert client.post("/api/v1/stores", json={"code": "U01", "name": "x", "region": "华中区"}).status_code == 403

    # readonly_admin: GET 200, POST 403
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("ro1", "readonly_admin"))
    assert client.get("/").status_code == 200
    assert client.post("/api/v1/stores", json={"code": "RO01", "name": "x", "region": "华中区"}).status_code == 403

    # supervisor: 本区（许三林 -> 华中区）GET 200 & POST 201；跨区（华北区）POST 403
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("许三林", "supervisor"))
    r_sup = client.post(
        "/api/v1/stores",
        json={
            "code": "SUP001",
            "name": "督导新增店",
            "region": "华中区",
            "supervisor": {"name": "许三林", "phone": "18100001111"},
        },
    )
    assert r_sup.status_code == 201
    r_sup_cross = client.post(
        "/api/v1/stores",
        json={
            "code": "SUP002",
            "name": "跨区非法店",
            "region": "华北区",
        },
    )
    assert r_sup_cross.status_code == 403

    # admin: GET 200, retire 200
    client.set_cookie(auth.cfg.cookie_name, _cookie_for("adm1", "admin", ga=True))
    r_adm = client.post("/api/v1/stores/SUP001/retire", json={"reason": "测试退网"})
    assert r_adm.status_code == 200
    assert lanxin_auth_core.APP_IDS is not None
