"""验证 lanxin-groups 从 DMS 数据同步控制台读取最新客户车辆关系工作簿（共享目录 + HTTP 回退）。"""

from __future__ import annotations

import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import openpyxl

from lanxin_groups import config, owners


def _make_relations_xlsx(path: Path, vin: str, store_code: str) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["VIN", "所属门店编码", "交付门店编码", "车主电话", "数据类型"])
    ws.append([vin, store_code, store_code, "13800138001", "个人"])
    wb.save(path)
    return path


def test_groups_reads_freshest_relations_xlsx_between_dms_hub_and_imports(tmp_path: Path, monkeypatch):
    hub_dir = tmp_path / "dms_hub"
    imp_dir = tmp_path / "imports"
    hub_dir.mkdir()
    imp_dir.mkdir()

    monkeypatch.setenv("LANXIN_DMS_DATA_DIR", str(hub_dir))
    monkeypatch.setenv("GROUPS_IMPORTS_DIR", str(imp_dir))
    monkeypatch.delenv("LANXIN_CUSTOMER_VEHICLE_XLSX", raising=False)
    monkeypatch.setenv("LANXIN_DMS_URL", "")

    older = _make_relations_xlsx(imp_dir / "客户车辆关系_old.xlsx", "LDP91700000000111", "MSCHUB001")
    newer = _make_relations_xlsx(hub_dir / "customer_vehicle_relations_latest.xlsx", "LDP91700000000222", "YC-SH01")
    os.utime(older, (1_700_000_000, 1_700_000_000))
    os.utime(newer, (1_800_000_000, 1_800_000_000))

    resolved = config.owner_csv_paths()["relations_xlsx"]
    assert resolved == newer

    parsed = owners.load_owner_csvs(relations_xlsx=resolved)
    assert "LDP91700000000222" in parsed["vehicles"]
    assert parsed["vehicles"]["LDP91700000000222"]["own_store_code"] == "YC-SH01"


