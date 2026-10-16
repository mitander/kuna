#!/usr/bin/env bash
# Trusted Linux x86-64 qualification, from the Stuva checkout. No service installation.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$root"
[[ "$(uname -s)-$(uname -m)" == Linux-x86_64 ]] || { echo 'Linux x86-64 required' >&2; exit 1; }
: "${INFRA_ARTIFACT_DIR:?set an evidence directory}"
export INFRA_ARTIFACT_DIR
export PATH="$HOME/.cargo/bin:$PATH"
export PYTHONDONTWRITEBYTECODE=1
export CARGO_TERM_COLOR=never
mkdir -p "$INFRA_ARTIFACT_DIR" .build

# Bootstrap the tooling package explicitly. Even the xtask launcher is offline in all check lanes.
cargo fetch --locked > "$INFRA_ARTIFACT_DIR/bootstrap.log" 2>&1
# Explicit setup owns downloads. The deterministic gates below use offline locked resolution.
cargo xtask setup > "$INFRA_ARTIFACT_DIR/setup.log" 2>&1
TIMEFORMAT='real_seconds %R user_seconds %U system_seconds %S'
{ time bash research/executable-design/check.sh; } > "$INFRA_ARTIFACT_DIR/check-cold.log" 2>&1
{ time bash research/executable-design/check.sh; } > "$INFRA_ARTIFACT_DIR/check-warm.log" 2>&1
cargo xtask native > "$INFRA_ARTIFACT_DIR/native.log" 2>&1
cp .build/replay.json "$INFRA_ARTIFACT_DIR/replay.json"
IFS= read -r STUVA_BINARY < .build/candidate-path
export STUVA_BINARY
cp "$STUVA_BINARY" "$INFRA_ARTIFACT_DIR/stuva"
sha256sum "$STUVA_BINARY" > "$INFRA_ARTIFACT_DIR/binary-sha256.txt"
{
  printf '%s\n' Cargo.toml Cargo.lock build.rs rust-toolchain.toml rustfmt.toml dprint.json ruff.toml .cargo/config.toml xtask/Cargo.toml
  find src xtask/src -type f
  printf '%s\n' research/executable-design/*.py research/executable-design/*.sh research/cache-client/*.py research/cache-client/setup.sh
} | LC_ALL=C sort | xargs sha256sum > "$INFRA_ARTIFACT_DIR/source-sha256.txt"
{
  rustc -vV
  cargo -vV
  python3 --version
  uname -srvmo
  getconf _NPROCESSORS_ONLN
  wc -c < "$STUVA_BINARY"
} > "$INFRA_ARTIFACT_DIR/daemon-versions.txt"

# Keep the application package separate from the client's independent Cargo workspace/toolchain.
fixture="$root/.build/client-fixture"
[[ ! -e "$fixture" ]] || { echo 'client fixture already exists, use a fresh owned checkout' >&2; exit 1; }
git clone --quiet --depth 1 --branch 15.2.0 https://github.com/BurntSushi/ripgrep.git "$fixture"
cd "$fixture"
[[ "$(git rev-parse HEAD)" == e89fff89ac9af12e8d4ce9d5fd07beb408ca730f ]] || { echo 'fixture identity mismatch' >&2; exit 1; }
printf '%s  Cargo.lock\n' 7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check
export CACHE_CLIENT_RUNNER="$root/research/executable-design/native_experiment.py"
bash "$root/research/cache-client/setup.sh"
