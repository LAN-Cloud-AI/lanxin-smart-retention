#!/usr/bin/env bash
# 优雅停止兰芯智能保客全部本地演示服务
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_DIR="$ROOT/.runtime/pids"

if [[ ! -d "$PID_DIR" ]]; then
  echo "[stop] No running demo pids found."
  exit 0
fi

for f in "$PID_DIR"/*.pid; do
  [[ -e "$f" ]] || continue
  pid="$(cat "$f" 2>/dev/null || true)"
  name="$(basename "$f" .pid)"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    echo "[stop] Stopped $name (pid $pid)"
  fi
  rm -f "$f"
done
echo "[stop] All Lanxin Smart Retention demo services stopped."
