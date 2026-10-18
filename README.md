# kuna

Kuna is a self-hosted build cache for reusing compiler results between machines and CI. The first
client is sccache 0.18.0, using its WebDAV backend. The client decides what can be reused. Kuna's
part is to store whole values, bound resource use and make failures understandable.

> [!WARNING]
> Kuna is experimental, not production-ready. Use it only on localhost with trusted writers.

## Principles

- Publish whole values, never a half-written replacement.
- Give files, buffers, reservations and readers explicit owners. Disconnect is not cleanup.
- Bound resource use and work before admitting a request.
- Keep code direct, name the domain facts, and challenge guarantees with independent tests.

Measure before optimizing. [STYLE](STYLE.md) turns these principles into code conventions and
checks. Tools check mechanical rules. Review still checks readability and invariants.
[DESIGN](docs/DESIGN.md) explains the architectural choices and what would justify changing them.

## Limitations

- **Local use only.** The server binds to loopback and has no authentication or protected remote
  transport. Do not expose it to a network or use it with untrusted writers.
- **Limited protocol support.** Only the sccache
  [request profile](docs/DESIGN.md#protocol-and-resource-budget) is supported, not general WebDAV.
- **Blocking disk I/O.** Disk calls are synchronous, so one stalled syscall can stall every
  connection.
- **Development deployment.** Run from a source checkout. There is no service installer or
  power-loss durability guarantee.
- **Limited platform qualification.** The released-client lane runs on Linux x86-64. macOS arm64 is
  a local development lane. [Testing](docs/TESTING.md) explains what each lane checks and what
  remains unqualified.

## Release direction

The first release target is **experimental Linux x86-64 0.1.0** for one trusted Rust team.
Production V1 is the intended destination, not a support promise for 0.1.0. Correctness, protected
access and lifecycle qualification are required before release, not performance superiority. The
[provisional operating contract](docs/DESIGN.md#provisional-operating-contract) describes the
selected profile. It does not expand today's support boundary.

## Try it

For now, run Kuna from a source checkout. There is no service installer.

**Prerequisites:** Rust through rustup and curl. `rust-toolchain.toml` selects **Rust 1.98.0**. Use
a fresh directory you own, never valuable data. Kuna refuses a nonempty directory without its
ownership marker.

### 1. Start the cache

Run from this repository:

```sh
cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080 1073741824
```

Cargo builds the server, then runs it in the foreground with a 1 GiB logical object-byte budget.
That is not a hard device-space limit. Stop it with Ctrl-C. You can keep the directory to inspect or
test recovery.

Entry and byte limits are independent. To use more entry slots, stop the server and restart with:

```sh
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080 \
  --entries-max 1024 --disk-bytes-max 1073741824
```

Defaults remain 256 entries and 1 GiB. `--core-pool-bytes-max` sets the startup Core-pool ceiling
(default 64 MiB), not a process-RAM limit. Invalid settings fail before storage recovery. See the
[resource budget](docs/DESIGN.md#protocol-and-resource-budget) before increasing limits.

### 2. Store, read and replace a value

In another terminal:

```sh
key=$(printf '%064d' 0)
url="http://127.0.0.1:8080/rust-ci/v1/0/0/0/$key"
curl --fail --silent --show-error --request PUT --data-binary 'first value' "$url"
curl --fail --silent --show-error "$url"
printf '\n'
curl --fail --silent --show-error --request PUT --data-binary 'replacement value' "$url"
curl --fail --silent --show-error "$url"
printf '\n'
```

You should see:

```text
first value
replacement value
```

The all-zero key is an example. `0/0/0` matches its first three digits. Real clients choose their
own keys, which need not match content hashes. These strings exercise storage, not compiler-cache
validity.

A PUT stays private until complete. Replacement does not take away an old reader's open file. The
[replacement example](docs/DESIGN.md#replacement-with-an-active-reader) explains why both values
need space until that reader finishes.

### 3. Inspect ownership

To see what the server is holding:

```sh
curl --fail --silent --show-error http://127.0.0.1:8080/_inspect
```

This returns bounded JSON with reservations, storage charges and reader ownership. It leaves out
keys, paths, credentials and payloads. It is an observation, not a checkpoint you can restore.

## Hacking on Kuna

Contributor checks also need Python 3.10 or later. The Python fixtures use only the standard
library. From the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask ci
cargo xtask native
```

| Command                | Purpose                                                   |
| ---------------------- | --------------------------------------------------------- |
| `cargo fetch --locked` | Bootstrap xtask dependencies                              |
| `cargo xtask setup`    | Explicitly provision pinned tools and locked dependencies |
| `cargo xtask ci`       | Run offline deterministic checks                          |
| `cargo xtask native`   | Exercise real loopback sockets and owned storage          |
| `cargo xtask fmt`      | Format Rust, Python and documentation                     |

Setup changes no shell configuration and installs no service. The xtask launcher and checks stay
offline. Missing tools produce a setup instruction, not a download. [STYLE](STYLE.md) owns code
conventions and rustdoc requirements. Stock Cargo commands keep their normal meanings.

### Workspace owners

| Package              | Responsibility                                                               |
| -------------------- | ---------------------------------------------------------------------------- |
| `crates/kuna-core`   | I/O-free policy and bounded Core observations                                |
| `crates/kuna-server` | The `kuna` executable, storage, HTTP and simulation. Cargo's default member. |
| `xtask`              | Contributor tooling, not a product package                                   |

The server and deterministic simulator use the same Core implementation. That lets tests rearrange
partial writes, disconnects and late completions without building a second cache. Run Core's own
tests without compiling the server with `cargo test --locked -p kuna-core`.

### Explore a deterministic history

After setup, run a simulation prefix:

```sh
cargo xtask explore -- --seed 7 --events 1000
```

This replays modeled events, not a live process or its sockets. For a more focused example,
[stop the cancellation history](docs/TESTING.md#replay-debug-control-and-snapshots) before and after
a stale completion arrives.

## Documentation

- [Design](docs/DESIGN.md): how values move through the cache, who owns them and why.
- [Testing](docs/TESTING.md): which checks to run and what their results establish.
- [Kuna style](STYLE.md): code conventions and Rust documentation requirements.
- [Contributing](AGENTS.md): commands, essential constraints and where to read for a change.

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
