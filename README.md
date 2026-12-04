# Kuna

Kuna is a self-hosted artifact cache written in Rust. It runs on a single node, stores artifacts as
ordinary files and serves them by key over HTTP. There's no separate database. The experimental
[0.1.0 release](docs/releases/0.1.0.md) targets the standalone artifact API. It hasn't been
published yet. Compiler caching with [sccache](https://github.com/mozilla/sccache) is experimental:
sccache chooses the key for each compilation and restores the outputs on a hit.

Storage accounting matters when the cache fills up. Suppose a build is downloading an archive while
another replaces it. A rename replaces the archive at that path, but it doesn't free the disk blocks
held by the first build's open file. Kuna reserves the full replacement up front and charges both
versions until the old reader closes. If the upload breaks halfway through, no reader gets the
partial archive.

## Quick start

### Start Kuna

From a checkout, with [rustup](https://rustup.rs/) and the [pinned toolchain](rust-toolchain.toml):

```sh
cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

This starts a foreground server on `127.0.0.1:8080`. **The TCP listener has no authentication.** Any
process that can connect can read or replace entries. Use an empty directory on local storage, with
no other writers. To reuse the store, restart Kuna with the same path. It checks the ownership
marker and verifies retained files before listening.

### Store, read and replace a value

```sh
key=$(printf '%064d' 0)
url="http://127.0.0.1:8080/rust-ci/v1/0/0/0/$key"
curl -fsS -X PUT --data-binary 'first version' "$url"
curl -fsS -w '\n' "$url"  # first version
curl -fsS -X PUT --data-binary 'second version' "$url"
curl -fsS -w '\n' "$url"  # second version
```

Keys are 64 lowercase hex digits. The three path components before the key repeat its first three
digits. A key identifies work, not necessarily content: the client chooses it and decides whether
the result still applies. Kuna computes a separate SHA-256 to verify the stored bytes before serving
them. For the wire contract, see
[HTTP protocol and resource limits](docs/DESIGN.md#http-protocol-and-resource-limits).

### Connect sccache

[Configure sccache 0.18.0 and run a clean rebuild](docs/sccache.md) to see compiler hits. The
[client tests](docs/testing/client-qualification.md) check that a clean ripgrep rebuild at the same
path reuses compiler work and matches the uncached outputs. An unavailable cache can prevent sccache
startup or delay a running build while it waits on lookups.

## Capacity and access

| Startup option          | Default | Limit                                                                         |
| ----------------------- | ------: | ----------------------------------------------------------------------------- |
| `--entries-max`         |     256 | Entry slots                                                                   |
| `--disk-bytes-max`      |   1 GiB | Logical storage, including reservations, envelopes and files awaiting cleanup |
| `--core-pool-bytes-max` |  64 MiB | Core metadata pools, not process RSS                                          |

The server admits 16 data connections, accepts bodies up to 64 MiB and enforces a ten-second
absolute request deadline. A deadline doesn't cancel an issued syscall. `GET /_inspect` shows where
the slots and bytes went, including files that are no longer visible. It doesn't expose keys, paths
or payloads. Allow for filesystem overhead beyond the logical budget. Shrinking a store can discard
entries or prevent recovery. Keep authoritative data elsewhere.

For remote access, use the [nginx profile](docs/protected-access.md), not a forwarded TCP listener.
nginx terminates TLS, authenticates readers, writers and operators, and connects to Kuna over
private Unix sockets. A writer can replace **any** result in the cache. Operator inspection gets its
own connection slots so a full data listener doesn't lock you out.

In the [standalone capacity trial](docs/testing/measurements.md#sustained-trial-result), all 7,200
scheduled GETs and PUTs passed through the protected route under byte and entry pressure. The trial
used 256 entries and 1 GiB on a two-vCPU, 2-GiB guest. That's a result for a specific workload, not
a hardware minimum. The
[Linux archive and systemd procedure](docs/protected-access.md#use-a-prepared-linux-archive) were
also tested outside a checkout, on loopback and from a second trusted host. Those
[installed results](docs/testing/service-qualification.md#installed-artifact-trial) belong to one
unpublished archive, not every build carrying the same version. Applications can exercise the
[artifact API](docs/DESIGN.md#artifact-and-client-contract) independently of sccache.

## Working on Kuna

One coordinator owns the metadata. Four disk workers do the I/O. A worker can finish a rename before
the coordinator applies the result. During that interval a new open for the same key must wait, but
an unrelated read can proceed. [Design](docs/DESIGN.md) explains the ordering, including what
survives a disconnect or a crash.

The simulator uses the production coordinator and can stop _between_ the filesystem change and the
metadata change. For a different race, try cancelling an upload, reusing its slot and delivering the
old write:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected
```

In the [capture](docs/TESTING.md#inspect-an-upload-after-cancellation), `stale_accepted` is `false`:
the replacement is still at byte zero, even though the old write finished. Native tests cover what a
simulator can't, including which inode an open descriptor actually names.

[Contributing](CONTRIBUTING.md) covers making a change. See [Development](docs/DEVELOPMENT.md) for
tools and commands, [Testing](docs/TESTING.md) for check selection and [Style](STYLE.md) for code
conventions.

## License

[Apache License, Version 2.0](LICENSE).
