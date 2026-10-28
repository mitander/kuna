# Kuna

Kuna is a self-hosted build cache for [sccache](https://github.com/mozilla/sccache).

The goal is fast service from a full cache on modest hardware, without a separate database or build
wrapper. Cached results live in ordinary files, and builds use sccache’s existing client. Admission,
eviction and cleanup keep uploads within explicit entry and logical-storage budgets, including space
held by readers or interrupted writes.

> [!WARNING]
> Experimental, with no authentication. Run only on localhost. Other local processes can read or
> replace cached results, and cached data may disappear. Use an empty directory you own, with
> nothing valuable inside.

<a id="use-it"></a>
<a id="run-kuna-with-sccache"></a>

## Quick start

<a name="start-kuna"></a>

### Start the server

Install [rustup](https://rustup.rs/), then build with the Rust 1.98.0 compiler pinned in
[rust-toolchain.toml](rust-toolchain.toml):

```sh
git clone https://github.com/mitander/kuna.git
cd kuna

cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

Keep this terminal open. Kuna runs in the foreground on `127.0.0.1:8080`, with 256 entry slots and 1
GiB of logical storage by default.

A new store must be empty. On later starts, Kuna checks its ownership marker before reusing the
store. Don't point it at valuable data. Stop it with Ctrl-C and keep the directory if you want to
reuse the cached results next time.

### Connect sccache

Install [sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) with WebDAV
support. Stop any existing local daemon with `sccache --stop-server` before changing its settings.

> [!NOTE]
> sccache chooses cache keys and decides which compiler work can be reused. Its
> [existing WebDAV support](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) handles
> uploads and downloads. Kuna stores the bytes without unpacking compiler archives. No additional
> client or relay is needed.

In a second terminal, start sccache from the repository root:

```sh
export SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:8080
export SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1
export SCCACHE_WEBDAV_RW_MODE=READ_WRITE
export RUSTC_WRAPPER=sccache
export CARGO_INCREMENTAL=0

sccache --start-server
sccache --show-stats
```

Check that the statistics name WebDAV as the cache location. Kuna currently requires the
`rust-ci/v1` prefix. Use only this backend for the trial, without another backend or multilevel
chain that could supply a hit.

<a name="try-a-clean-rebuild"></a>
<a id="check-a-clean-rebuild"></a>

### Check compiler reuse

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

The first build fills the cache. Cleaning the target directory forces Cargo to request compilation
again, so the second build can demonstrate sccache reuse. Check its cache-hit statistics. An
unchanged Cargo output isn't evidence of a cache hit.

Not every Rust compilation is cacheable. Binaries and procedural macros are among sccache's
exceptions, and linking still runs. See
[sccache's Rust caveats](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md) for the other
requirements.

When you're finished, stop the local daemon:

```sh
sccache --stop-server
```

<a name="inspect-the-cache"></a>
<a id="inspect-and-tune"></a>

### Inspect cache state

Inspect current reservations and storage charges with [curl](https://curl.se/):

```sh
curl --fail --silent --show-error http://127.0.0.1:8080/_inspect
```

The response contains bounded JSON records, not keys, paths, credentials or payloads. The
[inspection reference](docs/DESIGN.md#inspection-and-test-control) explains how to page through
records and interpret the counters.

<a id="set-cache-limits"></a>

## Configuration

Set limits at startup:

| Setting or limit          | Default                                 |
| ------------------------- | --------------------------------------- |
| `--disk-bytes-max`        | 1 GiB of logical object storage         |
| `--entries-max`           | 256 entry slots                         |
| `--core-pool-bytes-max`   | 64 MiB for the three Core pool payloads |
| Maximum object body       | 64 MiB                                  |
| Absolute request lifetime | 10 seconds                              |
| Concurrent connections    | 16                                      |

To allow more entries, stop Kuna with Ctrl-C and restart it in the original terminal. That terminal
still has `$cache_dir` pointing to the store:

```sh
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080 \
  --entries-max 1024 --disk-bytes-max 1073741824
```

An upload needs both a free entry slot and enough byte capacity. If either is unavailable, admission
may evict an unpinned entry. If that still doesn't free enough capacity, the upload is rejected.

The byte budget includes envelopes, full private reservations, old versions held by readers and
files awaiting cleanup. It does not reserve physical filesystem space. Leave room for block
rounding, directories, inodes and journals. The Core pool ceiling is not a process-RAM limit.

Lowering a limit can discard cached results or stop startup. Read the
[budget and startup rules](docs/DESIGN.md#protocol-and-resource-budget) before shrinking a store.

## Current support and limitations

The exercised released-client profile is:

| Part     | Version or scope                                       |
| -------- | ------------------------------------------------------ |
| Platform | Debian 13 Linux x86-64                                 |
| Compiler | Rust 1.98.0                                            |
| Client   | sccache 0.18.0 with WebDAV                             |
| Workload | Source-built ripgrep 15.2.0 debug builds, trace/direct |

Qualification applies to the tested source inputs. These loopback results don't qualify other
compiler/client combinations, an installed remote service or its first-run journey. Linux/macOS CI
and native jobs check the project itself, not additional released-client profiles. The
[client reference](docs/testing/client-qualification.md) describes the output, restart and failure
checks, and the [evidence reference](docs/testing/evidence.md) explains source matching.

Current operational limits are:

- Disk calls run synchronously. One stuck filesystem call can stall every connection. Disk workers
  are not implemented.
- There is no protected remote access or service installer. Use local storage without external
  writers. General WebDAV clients and acknowledged power-loss durability are not supported.
- Backend outages can delay or fail builds. Bounded client fallback remains unresolved, and a server
  request deadline doesn't bound the time a build can lose. See the
  [operating contract](docs/DESIGN.md#provisional-operating-contract).

[DESIGN](docs/DESIGN.md#implementation-and-qualification-status) separates implementation status
from outstanding qualification.

<a id="hack-on-it"></a>
<a id="hack-on-kuna"></a>

## Development

Contributor checks use [Python 3.10+](https://www.python.org/downloads/) and
[Node.js 22+](https://nodejs.org/). Python fixtures need only the standard library, while Node runs
the pinned Python type checker. Neither is needed by the client or server at runtime.

From the repository root, fetch dependencies and prepare the pinned tools:

```sh
cargo fetch --locked
cargo xtask setup
```

Setup doesn't change your shell configuration or install services. Later checks run offline and
report missing tools instead of downloading them. The usual edit/check loop is:

```sh
cargo xtask fmt
cargo xtask ci
```

For file or socket changes, also run `cargo xtask native`. On Linux, optional coverage uses
`cargo xtask setup coverage` followed by `cargo xtask coverage`. Open the printed HTML report paths
to see which code the tests execute. The [coverage reference](docs/TESTING.md#inspect-test-coverage)
explains its scopes and collection checks. The optional
[mutation check](docs/TESTING.md#challenge-accounting-and-ownership-tests) challenges selected
accounting and ownership assertions. The
[testing guide](docs/TESTING.md#required-checks-for-a-change) selects completion checks and explains
what passing establishes.

To inspect the simulator's fixed cancellation history, stop it when the late completion arrives:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected
```

Check `stale_accepted: false` and a written position of zero on the replacement upload. The
[full history](docs/TESTING.md#a-cancellation-history-you-can-stop) explains why the old write still
needs settlement after cancellation and which coordination paths the simulator currently covers.

Hosted CI runs ordinary and native checks on Linux and macOS. Linux coverage is a separate, manually
dispatched workflow. The longer Linux qualification lanes are [opt-in](docs/TESTING.md#hosted-ci),
selected by a tip subject beginning with `qualify:` or a manual workflow run. A green ordinary run
isn't a qualification result.

## Documentation

- [Design](docs/DESIGN.md): system behavior, ownership, resource costs and implementation status.
- [Testing](docs/TESTING.md): change-to-check selection, CI, test boundaries and simulation.
- [Client qualification](docs/testing/client-qualification.md): released clients, worker roots and
  outage trials.
- [Measurements](docs/testing/measurements.md): HTTP workloads, build-history retention and
  interpretation.
- [Retained evidence](docs/testing/evidence.md): saved-file verification, source identity and
  limits.
- [Style](STYLE.md): conventions and examples for expressing responsibilities in code.
- [Contributing](AGENTS.md): setup, review requirements and permissions before making a change.

## License

[Apache License, Version 2.0](LICENSE).
