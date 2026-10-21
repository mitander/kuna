# Kuna

Kuna is a self-hosted build-cache server. [sccache](https://github.com/mozilla/sccache) stores
compiler results here and reuses them in later clean builds. The goal is fast service from a full
cache, predictable resource use and straightforward operation.

Kuna supports the [WebDAV requests](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md)
used by sccache and stores results in ordinary files. sccache chooses the keys and decides when to
reuse a result. Kuna stores the bytes without unpacking them.

Uploads become readable only when complete. Kuna verifies stored results before serving them,
enforces storage and entry limits, and provides JSON cache inspection.

> [!WARNING]
> Work in progress. Things may break, and cached results may disappear.
>
> Run only on localhost: there is no auth, so any process can read or modify cahed results.

## Quick start

### Start Kuna

Install [rustup](https://rustup.rs/) for the Rust 1.98.0 compiler selected by
[rust-toolchain.toml](rust-toolchain.toml), then build and run from source:

```sh
git clone https://github.com/mitander/kuna.git
cd kuna

cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

The server stays in the foreground and listens on `127.0.0.1:8080`. The defaults are 256 entry slots
and 1 GiB of logical storage.

Use a new, empty directory you own. Kuna checks for an empty directory on first use and an ownership
marker on later starts. Never point it at valuable data. Ctrl-C stops the server; keep the directory
to reuse its cached results after a restart.

### Connect sccache

Install [sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) with WebDAV
support. If a local sccache daemon is already running, stop it with `sccache --stop-server` before
applying these settings.

In another terminal, from the Kuna repository root:

```sh
export SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:8080
export SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1
export SCCACHE_WEBDAV_RW_MODE=READ_WRITE
export RUSTC_WRAPPER=sccache
export CARGO_INCREMENTAL=0

sccache --start-server
sccache --show-stats
```

Kuna currently requires the `rust-ci/v1` prefix. Check that the reported cache location is WebDAV.
For this example, use a single WebDAV backend without another backend or multilevel chain
configured.

### Try a clean rebuild

Build Kuna through sccache using a temporary Cargo target directory:

```sh
export CARGO_TARGET_DIR=$(mktemp -d)

cargo build --locked --release --package kuna-server --bin kuna
cargo clean
sccache --zero-stats
cargo build --locked --release --package kuna-server --bin kuna
sccache --show-stats
```

The first build populates the cache. Clearing the temporary target directory makes Cargo request
compilation again; look for cache hits in the second build's statistics. The temporary target
directory keeps this example separate from the server's build output.

Some Rust compilations, including binaries and procedural macros, cannot be cached by sccache.
Linking still runs. See
[sccache's Rust caveats](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md) for the full
requirements.

Stop the local sccache daemon when finished:

```sh
sccache --stop-server
```

Kuna requires no client companion beyond sccache. The configuration above does not bound whole-build
outage cost. The
[five-second additional whole-build outage allowance](docs/DESIGN.md#provisional-operating-contract)
remains unqualified with direct sccache.

### Inspect the cache

With [curl](https://curl.se/) installed:

```sh
curl --fail --silent --show-error http://127.0.0.1:8080/_inspect
```

The JSON leaves out keys, paths, credentials and payloads. The
[inspection reference](docs/DESIGN.md#inspection-and-test-control) describes its pages and counters.

## Configuration

Limits apply at startup.

| Setting or limit          | Default                                 |
| ------------------------- | --------------------------------------- |
| `--disk-bytes-max`        | 1 GiB of logical object storage         |
| `--entries-max`           | 256 entry slots                         |
| `--core-pool-bytes-max`   | 64 MiB for the three Core pool payloads |
| Maximum object body       | 64 MiB                                  |
| Absolute request lifetime | 10 seconds                              |
| Concurrent connections    | 16                                      |

To give the same cache more entry slots, stop Kuna and restart it in the original terminal:

```sh
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080 \
  --entries-max 1024 --disk-bytes-max 1073741824
```

Entry slots and bytes are independent limits. Under pressure, admission may evict an unpinned entry
or reject an upload when sufficient capacity cannot be obtained.

The storage budget includes object envelopes, private reservations, retired values held by readers
and garbage awaiting cleanup. Filesystem blocks, directories, inodes and journals need extra space.
The Core pool ceiling is not a process-RAM limit.

Reducing limits can discard cached results or prevent startup. See
[budgets and startup settings](docs/DESIGN.md#protocol-and-resource-budget) for validation rules and
shrinking-store behavior.

## Development

Contributor checks need [Python 3.10+](https://www.python.org/downloads/) and
[Node.js 22+](https://nodejs.org/) for the pinned Python type checker. The Python fixtures use the
standard library. Neither tool is a client or server runtime dependency.

Bootstrap a fresh checkout from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
```

Setup fetches locked dependencies and provisions the pinned tools. It leaves shell configuration and
services alone. Checks run offline and report missing tools rather than downloading them. Stock
Cargo commands retain their usual meanings.

Every push and pull request runs CI and native tests on Linux/macOS. A tip subject starting with
`qualify:` also requests the four long Linux qualification lanes in parallel. Manual workflow runs
always request full qualification. Ordinary green CI is not a qualification result. See
[hosted CI](docs/TESTING.md#hosted-ci) for selection, completion requirements and retained results.

| Command                                         | Purpose                                                             |
| ----------------------------------------------- | ------------------------------------------------------------------- |
| `cargo xtask fmt`                               | Format Rust, Python and documentation                               |
| `cargo xtask python-check`                      | Check selected Python lints and strict types                        |
| `cargo xtask ci`                                | Check formatting, lints, types, docs, tests and release compilation |
| `cargo xtask native`                            | Test real storage and loopback sockets with the built executable    |
| `cargo xtask qualify client reuse --output DIR` | Run selected Linux client suites with shared preparation            |
| `cargo xtask experiment history --output DIR`   | Run the complete Linux build-history experiment                     |
| `cargo xtask verify DIR --expect client reuse`  | Check saved observations without rerunning workloads                |
| `cargo test --locked -p kuna-core`              | Work on policy without compiling the server                         |

The simulator exercises the same Engine private-write coordination and Core as the server, checking
values and resource ownership against an independent model. Publication/read/eviction coordination
and real disk workers remain unimplemented:

```sh
cargo xtask explore -- --seed 7 --events 1000
```

## Documentation

- [Design](docs/DESIGN.md): storage, resource limits and protocol behavior.
- [Testing](docs/TESTING.md): checks, simulation and client qualification.
- [Style](STYLE.md): Rust conventions and caller-facing documentation.
- [Contributing](AGENTS.md): short contributor entry point.

## License

[Apache License, Version 2.0](LICENSE).
