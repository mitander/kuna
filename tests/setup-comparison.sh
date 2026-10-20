#!/usr/bin/env bash
# Run by setup-client.sh inside the test-owned pinned ripgrep checkout. Installs nothing on the host.
set -euo pipefail
fixture_tools=$(cd -- "$(dirname -- "$0")" && pwd)
: "${KUNA_ARTIFACT_DIR:?set the parent Linux evidence directory}"
mkdir -p .cache-client-tools
curl --fail --location --silent --show-error --max-time 120 \
  https://github.com/sigoden/dufs/releases/download/v0.47.0/dufs-v0.47.0-x86_64-unknown-linux-musl.tar.gz \
  -o .cache-client-tools/dufs.tar.gz
printf '%s  %s\n' c715c44b195f6133ca0f47e6fdc8d6015ec64b7fd9ac8e1c578ca23a92206aa4 \
  .cache-client-tools/dufs.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/dufs.tar.gz -C .cache-client-tools
export DUFS_BINARY="$PWD/.cache-client-tools/dufs"
curl --fail --location --silent --show-error --max-time 120 \
  https://download.redis.io/releases/redis-8.10.2.tar.gz -o .cache-client-tools/redis.tar.gz
printf '%s  %s\n' b9ffee226b5eecdba98a679260dad764b2a4ebd90dce4ad5ac9e9f3eef9c02b3 \
  .cache-client-tools/redis.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/redis.tar.gz -C .cache-client-tools
# Build both targets in one src make invocation. Parallel top-level goals would start separate builds.
GIT_CEILING_DIRECTORIES="$PWD/.cache-client-tools" \
  make -C .cache-client-tools/redis-8.10.2/src -j 4 MALLOC=libc BUILD_TLS=no OPTIMIZATION=-O2 \
  redis-server redis-cli > "$KUNA_ARTIFACT_DIR/comparison-tools.log" 2>&1
export REDIS_BINARY="$PWD/.cache-client-tools/redis-8.10.2/src/redis-server"
export REDIS_CLI_BINARY="$PWD/.cache-client-tools/redis-8.10.2/src/redis-cli"
{
  "$DUFS_BINARY" --version
  "$REDIS_BINARY" --version
  sha256sum .cache-client-tools/dufs.tar.gz .cache-client-tools/redis.tar.gz \
    "$DUFS_BINARY" "$REDIS_BINARY" "$REDIS_CLI_BINARY"
} > "$KUNA_ARTIFACT_DIR/comparison-tools.txt"
mkdir -p "$KUNA_ARTIFACT_DIR/comparison-binaries"
cp "$DUFS_BINARY" "$REDIS_BINARY" "$REDIS_CLI_BINARY" "$SCCACHE_BINARY" \
  "$KUNA_ARTIFACT_DIR/comparison-binaries/"
KUNA_ARTIFACT_DIR="$KUNA_ARTIFACT_DIR/comparison" \
  python3 "$fixture_tools/comparison.py" "$@"
