#!/usr/bin/env bash
# Run from the pinned ripgrep checkout with both research directories copied in.
set -euo pipefail
design=$(cd -- "$(dirname -- "$0")" && pwd)
[[ "$(git rev-parse HEAD)" == e89fff89ac9af12e8d4ce9d5fd07beb408ca730f ]] || {
  echo 'Run inside the pinned ripgrep 15.2.0 fixture checkout' >&2
  exit 1
}
printf '%s  Cargo.lock\n' 7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check
: "${INFRA_ARTIFACT_DIR:?set an evidence directory}"
mkdir -p "$INFRA_ARTIFACT_DIR" .toolchains
curl --fail --location --silent --show-error --max-time 120 \
  https://ziglang.org/download/0.16.0/zig-x86_64-linux-0.16.0.tar.xz \
  -o .toolchains/zig.tar.xz
printf '%s  %s\n' 70e49664a74374b48b51e6f3fdfbf437f6395d42509050588bd49abe52ba3d00 \
  .toolchains/zig.tar.xz | sha256sum --check
tar -xf .toolchains/zig.tar.xz -C .toolchains
export ZIG="$PWD/.toolchains/zig-x86_64-linux-0.16.0/zig"
export PYTHONDONTWRITEBYTECODE=1
TIMEFORMAT='real_seconds %R user_seconds %U system_seconds %S'
{ time bash "$design/check.sh"; } > "$INFRA_ARTIFACT_DIR/check-cold.log" 2>&1
{ time bash "$design/check.sh"; } > "$INFRA_ARTIFACT_DIR/check-warm.log" 2>&1
"$ZIG" build --prefix "$PWD/.build" native > "$INFRA_ARTIFACT_DIR/native.log" 2>&1
cp .build/replay.json "$INFRA_ARTIFACT_DIR/replay.json"
export STUVA_BINARY="$PWD/.build/bin/stuva-prototype"
sha256sum "$STUVA_BINARY" build.zig .zigversion "$design"/*.zig "$design"/*.py "$design"/*.sh "$design"/snapshots/*.json > "$INFRA_ARTIFACT_DIR/source-sha256.txt"
export CACHE_CLIENT_RUNNER="$design/native_experiment.py"
bash "$design/../cache-client/setup.sh"
