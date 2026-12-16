# Kuna

Kuna is a single-node HTTP cache for build and pipeline artifacts. Trusted workers share results
with GET and PUT. They don't need a shared filesystem, a database or even the same build tool.

Suppose two CI workers need the same API index. Worker A generates the index and uploads it to Kuna.
Worker B can fetch and reuse it instead of running the generator again. Both workers derive the same
key from the source, generator version and settings. Kuna doesn't need to understand any of them.

```text
Worker A                    Kuna                     Worker B
                              │
Generate index ── PUT key ──► │
                              │ ◄── GET same key ─── Request index
                              └──── API index ─────► Reuse index
```

For Worker B, a hit is worth having if it takes less time to fetch and
[check the index](docs/client.md#read-before-generating) than to generate it. If the index is
missing or describes a different source tree, Worker B runs the generator itself.

**Cache only what you can recompute.** Kuna stores complete values on local disk. It can evict them,
and even an acknowledged PUT can be lost on power failure.

[Try it locally](#quick-start) · [See how replacement works](#how-replacement-works) ·
[Find a guide](docs/README.md)

## Why build a cache?

In an [early test](docs/DESIGN.md#how-a-put-becomes-visible), an upload to another server stopped
halfway through. The next GET returned HTTP 200 and exactly half an archive. The build succeeded
because the compiler cache spotted the damage and recompiled.

Kuna keeps an upload private until it's complete. Even then, there's a moment when the new file has
taken the old one's name, the index still describes the old file and a reader may have it open. The
[simulator](docs/testing/simulation.md#model-the-intervals-another-operation-can-observe) can hold
that moment for as long as a test needs. It runs the same coordinator as the server.

The goal is to make one small machine useful to a whole build pipeline, even when the cache is full.
That means [keeping up as old files make way for new ones](docs/testing/artifact-qualification.md).
It also means a build should
[stop waiting when the cache goes away](docs/DESIGN.md#whole-build-outage-allowance). That's still
an open problem for sccache.

**Kuna is experimental.** The Linux x86-64 release completed
[7,200 scheduled operations on each tested route](docs/releases/0.1.0.md#performance-measurements)
at two requests per second. Those measurements and
[installation instructions](docs/releases/0.1.0.md#install-010) belong to **0.1.0**. The quick start
below builds this checkout.

## Quick start

### Start Kuna

On Linux or macOS, you'll need [rustup](https://rustup.rs/), the
[pinned Rust toolchain](rust-toolchain.toml) and a system linker to build the server. The examples
use curl. Once built, the local server runs without Rust or nginx.

> [!WARNING]
> The loopback listener has no authentication. Any process that can connect can read or replace
> entries. Don't forward the port. Use [protected access](docs/protected-access.md) for remote
> clients.

From the repository root, create an empty directory on local storage for Kuna alone:

```sh
cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

Wait for `listening 127.0.0.1:8080` followed by the active limits. Keep this terminal open.

### Store, read and replace a value

In another terminal, write two values to the same key:

```sh
key=$(printf '%064d' 0)
url="http://127.0.0.1:8080/rust-ci/v1/0/0/0/$key"
curl -fsS -X PUT --data-binary 'first version' "$url"
curl -fsS -w '\n' "$url"
curl -fsS -X PUT --data-binary 'second version' "$url"
curl -fsS -w '\n' "$url"
```

The PUTs return HTTP 201 with no body. The GETs print:

```text
first version
second version
```

The all-zero key is just for this example. Keys have 64 lowercase hex digits. The three path
components before the key repeat its first three digits. `rust-ci/v1` is the route for all
artifacts, not just Rust outputs. See
[how to choose a key](docs/client.md#key-the-work-not-the-result) for the API index.

### Inspect the cache

```sh
curl -fsS http://127.0.0.1:8080/_inspect
```

Look for `stored_bytes` in the `core` object. Once Kuna has released the old file, this fresh store
accounts for **62 bytes**: 14 for `second version` and 48 for its length, checksum and format
marker. If you still see both versions counted, [here's why](#how-replacement-works).

### Stop and restart Kuna

Press Ctrl-C in the first terminal to stop Kuna. To try a restart, rerun just the `cargo run`
command in that terminal. Kuna verifies the files in the same directory before listening. In the
second terminal, fetch the artifact without uploading it again:

```sh
curl -fsS -w '\n' "$url"
```

You should still see `second version`.

## Configuration

The server takes a storage directory and an endpoint. These are the defaults when you omit the
capacity options:

| Option                  | Default | What it limits                                                        |
| ----------------------- | ------: | --------------------------------------------------------------------- |
| `--entries-max`         |     256 | Entry slots, including replacements in progress                       |
| `--disk-bytes-max`      |   1 GiB | Logical storage, including upload reservations                        |
| `--core-pool-bytes-max` |  64 MiB | Memory for entry, upload and reader records, not total process memory |

For example, stop the first server and restart it with 4,096 slots and 8 GiB of logical storage:

```sh
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080 \
  --entries-max 4096 --disk-bytes-max 8589934592
```

Increasing storage doesn't raise the **64 MiB per object** limit or extend the **10-second data
request deadline**. See [Configuration](docs/configuration.md) for all options and fixed limits.

> [!NOTE]
> Logical storage isn't a filesystem quota. Leave room for filesystem overhead. A 507 can mean Kuna
> ran out of entry slots even when the disk has space.
> [Diagnose resource pressure](docs/protected-access.md#diagnose-storage-and-resource-pressure) with
> `/_inspect`.

<a id="inside-kuna"></a>

## How replacement works

What if the first GET is still downloading when the second PUT arrives? Kuna writes the replacement
to a private file. Once the upload is complete, a disk worker writes the final checksum and renames
the file over the old one. The first reader keeps reading from the file it already opened.

```text
                           rename      index updated
                              │              │
First GET    first version ───┼──────────────┼──────────────►
Second PUT   private upload ──┴──────────────┴─ 201
New GET                          waits ──────► second version
```

After the rename, the coordinator updates its index before replying with 201. A new GET for the same
key waits through that gap. Otherwise it could open the new file with the old checksum. The writer
might never see the 201. [Retrying the PUT](docs/client.md#publish-the-result) could overwrite
someone else's newer result.

There's a cost. Kuna reserves space for the entire new value while the old one still counts.
[Both versions count](docs/DESIGN.md#replacement-with-an-active-reader) until the last reader of the
old version closes its file and the coordinator removes it from the accounts. Even a smaller
replacement can fail near capacity.

<a id="running-a-shared-cache"></a>

<a id="sharing-a-cache"></a>

## Sharing a cache across machines

For multiple machines, [configure protected access](docs/protected-access.md) with nginx, TLS and
private Unix sockets. Give read-only clients reader access. Trust every writer: each can replace
**any** key. A valid checksum can't tell you whether another worker produced the right artifact.

For compiler outputs, [try a clean rebuild with sccache](docs/sccache.md). This integration is
experimental. An unavailable cache can delay a build or prevent sccache startup.

## Documentation

[Find a guide](docs/README.md) to write a client, size a store or troubleshoot a service. To see
where the bytes go,
[follow the PUT through the Rust code](docs/DESIGN.md#follow-a-put-in-the-source).

## Contributing

[Prepare a change for review](CONTRIBUTING.md) or
[replay a cancellation](docs/testing/simulation.md#capture-a-checkpoint). Watch an upload slot
change hands while a disk write for its previous owner is still in flight.

## License

[Apache License, Version 2.0](LICENSE).
