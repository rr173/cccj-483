#!/usr/bin/env bash
# Repeatable cut-and-assemble (裁拼) end-to-end example for FlockLab.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT/run_cutting_example.py" "$@"
