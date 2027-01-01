# kuna

Kuna is a single-node HTTP cache for build and pipeline artifacts. It lets trusted workers reuse
outputs across jobs without a shared filesystem or a common build tool.

Your client [chooses the key](docs/client.md#key-the-work-not-the-result) and checks that the
artifact matches the current inputs. Kuna handles storage, eviction and integrity checks.

- **Bounded storage.** Artifacts live on local disk. You set the
  [entry and byte limits](#configuration). No separate database or cleanup job is needed.
- **Atomic publication.** Readers never see a partial upload. Readers that already have the old file
  open can finish downloading it [even after replacement](#how-replacement-works).
- **Integrity checks.** Kuna [verifies the entire artifact](docs/DESIGN.md#get-verification) before
  sending HTTP 200, then streams it in a second pass.

## Quick start

<a id="start-kuna"></a>

### Start the server

**Linux x86-64:** use the
[experimental 0.2.0 binary](https://github.com/mitander/kuna/releases/tag/v0.2.0). Check the shared
libraries and glibc symbol versions in the archive's `runtime.txt`. This local run needs no Rust
toolchain, nginx or service installation.

Download and verify the archive in an empty directory you own:

```sh
release=https://github.com/mitander/kuna/releases/download/v0.2.0
curl -fsSLO "$release/kuna-linux-x86_64.tar.gz" &&
  curl -fsSLO "$release/SHA256SUMS" &&
  sha256sum --check SHA256SUMS &&
  tar -xzf kuna-linux-x86_64.tar.gz &&
  (cd kuna-linux-x86_64 && sha256sum --quiet --check SHA256SUMS) &&
  kuna="$PWD/kuna-linux-x86_64/bin/kuna"
```

<details>
<summary>Build from source instead (Linux or macOS)</summary>

With [rustup](https://rustup.rs/), the [pinned Rust toolchain](rust-toolchain.toml) and a system
linker, run this from the repository root:

```sh
cargo build --locked --release --package kuna-server --bin kuna &&
  kuna="${CARGO_TARGET_DIR:-target}/release/kuna"
```

</details>

> [!WARNING]
> The loopback listener has no authentication. Any process that can connect can read or replace
> entries. Don't forward the port. Use [protected access](#sharing-a-cache-across-machines) for
> remote clients.

After the download or build succeeds, start the server in the same shell. It runs in the foreground
with a fresh local store:

```sh
cache_dir=$(mktemp -d)
"$kuna" "$cache_dir" 8080
```

Wait for `listening 127.0.0.1:8080` followed by the active limits.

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

Keys have 64 lowercase hex digits. The three path components before the key repeat its first three
digits. `rust-ci/v1` is the route for all artifacts, not just Rust outputs. The
[client guide](docs/client.md#key-the-work-not-the-result) derives a key for a generated API index.

### Inspect the cache

```sh
curl -fsS http://127.0.0.1:8080/_inspect
```

Once the server releases the old file, `core.stored_bytes` is **62 bytes**: 14 for `second version`
and 48 for its length, checksum and format marker. [Both versions count](#how-replacement-works)
while a reader holds the old file open.

### Restart with the same store

Stop the server with Ctrl-C and rerun `"$kuna" "$cache_dir" 8080`. It verifies the stored files
before listening. In the client terminal, fetch the replacement:

```sh
curl -fsS -w '\n' "$url"
```

The GET should return `second version` without another PUT. Entries survive a clean restart, but a
power failure can still cost you an upload after the server returns HTTP 201.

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
"$kuna" "$cache_dir" 8080 --entries-max 4096 --disk-bytes-max 8589934592
```

Under [entry or byte pressure](docs/configuration.md#which-limit-evicted-my-file), the server
[evicts the oldest eligible publication](docs/DESIGN.md#making-room-for-a-put). GETs don't refresh
that order, so a burst of one-off uploads can evict a frequently read artifact. After a restart,
Kuna treats recovered files as older than new publications. It orders the recovered files by
directory traversal, not by their original publication times.

Increasing storage doesn't raise the **64 MiB per object** limit or extend the **10-second data
request deadline**. See [Configuration](docs/configuration.md) for all options and fixed limits.

> [!NOTE]
> Logical storage isn't a filesystem quota. Leave room for filesystem overhead. Exhausting the entry
> slots can cause a 507 even when the disk has space.
> [Diagnose resource pressure](docs/protected-access.md#diagnose-storage-and-resource-pressure) with
> `/_inspect`.

<a id="inside-kuna"></a>

## How replacement works

The server writes each replacement to a private file. Once the upload is complete, a disk worker
writes the final checksum and renames the file over the old one. GET 1 already has the old file open
and keeps reading from the same descriptor.

```text
                     file renamed     index updated
GET 1   read old file ─────┴────────────────┴──────────────── →
PUT     write new file ────┴────────────────╯ → can send 201
GET 2                          wait ┄┄┄┄┄┄┄┄╯ → can open new file
```

GET 2 arrives after the rename, while the index still holds the old checksum. It waits for the
coordinator to apply the rename result, then looks up the key, opens the new file and verifies it.

The server can send 201 as soon as it updates the index. GET 2 doesn't wait for the writer to
receive it. If the reply is lost, [retrying the PUT](docs/client.md#publish-the-result) could
overwrite someone else's newer result.

Kuna publishes only whole values, but it can evict the old value to make room for the new one. With
just one entry slot and no reader holding the old file, the server must evict it to reserve that
slot for the replacement. If the upload then stops short of its declared length, the next GET
returns 404. With room for both versions, the same interruption leaves the old value available. If
you [disconnect after sending the full body](docs/DESIGN.md#cancellation-and-cleanup), Kuna can
still publish the replacement.

An open reader prevents eviction of the old file. The server still needs space for the entire new
value, so even a smaller replacement can return 507. If the replacement succeeds,
[both versions count](docs/DESIGN.md#replacement-with-an-active-reader) until the coordinator
processes the last reader's close.

<a id="running-a-shared-cache"></a>

<a id="sharing-a-cache"></a>

## Sharing a cache across machines

Use nginx, TLS and private Unix sockets. Follow the
[protected access guide](docs/protected-access.md) for this checkout or
`source/docs/protected-access.md` in your archive. In 0.2.0 a separate nginx process checks
credentials. Don't reuse the [0.1.0 configuration](docs/releases/0.1.0.md#install-010).

Trust every writer: each can replace **any** key. A valid checksum can't tell you whether another
worker produced the right artifact.

For compiler outputs, [try a clean rebuild with sccache](docs/sccache.md). This integration is
experimental. An unavailable cache can delay a build or prevent sccache startup.

## Documentation

[Guides](docs/README.md) · [Design](docs/DESIGN.md) ·
[Release notes and installation (0.2.0)](docs/releases/0.2.0.md) · [Contributing](CONTRIBUTING.md)

## License

[Apache License, Version 2.0](LICENSE).
