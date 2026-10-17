# kuna

Kuna is a self-hosted build cache for reusing compiler results between machines and CI. The first
client is sccache 0.18.0, using its WebDAV backend. The client decides what can be reused. Kuna's
part is to store whole values, bound resource use and make failures understandable.

**This is under development, not a production daemon.** The Rust server is deliberately
loopback-only and has no authentication. Do not expose it to a network or use it with untrusted
writers. Only the narrow sccache [request profile](docs/DESIGN.md#protocol-and-resource-budget) is
supported, not general WebDAV.

## Principles

- Publish whole values, never a half-written replacement.
- Give files, buffers, reservations and readers explicit owners. Disconnect is not cleanup.
- Bound resource use and work before admitting a request.
- Keep code direct, name the domain facts, and challenge guarantees with independent tests.

Measure before optimizing. [STYLE](STYLE.md) makes these principles concrete: naming, control flow,
module structure, ownership, documentation and the checks that enforce them. Tools check the
mechanical rules. Review still has to check that the code is understandable and the invariants hold.
[DESIGN](docs/DESIGN.md) explains the architectural choices and what would justify changing them.

## Try it

For now, run Kuna from a source checkout. There is no service installer.

Install Rust through rustup, and have curl available. `rust-toolchain.toml` selects **Rust 1.98.0**.
Run from this repository, using a fresh directory you own. Kuna refuses a nonempty directory without
its ownership marker. Do not use it on valuable data.

```sh
cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna -- "$cache_dir" 8080 1073741824
```

Cargo builds the server, then runs it in the foreground with a 1 GiB logical object-byte budget.
That is not a hard device-space limit. Stop it with Ctrl-C. You can keep the directory to inspect or
test recovery.

In another terminal, store a value, read it back, then replace it at the same key:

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

The all-zero key is just an example. The `0/0/0` path matches its first three digits. Real clients
choose their own keys. Kuna treats values as opaque, replaceable bytes, not as files whose names
must match their content hashes. The strings above exercise storage, not compiler-cache validity.

To see what the server is holding:

```sh
curl --fail --silent --show-error http://127.0.0.1:8080/_inspect
```

This returns bounded JSON with reservations, storage charges and reader ownership. It leaves out
keys, paths, credentials and payloads. It is an observation, not a checkpoint you can restore.

## Documentation

- [Design](docs/DESIGN.md): how values move through the cache, who owns them and why.
- [Testing](docs/TESTING.md): which checks to run and what their results establish.
- [Kuna style](STYLE.md): code conventions and Rust documentation requirements.
- [Contributing](AGENTS.md): commands, essential constraints and where to read for a change.

A PUT writes a private file first. Only a complete value becomes visible. If a reader still has the
old value open, replacement does not take that file away. The
[replacement example](docs/DESIGN.md#replacement-with-an-active-reader) shows why both values need
space until the old reader finishes.

The server and deterministic simulator use the same policy core. That lets tests rearrange partial
writes, disconnects and late completions without building a second cache. The
[design](docs/DESIGN.md) follows those ownership boundaries and explains their costs.

There are limits worth knowing before you try a real workload. Disk calls are synchronous, so one
stalled syscall can stall every connection. There is no installed service, protected remote
transport or power-loss durability guarantee. The released-client lane runs on Linux x86-64. macOS
arm64 is a local development lane. [Testing](docs/TESTING.md) explains what each lane checks and
what remains unqualified.

Kuna is not a build engine, compiler wrapper, remote execution platform or universal storage
abstraction. It stores the bundles an existing client gives it.

## Hacking on Kuna

Contributor checks also need Python 3.10 or later. The Python fixtures use only the standard
library. From the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask ci
cargo xtask native
```

`fetch` bootstraps xtask's dependencies. `setup` explicitly provisions pinned contributor tools and
locked dependencies. It does not change shell configuration or install a service. The xtask launcher
and checks stay offline. Missing tools produce a setup instruction, not an implicit download.

Use `cargo xtask fmt` to format Rust, Python and documentation. [Style](STYLE.md) owns the code
conventions, including formatting and Rust documentation requirements. Stock Cargo commands keep
their normal meanings.

After setup, you can also explore a deterministic simulation prefix:

```sh
cargo xtask explore -- 7 1000
```

This replays modeled events, not a live process or its sockets. For a more focused example,
[stop the cancellation history](docs/TESTING.md#replay-debug-control-and-snapshots) before and after
a stale completion arrives.

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
