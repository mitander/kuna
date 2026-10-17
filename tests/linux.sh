#!/usr/bin/env bash
# Linux x86-64 qualification from a fresh Kuna checkout. No service installation.
set -euo pipefail
root=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
[[ "$(uname -s)-$(uname -m)" == Linux-x86_64 ]] || { echo 'Linux x86-64 required' >&2; exit 1; }
lane=${1:-all}
[[ $# -le 1 && "$lane" =~ ^(all|client|bench)$ ]] || { echo 'expected all, client or bench' >&2; exit 1; }
: "${INFRA_ARTIFACT_DIR:?set an artifact directory}"
INFRA_ARTIFACT_DIR=$(mkdir -p "$INFRA_ARTIFACT_DIR" && cd "$INFRA_ARTIFACT_DIR" && pwd)
export INFRA_ARTIFACT_DIR
export PATH="$HOME/.cargo/bin:$PATH"
export PYTHONDONTWRITEBYTECODE=1
export CARGO_TERM_COLOR=never
mkdir -p .build

cargo fetch --locked > "$INFRA_ARTIFACT_DIR/bootstrap.log" 2>&1
cargo xtask setup > "$INFRA_ARTIFACT_DIR/setup.log" 2>&1
cargo xtask ci > "$INFRA_ARTIFACT_DIR/ci.log" 2>&1
cargo xtask native > "$INFRA_ARTIFACT_DIR/native.log" 2>&1
IFS= read -r KUNA_BINARY < .build/binary-path
export KUNA_BINARY
cp "$KUNA_BINARY" "$INFRA_ARTIFACT_DIR/kuna"
sha256sum "$KUNA_BINARY" > "$INFRA_ARTIFACT_DIR/binary-sha256.txt"
"$KUNA_BINARY" explore 7 1000 > "$INFRA_ARTIFACT_DIR/replay.json"
"$KUNA_BINARY" explore 7 1000 > .build/replay-again.json
cmp "$INFRA_ARTIFACT_DIR/replay.json" .build/replay-again.json
{
  printf '%s\n' Cargo.toml Cargo.lock build.rs rust-toolchain.toml rustfmt.toml rustfmt-nightly.toml dprint.json ruff.toml .cargo/config.toml xtask/Cargo.toml
  find src xtask/src tests -type f
} | LC_ALL=C sort | xargs sha256sum > "$INFRA_ARTIFACT_DIR/source-sha256.txt"
{
  rustc -vV
  cargo -vV
  python3 --version
  uname -srvmo
  getconf _NPROCESSORS_ONLN
  wc -c < "$KUNA_BINARY"
} > "$INFRA_ARTIFACT_DIR/versions.txt"

if [[ "$lane" == all || "$lane" == client ]]; then
  fixture="$root/.build/client-fixture"
  [[ ! -e "$fixture" ]] || { echo 'client fixture already exists, use a fresh owned checkout' >&2; exit 1; }
  git clone --quiet --depth 1 --branch 15.2.0 https://github.com/BurntSushi/ripgrep.git "$fixture"
  (
    cd "$fixture"
    [[ "$(git rev-parse HEAD)" == e89fff89ac9af12e8d4ce9d5fd07beb408ca730f ]] || { echo 'fixture identity mismatch' >&2; exit 1; }
    printf '%s  Cargo.lock\n' 7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check
    bash "$root/tests/setup-client.sh"
  )
fi
if [[ "$lane" == all || "$lane" == bench ]]; then
  python3 "$root/tests/benchmark.py"
fi
