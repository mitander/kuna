# kuna

Kuna is a single-node HTTP artifact cache written in Rust. It stores opaque values on local disk
under client-defined keys. Use it to share reproducible build or pipeline outputs across trusted
workers without a shared filesystem or a separate database. A generator, for example, can key an
archive by its inputs, version and flags. The consumer decides whether a hit is valid and what to do
on a miss.

Replacing an artifact can require space for both versions, even when the new one is smaller. A PUT
reserves the new value and its envelope before writing a private file. An atomic rename publishes
the replacement, so a new reader never sees a partial upload. A GET that already opened the old
inode continues reading it. The old version still counts against the logical storage budget until
its last descriptor closes and the coordinator releases its pin.

The [0.1.0 Linux x86-64 release](docs/releases/0.1.0.md) is experimental. Use it for recomputable
artifacts, not authoritative storage: entries can be evicted, and an acknowledged PUT has no
power-loss durability guarantee.

## Quick start

### Start Kuna

From a checkout on Linux or macOS with [rustup](https://rustup.rs/) and the
[pinned Rust toolchain](rust-toolchain.toml):

```sh
cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

Keep this terminal open. The server listens on `127.0.0.1:8080`. **The TCP listener has no
authentication.** Any process that can connect can read or replace entries. First startup requires
an empty directory on local storage with no other writers. To reuse the store, restart with the same
directory. The server verifies retained files before listening.

### Store, read and replace a value

In another terminal:

```sh
key=$(printf '%064d' 0)
url="http://127.0.0.1:8080/rust-ci/v1/0/0/0/$key"
curl -fsS -X PUT --data-binary 'first version' "$url"
curl -fsS -w '\n' "$url"  # first version
curl -fsS -X PUT --data-binary 'second version' "$url"
curl -fsS -w '\n' "$url"  # second version
```

The key is 64 lowercase hex digits. The three path components before it repeat its first three
digits. `rust-ci/v1` is the route for all artifacts, not just Rust outputs. The key identifies a
derivation, not necessarily its content. Before sending 200, the server verifies the stored bytes
against a separate SHA-256 digest. That detects corruption, not a client key collision. Stop the
foreground server with Ctrl-C when you're done.

## Running a shared cache

The defaults are 256 entry slots and 1 GiB of logical storage. Reservations, replaced files still
being read and files awaiting cleanup all count. Allow extra disk space for filesystem overhead.
`GET /_inspect` shows where the space went without exposing keys or payloads. See the
[protocol, startup options and limits](docs/DESIGN.md#http-protocol-and-resource-limits).

For remote clients, use the [nginx setup](docs/protected-access.md), not a forwarded TCP listener.
nginx authenticates readers, writers and operators over TLS and connects to Kuna over private Unix
sockets. Trust every writer: each can replace **any** key.

In the installed 0.1.0 trial, a second host issued 7,200 scheduled GETs and PUTs over TLS at two
requests per second, with at most four in flight. All returned the expected results under byte and
entry pressure. That measures service at the offered load, not maximum throughput. The
[release notes](docs/releases/0.1.0.md) give the machine, body sizes and latency results.

For compiler artifacts, [try a clean rebuild with sccache](docs/sccache.md). At matching checkout
paths, the client tests compare restored outputs with uncached builds. This integration is
experimental: an unavailable cache can prevent sccache startup or delay a build on each lookup.

## Inside Kuna

A disk worker can rename a file before the coordinator updates its index. In that interval, a new
GET for the same key has to wait or it could open the new file with the old checksum. The
[design](docs/DESIGN.md) follows one PUT through that handoff. The
[simulator](docs/testing/simulation.md) can pause there using the same coordinator as the server.
[Contributing](CONTRIBUTING.md) explains how to build, test and change it.

## License

[Apache License, Version 2.0](LICENSE).
