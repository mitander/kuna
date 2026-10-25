#!/usr/bin/env bash
# Provision comparison tools locally in the owned ripgrep checkout.

set -euo pipefail

# Validate inputs and prepare the tool directory.
if (($#)); then
  printf 'setup-comparison.sh accepts no arguments\n' >&2
  exit 2
fi

: "${KUNA_ARTIFACT_DIR:?set the parent Linux evidence directory}"
mkdir -p .cache-client-tools

# Download and verify the dufs binary release.
curl --fail --location --silent --show-error --max-time 120 \
  https://github.com/sigoden/dufs/releases/download/v0.47.0/dufs-v0.47.0-x86_64-unknown-linux-musl.tar.gz \
  -o .cache-client-tools/dufs.tar.gz
printf '%s  %s\n' c715c44b195f6133ca0f47e6fdc8d6015ec64b7fd9ac8e1c578ca23a92206aa4 \
  .cache-client-tools/dufs.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/dufs.tar.gz -C .cache-client-tools

# Download and verify Redis sources.
curl --fail --location --silent --show-error --max-time 120 \
  https://download.redis.io/releases/redis-8.10.2.tar.gz -o .cache-client-tools/redis.tar.gz
printf '%s  %s\n' b9ffee226b5eecdba98a679260dad764b2a4ebd90dce4ad5ac9e9f3eef9c02b3 \
  .cache-client-tools/redis.tar.gz | sha256sum --check
tar -xzf .cache-client-tools/redis.tar.gz -C .cache-client-tools

# Build the Redis server and CLI together.
# Use one src make invocation to avoid competing builds from parallel top-level goals.
GIT_CEILING_DIRECTORIES="$PWD/.cache-client-tools" \
  make -C .cache-client-tools/redis-8.10.2/src -j 4 MALLOC=libc BUILD_TLS=no OPTIMIZATION=-O2 \
  redis-server redis-cli >"$KUNA_ARTIFACT_DIR/comparison-tools.log" 2>&1

# Record tool versions and checksums.
dufs_binary="$PWD/.cache-client-tools/dufs"
redis_binary="$PWD/.cache-client-tools/redis-8.10.2/src/redis-server"
redis_cli_binary="$PWD/.cache-client-tools/redis-8.10.2/src/redis-cli"

{
  "$dufs_binary" --version
  "$redis_binary" --version
  sha256sum .cache-client-tools/dufs.tar.gz .cache-client-tools/redis.tar.gz \
    "$dufs_binary" "$redis_binary" "$redis_cli_binary"
} >"$KUNA_ARTIFACT_DIR/comparison-tools.txt"

# Retain binaries with the qualification evidence.
mkdir -p "$KUNA_ARTIFACT_DIR/comparison-binaries"
cp "$dufs_binary" "$redis_binary" "$redis_cli_binary" "$SCCACHE_BINARY" \
  "$KUNA_ARTIFACT_DIR/comparison-binaries/"
