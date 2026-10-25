#!/usr/bin/env bash
# Provision client tools and dependencies inside the pinned ripgrep checkout.

set -euo pipefail

# Configure the pinned Rust build environment.
export PATH="$HOME/.cargo/bin:$PATH"
export RUSTUP_TOOLCHAIN=1.98.0
export CARGO_BUILD_JOBS=4
export CARGO_TERM_COLOR=never

# Validate inputs and prepare tool and evidence directories.
: "${KUNA_ARTIFACT_DIR:?set an artifact directory}"
export KUNA_ARTIFACT_DIR
mkdir -p "$KUNA_ARTIFACT_DIR" .cache-client-tools

if (($#)); then
  printf 'setup-client.sh accepts no arguments\n' >&2
  exit 2
fi

# Download and verify the sccache binary release.
curl --fail --location --silent --show-error --max-time 120 \
  https://github.com/mozilla/sccache/releases/download/v0.18.0/sccache-v0.18.0-x86_64-unknown-linux-musl.tar.gz \
  -o .cache-client-tools/sccache.tar.gz
printf '%s  %s\n' 45f1447fbe231e3037bde351ef70677dd212216c8d62ae7ca409fecc4d6acc89 \
  .cache-client-tools/sccache.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/sccache.tar.gz -C .cache-client-tools
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"

# Record fixture, toolchain and host versions.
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

# Fetch the fixture's locked Rust dependencies.
cargo fetch --locked >"$KUNA_ARTIFACT_DIR/client-fetch.log" 2>&1
