#!/usr/bin/env python3
"""读取 config/oem_brand.json，一键同步静态配置（支持售前 1 分钟 OEM 白标换牌）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "packages" / "lanxin-brand"))
from lanxin_brand import get_brand  # noqa: E402


def main() -> None:
    brand = get_brand()
    oem = brand["oem"]
    nss_cfg = REPO_ROOT / "apps" / "nss" / "config" / "settings.json"
    if nss_cfg.is_file():
        data = json.loads(nss_cfg.read_text(encoding="utf-8"))
        data.setdefault("eligibility", {})["series_names"] = list(oem["nss_eligible_series"])
        nss_cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[rebrand] Synced OEM brand={oem['brand_zh']} ({oem['short_prefix']}), series={oem['vehicle_series']}")
    print("[rebrand] Run `.venv/bin/python scripts/seed_oem_demo.py` to regenerate sample datasets under the new brand.")


if __name__ == "__main__":
    main()