def test_groups_fetches_relations_xlsx_from_dms_hub_http_when_unmounted(tmp_path: Path, monkeypatch):
    imp_dir = tmp_path / "imports_http"
    xlsx_src = _make_relations_xlsx(tmp_path / "src.xlsx", "LDP91700000000333", "MSCGDS001")
    xlsx_bytes = xlsx_src.read_bytes()
    seen_headers: dict[str, str] = {}

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/api/v1/datasets/customer_vehicle_relations/xlsx":
                seen_headers["token"] = self.headers.get("X-Lanxin-Token", "")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.end_headers()
                self.wfile.write(xlsx_bytes)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    srv = HTTPServer(("127.0.0.1", port), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("LANXIN_DMS_DATA_DIR", str(tmp_path / "missing_hub"))
        monkeypatch.setenv("GROUPS_IMPORTS_DIR", str(imp_dir))
        monkeypatch.delenv("LANXIN_CUSTOMER_VEHICLE_XLSX", raising=False)
        monkeypatch.setenv("LANXIN_DMS_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("LANXIN_DMS_TOKEN", "groups-hub-token-1234567890")

        resolved = config.owner_csv_paths()["relations_xlsx"]
        assert resolved is not None and resolved.is_file()
        assert seen_headers["token"] == "groups-hub-token-1234567890"

        parsed = owners.load_owner_csvs(relations_xlsx=resolved)
        assert parsed["vehicles"]["LDP91700000000333"]["own_store_code"] == "MSCGDS001"
    finally:
        srv.shutdown()


def test_groups_discovers_and_fetches_all_three_dms_owner_workbooks(tmp_path: Path, monkeypatch):
    def _mk(path: Path, headers: list[str], row: list[str]) -> Path:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(headers)
        ws.append(row)
        wb.save(path)
        return path

    hub_dir = tmp_path / "dms_hub_3"
    imp_dir = tmp_path / "imports_3"
    hub_dir.mkdir()
    imp_dir.mkdir()

    vf_src = _mk(
        hub_dir / "owner_vehicle_files_latest.xlsx",
        ["VIN", "车系", "售后车系", "车型", "基础车型名称", "车牌号", "车身颜色", "交付日期", "生产日期", "VIP属性", "VIP等级", "交付门店"],
        ["LDP91700000000444", "YC-7", "YC-7", "Max+", "基础Max+", "鄂AF12345", "YAA0B3G", "2026-12-20 00:00:00.0", "2026-11-15", "战略合作伙伴", "S", "云驰汽车武汉光谷服务中心"],
    )
    ci_src = _mk(
        hub_dir / "owner_customer_info_latest.xlsx",
        ["客户编号", "客户姓名", "联系电话", "客户类型", "性别", "客户属性", "证件类型", "客户地址"],
        ["CUST_444", "张明远", "138****8444", "个人", "男", "云驰客户", "身份证", "湖北省武汉市洪山区光谷大道88号"],
    )
    rel_src = _mk(
        hub_dir / "owner_customer_vehicles_latest.xlsx",
        ["VIN", "车辆品牌", "售后车系", "车系名称", "车型名称", "销售车型", "车牌号", "用车人ID", "用车人姓名", "用车人电话", "所属门店编码", "所属门店名称", "交付门店编码", "交付门店名称", "车主姓名/企业名称", "车主电话", "车主ID", "数据类型", "VIP属性", "VIP等级", "异常车辆标签", "创建时间"],
        ["LDP91700000000444", "云驰", "YC-7", "YC-7", "Max+", "YC-7 Max+", "鄂AF12345", "CUST_444", "张明远", "138****8444", "YC-SH01", "云驰汽车武汉光谷服务中心", "YC-SH01", "云驰汽车武汉光谷服务中心", "张明远", "13800138444", "CUST_444", "客户", "战略合作伙伴", "S", "", "2026-12-20"],
    )

    # 1) 本地共享目录发现全部三表
    monkeypatch.setenv("LANXIN_DMS_DATA_DIR", str(hub_dir))
    monkeypatch.setenv("GROUPS_IMPORTS_DIR", str(imp_dir))
    for k in ("LANXIN_VEHICLE_FILES_XLSX", "LANXIN_CUSTOMER_INFO_XLSX", "LANXIN_CUSTOMER_VEHICLE_XLSX"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANXIN_DMS_URL", "")

    found = config.owner_csv_paths()
    assert found["vehicle_files_xlsx"] == vf_src
    assert found["customer_info_xlsx"] == ci_src
    assert found["relations_xlsx"] == rel_src

    # 2) 未挂载共享目录时通过 HTTP 自动拉取全部三表
    payloads = {
        "/api/v1/datasets/owner_vehicle_files/xlsx": vf_src.read_bytes(),
        "/api/v1/datasets/owner_customer_info/xlsx": ci_src.read_bytes(),
        "/api/v1/datasets/owner_customer_vehicles/xlsx": rel_src.read_bytes(),
    }

    class _Handler3(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            data = payloads.get(self.path)
            if data is not None:
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    srv = HTTPServer(("127.0.0.1", port), _Handler3)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("LANXIN_DMS_DATA_DIR", str(tmp_path / "missing_hub_3"))
        monkeypatch.setenv("GROUPS_IMPORTS_DIR", str(tmp_path / "imports_http_3"))
        monkeypatch.setenv("LANXIN_DMS_URL", f"http://127.0.0.1:{port}")
        fetched = config.owner_csv_paths()
        assert fetched["vehicle_files_xlsx"] is not None and fetched["vehicle_files_xlsx"].is_file()
        assert fetched["customer_info_xlsx"] is not None and fetched["customer_info_xlsx"].is_file()
        assert fetched["relations_xlsx"] is not None and fetched["relations_xlsx"].is_file()
        parsed = owners.load_owner_csvs(
            vehicle_files_xlsx=fetched["vehicle_files_xlsx"],
            customer_info_xlsx=fetched["customer_info_xlsx"],
            relations_xlsx=fetched["relations_xlsx"],
            reset_from_dms=True,
        )
        assert parsed["profiles"]["CUST_444"]["city_region"] == "湖北省武汉市"
        assert parsed["vehicles"]["LDP91700000000444"]["body_color"] == "YAA0B3G"
        assert parsed["vehicles"]["LDP91700000000444"]["production_date"] == "2026-11-15"
    finally:
        srv.shutdown()
