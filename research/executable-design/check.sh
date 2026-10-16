#!/usr/bin/env bash
# Optional research reproduction wrapper around the ordinary maintained Cargo gate.
set -euo pipefail
cd -- "$(dirname -- "$0")/../.."
cargo xtask ci
IFS= read -r candidate < .build/candidate-path
"$candidate" explore 7 1000 > .build/replay.json
"$candidate" explore 7 1000 > .build/replay-again.json
cmp .build/replay.json .build/replay-again.json
bash -n research/cache-client/setup.sh research/executable-design/check.sh research/executable-design/linux.sh
