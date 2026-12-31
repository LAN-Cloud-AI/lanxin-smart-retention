#!/usr/bin/env bash
# 兰芯智能保客 (Lanxin Smart Retention) · 一键启动全套 OEM 演示环境
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${LANXIN_PYTHON:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3)"
    echo "[boot] Creating virtual environment at $ROOT/.venv ..."
    "$PYTHON_BIN" -m venv "$ROOT/.venv"
    "$ROOT/.venv/bin/python" -m pip install --upgrade pip -q
    "$ROOT/.venv/bin/pip" install -q setuptools wheel flask fastapi uvicorn starlette httpx pydantic pyjwt cryptography openpyxl pandas requests python-dotenv pillow pytest mcp
    "$ROOT/.venv/bin/pip" install -q --no-build-isolation --no-deps -e packages/lanxin-brand -e packages/lanxin-auth -e services/mcp
    PYTHON_BIN="$ROOT/.venv/bin/python"
  fi
fi

# 自动补齐样板数据（<2秒）
"$PYTHON_BIN" "$ROOT/scripts/seed_oem_demo.py" --if-missing

# 停止旧实例
if [[ -x "$ROOT/stop_demo.sh" ]]; then
  "$ROOT/stop_demo.sh" >/dev/null 2>&1 || true
fi

mkdir -p "$ROOT/.runtime/pids" "$ROOT/.runtime/logs"

# 公共沙盒环境变量（零外部依赖，5 级角色切换 + LanClaw 本地闭环 + 39 工具同权 MCP）
export TZ="Asia/Shanghai"
export LANXIN_REPO_ROOT="$ROOT"
export LANXIN_BRAND_CONFIG="$ROOT/config/oem_brand.json"
export LANXIN_AUTH="${LANXIN_AUTH:-demo}"
export LANXIN_AUTH_USERBAR="1"
export LANXIN_AUTH_POLICY_FILE="$ROOT/config/permissions-policy.json"
export LANXIN_AUTH_HUB_URL="http://127.0.0.1:9004"
export LANXIN_HUB_URL="http://127.0.0.1:9004"
export LANXIN_AUTH_SSO_SECRET="${LANXIN_AUTH_SSO_SECRET:-lanxin-smart-retention-oem-demo-sso-secret-2026-32bytes}"
export LANCLAW_SANDBOX="1"
export LANXIN_LANCLAW_URL="http://127.0.0.1:9017"
export LANXIN_CONTACTS_EXPORT="$ROOT/services/contacts/data/store_directory.json"
export LANXIN_GROUPS_EXPORT="$ROOT/services/groups/data/store_groups.json"
export LANXIN_GROUPS_DB="$ROOT/services/groups/data/groups.sqlite3"
export LANXIN_DMS_DATA_DIR="$ROOT/services/dms-sync/data/dms_hub"
export LANXIN_REPORTDB_PATH="$ROOT/services/dms-sync/data/reportdb.sqlite3"
export REPORTDB_PATH="$ROOT/services/dms-sync/data/reportdb.sqlite3"
export NSS_DMS_REGION_DB="$ROOT/services/dms-sync/data/reportdb.sqlite3"
export LANXIN_NSS_DATA_DIR="$ROOT/apps/nss/data"
export LANXIN_VIP_DATA_DIR="$ROOT/apps/vip/data"
export LANXIN_ACCIDENT_DATA_DIR="$ROOT/apps/accident/data"
export CLEANER_DB_PATH="$ROOT/apps/wecom/timeout.db"
export CLEANER_DATA_FILE="$ROOT/apps/wecom/data.json"
export LANXIN_MCP_RESOURCE_URL="http://127.0.0.1:9014/mcp"
export LANXIN_MCP_ISSUER="http://127.0.0.1:9014"
export LANXIN_MCP_ORG="lanxin"
export LANXIN_MCP_ROLE_PREFIX="lanxin-"
export LANXIN_MCP_DEMO_TOKENS="1"
export LANXIN_MCP_AUDIT_LOG="$ROOT/services/mcp/data/mcp_audit.jsonl"
export LANXIN_MCP_POLICY_FILE="$ROOT/config/permissions-policy.json"
export LANXIN_MCP_CONTACTS_DB="$ROOT/services/contacts/data/contacts.sqlite3"
export LANXIN_MCP_GROUPS_DB="$ROOT/services/groups/data/groups.sqlite3"
export LANXIN_MCP_LANCLAW_DB="$ROOT/services/lanclaw/data/lanclaw.sqlite3"
export LANXIN_MCP_HUB_DB="$ROOT/services/hub/data/hub.sqlite3"
export LANXIN_MCP_WECOM_DB="$ROOT/apps/wecom/timeout.db"
export ACCIDENT_DISABLE_INTERNAL_SCHEDULER="1"

