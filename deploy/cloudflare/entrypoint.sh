#!/usr/bin/env bash
set -euo pipefail

ROOT="/app"
cd "$ROOT"

BASE_DOMAIN="${DEMO_BASE_DOMAIN:-lancloudtech.com}"
PREFIX="${DEMO_HOST_PREFIX:-demo-retention}"
WEBSITE_URL="${DEMO_WEBSITE_URL:-https://retention.${BASE_DOMAIN}}"

# Generate Hub public URLs map pointing to the Cloudflare custom domains
mkdir -p "$ROOT/services/hub/config" /tmp/logs
cat > "$ROOT/services/hub/config/services.local.json" <<EOF
{
  "accident": "https://${PREFIX}-accident.${BASE_DOMAIN}",
  "vip": "https://${PREFIX}-vip.${BASE_DOMAIN}",
  "district": "https://${PREFIX}-dms.${BASE_DOMAIN}",
  "report": "https://${PREFIX}-report.${BASE_DOMAIN}",
  "cleaner": "https://${PREFIX}-wecom.${BASE_DOMAIN}",
  "nss": "https://${PREFIX}-nss.${BASE_DOMAIN}",
  "contacts": "https://${PREFIX}-contacts.${BASE_DOMAIN}",
  "groups": "https://${PREFIX}-groups.${BASE_DOMAIN}",
  "lanclaw": "https://${PREFIX}-lanclaw.${BASE_DOMAIN}",
  "mcp": "https://${PREFIX}-mcp.${BASE_DOMAIN}/docs",
  "store_map": "https://${PREFIX}-map.${BASE_DOMAIN}",
  "heatmap": "https://${PREFIX}-heatmap.${BASE_DOMAIN}",
  "website": "${WEBSITE_URL}"
}
EOF

export TZ="Asia/Shanghai"
export MALLOC_ARENA_MAX=2
export LANXIN_REPO_ROOT="$ROOT"
export LANXIN_BRAND_CONFIG="$ROOT/config/oem_brand.json"
export LANXIN_AUTH="demo"
export LANXIN_AUTH_USERBAR="1"
export LANXIN_AUTH_COOKIE_DOMAIN=".${BASE_DOMAIN}"
export LANXIN_AUTH_POLICY_FILE="$ROOT/config/permissions-policy.json"
export LANXIN_AUTH_HUB_URL="https://${PREFIX}.${BASE_DOMAIN}"
export LANXIN_HUB_URL="https://${PREFIX}.${BASE_DOMAIN}"
export LANXIN_PUBLIC_BASE_URL="https://${PREFIX}.${BASE_DOMAIN}"
export LANXIN_MCP_DOC_URL="https://${PREFIX}-mcp.${BASE_DOMAIN}/docs"
export LANXIN_AUTH_SSO_SECRET="${LANXIN_AUTH_SSO_SECRET:-lanxin-smart-retention-cf-demo-sso-secret-2026-32bytes}"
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
export LANXIN_MCP_RESOURCE_URL="https://${PREFIX}-mcp.${BASE_DOMAIN}/mcp"
export LANXIN_MCP_ISSUER="https://${PREFIX}-mcp.${BASE_DOMAIN}"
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

start_svc() {
  local name="$1"
  local dir="$2"
  shift 2
  (
    cd "$dir"
    exec "$@" >/tmp/logs/"${name}".log 2>&1
  ) &
}

echo "[lanxin-demo] Starting all 11 Python services..."
start_svc hub      "$ROOT/services/hub"      python app.py --host 127.0.0.1 --port 9004
start_svc contacts "$ROOT/services/contacts" python -m lanxin_contacts.web --host 127.0.0.1 --port 9015 --db "$ROOT/services/contacts/data/contacts.sqlite3" --export "$ROOT/services/contacts/data/store_directory.json"
start_svc groups   "$ROOT/services/groups"   python -m lanxin_groups.web --host 127.0.0.1 --port 9016 --db "$ROOT/services/groups/data/groups.sqlite3" --export "$ROOT/services/groups/data/store_groups.json"
start_svc lanclaw  "$ROOT/services/lanclaw"  python -m lanclaw.web --host 127.0.0.1 --port 9017
start_svc dms_sync "$ROOT/services/dms-sync" python scripts/web_console.py --host 127.0.0.1 --port 9003
start_svc reportdb "$ROOT/services/dms-sync" python -m reportdb.webapp --host 127.0.0.1 --port 9013 --db "$ROOT/services/dms-sync/data/reportdb.sqlite3"
start_svc mcp      "$ROOT/services/mcp"      uvicorn lanxin_mcp.server:create_app --factory --host 127.0.0.1 --port 9014
start_svc accident "$ROOT/apps/accident"     python scripts/web_console.py --host 127.0.0.1 --port 9000
start_svc vip      "$ROOT/apps/vip"          python scripts/web_console.py --host 127.0.0.1 --port 9002
start_svc nss      "$ROOT/apps/nss"          python app.py --host 127.0.0.1 --port 9005
start_svc wecom    "$ROOT/apps/wecom"        python app.py --host 127.0.0.1 --port 5001

# Wait until all 11 TCP ports accept connections (max 25s) before opening port 8080
python - <<'PY'
import socket, time
ports = [9004, 9013, 9014, 9015, 9016, 9017, 9000, 9002, 9003, 9005, 5001]
deadline = time.monotonic() + 25.0
ready = set()
while time.monotonic() < deadline and len(ready) < len(ports):
    for p in ports:
        if p in ready:
            continue
        try:
            with socket.create_connection(("127.0.0.1", p), timeout=0.3):
                ready.add(p)
        except OSError:
            pass
    if len(ready) < len(ports):
        time.sleep(0.2)
missing = [p for p in ports if p not in ready]
print(f"[lanxin-demo] Ready ports: {len(ready)}/{len(ports)}; missing={missing}", flush=True)
PY

echo "[lanxin-demo] Launching nginx reverse proxy on :8080..."
exec nginx -g "daemon off;"
