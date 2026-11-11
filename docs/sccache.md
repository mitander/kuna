# Try Kuna with sccache

Kuna's experimental sccache integration is intended for self-hosted, disk-backed sharing among
trusted builders. A trusted builder populates the cache. Other authorized builders or developers
consume applicable entries with read-only access, or populate it too if trusted as writers.

Start the loopback server using [README](../README.md#start-kuna), then follow this guide from a
second terminal in the Kuna checkout. This local trial demonstrates compiler reuse through the
existing WebDAV integration. It doesn't qualify an installed shared service or bounded fallback
during an outage.

## Connect sccache

Install [sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) with WebDAV
support. Stop any existing local daemon with `sccache --stop-server` before changing its settings.

sccache chooses cache keys and decides which compiler work can be reused. Its
[existing WebDAV support](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) handles
uploads and downloads. Kuna publishes complete bytes and accounts for their storage without
unpacking compiler archives. No additional client or relay is needed.

```sh
export SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:8080
export SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1
export SCCACHE_WEBDAV_RW_MODE=READ_WRITE
export RUSTC_WRAPPER=sccache
export CARGO_INCREMENTAL=0

sccache --start-server
sccache --show-stats
```

Check that the statistics name WebDAV as the cache location. The compatibility route requires the
`rust-ci/v1` prefix. Use only this backend for the trial, without another backend or multilevel
chain that could supply a hit.

### Use the protected gateway

In the intended shared topology, builders reach nginx over HTTPS. nginx owns TLS and authorization
and forwards cache requests to Kuna's private data Unix socket. Running this route adds gateway,
certificate and credential maintenance to operating Kuna.

After [configuring the protected gateway](protected-access.md), point `SCCACHE_WEBDAV_ENDPOINT` at
the HTTPS cache listener, not the operator listener. Supply `SCCACHE_WEBDAV_USERNAME` and
`SCCACHE_WEBDAV_PASSWORD` privately in the client environment. Never put a password in the endpoint
URL, command arguments or source.

Use writer credentials with `SCCACHE_WEBDAV_RW_MODE=READ_WRITE` and reader credentials with
`SCCACHE_WEBDAV_RW_MODE=READ_ONLY`. The read-only mode skips sccache's startup write probe. Reader
misses compile locally without populating the remote cache. sccache 0.18 counts its local read-only
write refusals as cache-write errors on those misses. They are not successful cache writes. Trust
every writer across the whole cache: it can replace any entry, including another builder's result.
Reader/writer roles do not provide per-tenant isolation.

Keep certificate verification enabled. Use a certificate trusted by the client or set
`SSL_CERT_FILE` to the private CA's public certificate file. Do not copy a CA private key to a
client. Stop and restart the owned sccache daemon after changing these settings. TLS and role
separation do not establish installed-service support or bound whole-build outage cost.

## Check compiler reuse

Give the trial its own Cargo target directory. That keeps `cargo clean` away from the build output
used by the running server:

```sh
export CARGO_TARGET_DIR=$(mktemp -d)

cargo build --locked --release --package kuna-server --bin kuna
cargo clean
sccache --zero-stats
cargo build --locked --release --package kuna-server --bin kuna
sccache --show-stats
```

With a fresh store, the first build pays for compilation and uploads cacheable results. Cleaning the
target directory forces Cargo to request compilation again, so the second build can demonstrate
sccache reuse. Check its cache-hit statistics. An unchanged Cargo output isn't evidence of a cache
hit.

Not every Rust compilation is cacheable. Binaries and procedural macros are among sccache's
exceptions, and linking still runs. See
[sccache's Rust caveats](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md) for the other
requirements.

When you're finished, stop the local daemon:

```sh
sccache --stop-server
```

## Interpret the trial

A warm rebuild demonstrates reuse for those compiler-visible inputs on that worker, not hits for the
next worker. sccache's keys depend on compiler-visible paths and settings, so identical source at a
different checkout path need not reuse the same entries. Kuna does not rewrite those keys. This
trial doesn't establish correct output for arbitrary workloads. The
[client qualification guide](testing/client-qualification.md) checks independent outputs,
worker-root behavior, restart and failures.

Backend outages can delay or fail a build. The released client hasn't met Kuna's
[five-second additional whole-build allowance](DESIGN.md#whole-build-outage-allowance). A server
request deadline doesn't bound repeated client waits. The integration remains experimental while
that and the installed-route requirements are unresolved.
