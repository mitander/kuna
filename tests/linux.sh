#!/usr/bin/env bash
# Linux x86-64 qualification from a fresh Kuna checkout. No service installation.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONDONTWRITEBYTECODE=1
exec python3 "$root/tests/linux.py" "$@"
