#!/usr/bin/env bash
# Run inside the pinned ripgrep 15.2.0 checkout. No host installation or services.
set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"
export RUSTUP_TOOLCHAIN=1.98.0
export CARGO_BUILD_JOBS=4
export CARGO_TERM_COLOR=never
experiment_dir=$(cd -- "$(dirname -- "$0")" && pwd)
: "${INFRA_ARTIFACT_DIR:=$PWD/cache-client-evidence}"
export INFRA_ARTIFACT_DIR
mkdir -p "$INFRA_ARTIFACT_DIR" .cache-client-tools

curl --fail --location --silent --show-error --max-time 120 \
  https://github.com/mozilla/sccache/releases/download/v0.18.0/sccache-v0.18.0-x86_64-unknown-linux-musl.tar.gz \
  -o .cache-client-tools/sccache.tar.gz
printf '%s  %s\n' 45f1447fbe231e3037bde351ef70677dd212216c8d62ae7ca409fecc4d6acc89 \
  .cache-client-tools/sccache.tar.gz | sha256sum --check
curl --fail --location --silent --show-error --max-time 120 \
  https://downloads.rclone.org/v1.75.2/rclone-v1.75.2-linux-amd64.zip \
  -o .cache-client-tools/rclone.zip
printf '%s  %s\n' 349ac8fba6ff65d6247043f1750cdcb518ec5d500ef91463a10d37c0ccdf3702 \
  .cache-client-tools/rclone.zip | sha256sum --check
tar -xzf .cache-client-tools/sccache.tar.gz -C .cache-client-tools
unzip -q -o .cache-client-tools/rclone.zip -d .cache-client-tools
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
export RCLONE_BINARY="$PWD/.cache-client-tools/rclone-v1.75.2-linux-amd64/rclone"
{
  git rev-parse HEAD
  git status --short
  sha256sum Cargo.lock "$experiment_dir"/*.py "$experiment_dir/setup.sh"
  rustc -vV
  cargo -vV
  "$SCCACHE_BINARY" --version
  "$RCLONE_BINARY" version
  python3 --version
  uname -srvmo
  getconf _NPROCESSORS_ONLN
} > "$INFRA_ARTIFACT_DIR/versions.txt"
# Fetch dependencies before all timed offline builds.
cargo fetch --locked > "$INFRA_ARTIFACT_DIR/fetch.log" 2>&1
# The default retains the original experiment. Candidate lanes reuse its setup
# and Experiment owner, with a separate conformance oracle.
python3 "${CACHE_CLIENT_RUNNER:-$experiment_dir/run.py}"
