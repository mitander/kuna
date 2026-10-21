#!/usr/bin/env bash
# Run inside the pinned ripgrep checkout. No host installation or services.
set -euo pipefail
export PATH="$HOME/.cargo/bin:$PATH"
export RUSTUP_TOOLCHAIN=1.98.0
export CARGO_BUILD_JOBS=4
export CARGO_TERM_COLOR=never
fixture_tools=$(cd -- "$(dirname -- "$0")" && pwd)
: "${KUNA_ARTIFACT_DIR:?set an artifact directory}"
export KUNA_ARTIFACT_DIR
mkdir -p "$KUNA_ARTIFACT_DIR" .cache-client-tools
identity_name=client
case "${1:-client}" in comparison-*) identity_name=comparison-client ;; esac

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
  sha256sum Cargo.lock "$fixture_tools"/*.py "$fixture_tools/setup-client.sh"
  rustc -vV
  cargo -vV
  "$SCCACHE_BINARY" --version
  python3 --version
  uname -srvmo
  getconf _NPROCESSORS_ONLN
} > "$KUNA_ARTIFACT_DIR/$identity_name-versions.txt"
cargo fetch --locked > "$KUNA_ARTIFACT_DIR/$identity_name-fetch.log" 2>&1
case "${1:-client}" in
  comparison-baseline|comparison-all)
    bash "$fixture_tools/setup-comparison.sh" --phase "${1#comparison-}"
    ;;
  client)
    python3 "$fixture_tools/client.py" --mode trace
    KUNA_ARTIFACT_DIR="$KUNA_ARTIFACT_DIR/direct" \
      python3 "$fixture_tools/client.py" --mode direct --repetitions 3
    ;;
  reuse)
    python3 "$fixture_tools/client_reuse.py"
    KUNA_ARTIFACT_DIR="$KUNA_ARTIFACT_DIR/direct" \
      python3 "$fixture_tools/client.py" --mode direct
    ;;
  history)
    python3 "$fixture_tools/client.py" --mode trace
    KUNA_ARTIFACT_DIR="$KUNA_ARTIFACT_DIR/history" \
      python3 "$fixture_tools/client_history.py" --repetitions 2
    ;;
  *) printf 'unknown client lane: %s\n' "$1" >&2; exit 2 ;;
esac
