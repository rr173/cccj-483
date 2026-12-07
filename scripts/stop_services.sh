#!/usr/bin/env bash
# Stop the three processes started by start_services.sh using their PID files.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/runtime/manual"

for name in device-b device-a workorder; do
  pidfile="$RUNTIME/$name.pid"
  if [[ -f "$pidfile" ]]; then
    pid="$(cat "$pidfile")"
    if kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do
        if ! kill -0 "$pid" 2>/dev/null; then break; fi
        sleep 0.25
      done
      if kill -0 "$pid" 2>/dev/null; then
        kill -KILL "$pid" 2>/dev/null || true
      fi
      echo "stopped $name pid=$pid"
    else
      echo "$name pid=$pid not running"
    fi
    rm -f "$pidfile"
  else
    echo "$name pid file not found"
  fi
done
