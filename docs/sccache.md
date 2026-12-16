# Use Kuna with sccache

Build twice with the same compiler, checkout path and flags. Between builds, take away Cargo's local
outputs. If the second build reports compiler cache hits, you know sccache restored work that Cargo
couldn't reuse on its own.

> [!WARNING]
> This integration is experimental. An unavailable backend can prevent sccache startup. Repeated
> lookup timeouts can exceed the
> [five-second whole-build outage allowance](DESIGN.md#whole-build-outage-allowance).

## Connect sccache

Start the [loopback server](../README.md#start-kuna) with a fresh store. In another terminal at the
repository root, use [sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) with
[WebDAV support](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md). If you already run
a local daemon, stop it with `sccache --stop-server` before changing settings.

Use a clean shell and configuration with no credentials, other backends or multilevel caching. This
trial uses plain HTTP and needs no password. A second backend would also make it hard to tell where
a hit came from.

```sh
unset SCCACHE_WEBDAV_USERNAME SCCACHE_WEBDAV_PASSWORD
export SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:8080
export SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1
export SCCACHE_WEBDAV_RW_MODE=READ_WRITE
export RUSTC_WRAPPER=sccache
export CARGO_INCREMENTAL=0

sccache --start-server
sccache --show-stats
```

Check that the reported cache location is WebDAV. Keep `rust-ci/v1` even for non-Rust artifacts.
It's part of [Kuna's object route](DESIGN.md#http-protocol).

## Check compiler reuse

Use a separate target directory so `cargo clean` doesn't remove the build used by the running
server. Stop if any command fails:

```sh
CARGO_TARGET_DIR=$(mktemp -d)
export CARGO_TARGET_DIR

cargo build --locked --release --package kuna-server --bin kuna
cargo clean
sccache --zero-stats
cargo build --locked --release --package kuna-server --bin kuna
sccache --show-stats
```

Check `Cache hits` for the second build. The first build populated the cache, and `cargo clean`
removed the local outputs. Linking still runs. Binaries and procedural macros are among
[sccache's Rust exceptions](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md). Stop the
daemon when you're done:

```sh
sccache --stop-server
```

A hit shows reuse. Did it save time? In [one trial](DESIGN.md#why-sccache-remains-experimental),
every eligible compilation hit and the full CI run still wasn't faster. Compare the whole build with
an uncached one, and
[check the outputs](testing/client-qualification.md#compare-outputs-and-observe-startup) too.

If a second worker gets misses, check compiler-visible paths as well as flags. sccache includes
paths in its keys, so two checkouts of the same commit can miss each other.

## Use the protected gateway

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