start_proc() {
  local name="$1"
  local workdir="$2"
  shift 2
  local logf="$ROOT/.runtime/logs/${name}.log"
  local pidf="$ROOT/.runtime/pids/${name}.pid"
  (
    cd "$workdir"
    nohup "$@" >"$logf" 2>&1 &
    echo $! >"$pidf"
  )
}

echo "[boot] Launching Lanxin Smart Retention (兰芯智能保客) OEM Demo Suite ..."

start_proc "hub"       "$ROOT/services/hub"       "$PYTHON_BIN" app.py --host 127.0.0.1 --port 9004
start_proc "contacts"  "$ROOT/services/contacts"  "$PYTHON_BIN" -m lanxin_contacts.web --host 127.0.0.1 --port 9015 --db "$ROOT/services/contacts/data/contacts.sqlite3" --export "$ROOT/services/contacts/data/store_directory.json"
start_proc "groups"    "$ROOT/services/groups"    "$PYTHON_BIN" -m lanxin_groups.web --host 127.0.0.1 --port 9016 --db "$ROOT/services/groups/data/groups.sqlite3" --export "$ROOT/services/groups/data/store_groups.json"
start_proc "lanclaw"   "$ROOT/services/lanclaw"   "$PYTHON_BIN" -m lanclaw.web --host 127.0.0.1 --port 9017
start_proc "dms_sync"  "$ROOT/services/dms-sync"  "$PYTHON_BIN" scripts/web_console.py --host 127.0.0.1 --port 9003
start_proc "reportdb"  "$ROOT/services/dms-sync"  "$PYTHON_BIN" -m reportdb.webapp --host 127.0.0.1 --port 9013 --db "$ROOT/services/dms-sync/data/reportdb.sqlite3"
start_proc "mcp"       "$ROOT/services/mcp"       "$ROOT/.venv/bin/uvicorn" lanxin_mcp.server:create_app --factory --host 127.0.0.1 --port 9014
start_proc "accident"  "$ROOT/apps/accident"      "$PYTHON_BIN" scripts/web_console.py --host 127.0.0.1 --port 9000
start_proc "vip"       "$ROOT/apps/vip"           "$PYTHON_BIN" scripts/web_console.py --host 127.0.0.1 --port 9002
start_proc "nss"       "$ROOT/apps/nss"           "$PYTHON_BIN" app.py --host 127.0.0.1 --port 9005
start_proc "wecom"     "$ROOT/apps/wecom"         "$PYTHON_BIN" app.py --host 127.0.0.1 --port 5001
start_proc "store_map" "$ROOT/maps/store-map"     "$PYTHON_BIN" -m http.server 9018 --bind 127.0.0.1
start_proc "heatmap"   "$ROOT/maps/top30-heatmap" "$PYTHON_BIN" -m http.server 9019 --bind 127.0.0.1
start_proc "website"   "$ROOT/website"            "$PYTHON_BIN" -m http.server 9020 --bind 127.0.0.1

# 等待核心服务就绪
sleep 3
echo ""
echo "========================================================================"
echo "  兰芯智能保客 (Lanxin Smart Retention) · 兰芯云朵 LAN Cloud AI 开源出品"
echo "========================================================================"
echo "  运营门户（5级角色切换）  http://127.0.0.1:9004"
echo "  项目官网（交互架构/MCP） http://127.0.0.1:9020"
echo "  兰芯保客 MCP 接入指南    http://127.0.0.1:9014/docs"
echo "  ----------------------------------------------------------------------"
echo "  兰芯联络人               http://127.0.0.1:9015"
echo "  门店与用户分群           http://127.0.0.1:9016"
echo "  LanClaw 云爪通知中心     http://127.0.0.1:9017"
echo "  DMS 数据同步中台         http://127.0.0.1:9003"
echo "  区域报表与豁免审批       http://127.0.0.1:9013"
echo "  事故车超期提醒           http://127.0.0.1:9000"
echo "  VIP 保养提醒             http://127.0.0.1:9002"
echo "  NSS 90天问卷提醒         http://127.0.0.1:9005"
echo "  企业微信管理与超时评分   http://127.0.0.1:5001"
echo "  全国一二网网点地图       http://127.0.0.1:9018"
echo "  TOP 30 城客户热力图      http://127.0.0.1:9019"
echo "========================================================================"
echo "  停止全部服务: ./stop_demo.sh   |   日志目录: .runtime/logs/"
