#!/usr/bin/env bash
# Repeatable frame-booking (压框预约/搬框排程) end-to-end example for FlockLab.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT/run_frame_example.py" "$@"
