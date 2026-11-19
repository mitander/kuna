# Try Kuna with sccache

Point sccache's WebDAV backend at Kuna and run the same compilation twice. The useful signal is a
**compiler cache hit after removing the target directory**, not Cargo reporting an unchanged target.
This trial uses one compiler, checkout path and set of flags.

## Connect sccache

Start the [loopback server](../README.md#start-kuna). In the Kuna checkout, use
[sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) built with
[WebDAV support](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md). Stop your existing
local sccache daemon with `sccache --stop-server` before changing settings.

```sh
export SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:8080
export SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1
export SCCACHE_WEBDAV_RW_MODE=READ_WRITE
export RUSTC_WRAPPER=sccache
export CARGO_INCREMENTAL=0

sccache --start-server
sccache --show-stats
```

The cache location should be WebDAV. `rust-ci/v1` is part of the route, not an arbitrary namespace.
Disable other backends and multilevel caching for this trial so hits can only come from Kuna.

## Check compiler reuse

Use a separate target directory so `cargo clean` doesn't remove the build used by the running
server:

```sh
export CARGO_TARGET_DIR=$(mktemp -d)

cargo build --locked --release --package kuna-server --bin kuna
cargo clean
sccache --zero-stats
cargo build --locked --release --package kuna-server --bin kuna
sccache --show-stats
```

The first build populates a fresh cache. The second has no Cargo output to reuse, but sccache can
restore eligible compilations from Kuna. Linking still runs. Binaries and procedural macros are
among [sccache's Rust exceptions](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md).

```sh
sccache --stop-server
```

A hit at one checkout path doesn't imply a hit on another worker. sccache includes compiler-visible
paths and settings in its keys. Kuna doesn't rewrite them. The
[client qualification tests](testing/client-qualification.md) compare complete outputs against each
worker's own uncached references.

### Use the protected gateway

For multiple machines, [configure nginx](protected-access.md) and use the **cache** HTTPS endpoint,
not the operator listener. Supply `SCCACHE_WEBDAV_USERNAME` and `SCCACHE_WEBDAV_PASSWORD` privately
through the client environment. Don't put passwords in URLs, command arguments or source. Keep
certificate verification on. For a private CA, set `SSL_CERT_FILE` to its public certificate, never
its private key. Restart the owned sccache daemon after changing settings.

Use `READ_WRITE` for a writer and `READ_ONLY` for a reader. Read-only mode skips the startup write
probe. On a miss the reader compiles locally without populating the cache. Version 0.18.0 counts
these local write refusals as `cache_write_errors`, not successful writes. Writer credentials allow
replacement of **any** entry, including another CI job's compiler output. There's no per-tenant
isolation.

The integration is experimental. An unavailable backend can delay lookups throughout a build or
prevent sccache startup. Direct sccache hasn't met the
[five-second additional whole-build allowance](DESIGN.md#whole-build-outage-allowance). TLS and a
server-side request deadline don't bound repeated client waits or qualify an installed service.
