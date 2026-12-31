#!/usr/bin/env bash
# 同步 BoardUI 设计系统与兰芯云朵品牌资源到全部子系统与空间地图。
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SRC/../.." && pwd)"

TARGETS=(
  "$ROOT/packages/lanxin-auth/lanxin_auth/ds"
  "$ROOT/services/hub/ds"
  "$ROOT/services/contacts/ds"
  "$ROOT/services/groups/ds"
  "$ROOT/services/lanclaw/ds"
  "$ROOT/services/dms-sync/reportdb/assets/ds"
  "$ROOT/services/mcp/lanxin_mcp/ds"
  "$ROOT/apps/accident/static/ds"
  "$ROOT/apps/vip/ds"
  "$ROOT/apps/nss/ds"
  "$ROOT/apps/wecom/ds"
)

BRAND_FILES="logo-white.png logo-white@2x.png logo-blue.png logo-blue@2x.png favicon.ico icon-16.png icon-32.png icon-48.png icon-180.png icon-192.png icon-512.png"

for t in "${TARGETS[@]}"; do
  mkdir -p "$t/brand"
  install -m 644 "$SRC/antd-lite.css" "$t/antd-lite.css"
  install -m 644 "$SRC/cards.js" "$t/cards.js"
  case "$t" in
    */lanxin-auth/*) ;;
    *) install -m 644 "$SRC/linebreak.py" "$t/linebreak.py" ;;
  esac
  install -m 644 "$SRC/feedback.js" "$t/feedback.js"
  install -m 644 "$SRC/sprite.svg" "$t/sprite.svg"
  for f in $BRAND_FILES; do
    if [[ -f "$SRC/brand/$f" ]]; then
      install -m 644 "$SRC/brand/$f" "$t/brand/$f"
    fi
  done
done

BOARDUI_TOKENS="$(sed -n '/^\/\* BEGIN BOARDUI TOKENS \*\/$/,/^\/\* END BOARDUI TOKENS \*\/$/p' "$SRC/antd-lite.css")"
for site in "$ROOT/services/dms-sync/app/static" "$ROOT/maps/store-map" "$ROOT/maps/top30-heatmap"; do
  [[ -d "$site" ]] || continue
  mkdir -p "$site/assets/brand"
  if [[ -n "$BOARDUI_TOKENS" ]]; then
    printf '%s\n' "$BOARDUI_TOKENS" > "$site/assets/boardui-tokens.css"
  fi
  for f in logo-blue.png logo-blue@2x.png favicon.ico; do
    if [[ -f "$SRC/brand/$f" ]]; then
      install -m 644 "$SRC/brand/$f" "$site/assets/brand/$f"
    fi
  done
done

# 子系统自带的独立品牌目录（模板直接引用 /static/brand/*）
for legacy in "$ROOT/apps/accident/static/brand" "$ROOT/apps/wecom/static/brand" "$ROOT/services/dms-sync/static/brand"; do
  [[ -d "$legacy" ]] || continue
  for f in $BRAND_FILES; do
    if [[ -f "$SRC/brand/$f" ]]; then
      install -m 644 "$SRC/brand/$f" "$legacy/$f"
    fi
  done
done

echo "Design system & brand assets synced."
