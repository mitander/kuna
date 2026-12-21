#!/usr/bin/env bash
# Provision client tools and dependencies inside the pinned ripgrep checkout.

set -euo pipefail

export PATH="$HOME/.cargo/bin:$PATH"
export RUSTUP_TOOLCHAIN=1.98.0
export CARGO_BUILD_JOBS=4
export CARGO_TERM_COLOR=never

fail() {
  printf 'failed   setup-client.sh\n  %s\n' "$1" >&2
  exit "$2"
}

if [[ -z ${KUNA_ARTIFACT_DIR:-} ]]; then
  fail 'Set KUNA_ARTIFACT_DIR to the artifact directory.' 1
fi
export KUNA_ARTIFACT_DIR
mkdir -p "$KUNA_ARTIFACT_DIR" .cache-client-tools

if (($#)); then
  fail 'This script accepts no arguments.' 2
fi

curl --fail --location --silent --show-error --max-time 120 \
  https://github.com/mozilla/sccache/releases/download/v0.18.0/sccache-v0.18.0-x86_64-unknown-linux-musl.tar.gz \
  -o .cache-client-tools/sccache.tar.gz
printf '%s  %s\n' 45f1447fbe231e3037bde351ef70677dd212216c8d62ae7ca409fecc4d6acc89 \
  .cache-client-tools/sccache.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/sccache.tar.gz -C .cache-client-tools
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"

{
  git rev-parse HEAD
  git status --short
  sha256sum Cargo.lock
  rustc -vV
  cargo -vV
  "$SCCACHE_BINARY" --version
  python3 --version
  uname -srvmo
  getconf _NPROCESSORS_ONLN
} >"$KUNA_ARTIFACT_DIR/client-versions.txt"

# This is ripgrep's lockfile, not the server workspace's.
cargo fetch --locked >"$KUNA_ARTIFACT_DIR/client-fetch.log" 2>&1
