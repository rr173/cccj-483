#!/usr/bin/env bash
# Start the work-order table and both device processes as independent OS processes.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/runtime/manual"
LOG_DIR="$RUNTIME/logs"
mkdir -p "$LOG_DIR"

WO_PORT="${WO_PORT:-18080}"
A_PORT="${A_PORT:-18081}"
B_PORT="${B_PORT:-18082}"
PYTHON="${PYTHON:-python3}"

start_service() {
  local name="$1"
  local pidfile="$RUNTIME/$name.pid"
  local logfile="$LOG_DIR/$name.log"
  shift
  if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    echo "$name already running (pid $(cat "$pidfile"))"
    return 0
  fi
  PYTHONPATH="$ROOT" nohup "$PYTHON" -m flocklab.server "$@" \
    >"$logfile" 2>&1 &
  echo $! >"$pidfile"
  echo "started $name pid=$! log=$logfile"
}

start_service workorder --role workorder --db "$RUNTIME/workorder.db" \
  --host 127.0.0.1 --port "$WO_PORT"

start_service device-a --role device --db "$RUNTIME/device_a.db" \
  --host 127.0.0.1 --port "$A_PORT" \
  --device-config "$ROOT/configs/device_a.json" \
  --workorder-url "http://127.0.0.1:$WO_PORT"

start_service device-b --role device --db "$RUNTIME/device_b.db" \
  --host 127.0.0.1 --port "$B_PORT" \
  --device-config "$ROOT/configs/device_b.json" \
  --workorder-url "http://127.0.0.1:$WO_PORT"

sleep 1
WO_PORT="$WO_PORT" A_PORT="$A_PORT" B_PORT="$B_PORT" "$PYTHON" - <<'PY'
import json
import os
import urllib.request
for name, port in [("workorder", int(os.environ["WO_PORT"])),
                   ("device-a", int(os.environ["A_PORT"])),
                   ("device-b", int(os.environ["B_PORT"]))]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            data = json.loads(r.read())
        print(name, "healthy", data["role"], data["db"])
    except Exception as exc:
        print(name, "NOT HEALTHY", exc)
PY

echo
echo "Work order: http://127.0.0.1:${WO_PORT}"
echo "Device A:   http://127.0.0.1:${A_PORT} (DEV-A, R0)"
echo "Device B:   http://127.0.0.1:${B_PORT} (DEV-B, R90)"
echo "Stop with: $ROOT/scripts/stop_services.sh"
echo "Automated scenario: python3 $ROOT/run_example.py"
