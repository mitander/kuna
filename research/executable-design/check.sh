#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")/../.."
zig=${ZIG:-zig}
[[ "$($zig version)" == 0.16.0 ]] || { echo 'Zig 0.16.0 required' >&2; exit 1; }
"$zig" build --prefix "$PWD/.build" check
.build/bin/stuva-replay 7 1000 > .build/replay.json
.build/bin/stuva-replay 7 1000 > .build/replay-again.json
cmp .build/replay.json .build/replay-again.json
bash -n research/cache-client/setup.sh research/executable-design/linux.sh
