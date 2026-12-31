# Configure Kuna

Choose the storage directory, listener and capacity at startup. The
[quick start](../README.md#start-kuna) covers both the prebuilt binary and a local source build. To
install a downloaded archive, use the operator guide in its `source/docs/` directory. The
[systemd setup](protected-access.md#prepare-directories-accounts-and-systemd-units) requires
explicit capacity settings instead of relying on the command-line defaults below.

## Startup options

```text
kuna STORAGE_DIRECTORY (PORT | --unix-socket DATA_PATH) [DISK_BYTES_MAX | --disk-bytes-max N]
     [--entries-max N] [--core-pool-bytes-max N] [--operator-socket OPERATOR_PATH]
```

To validate arguments without allocating pools, opening the store, recovering files or binding a
listener, put `--check-config` before the storage directory:

```sh
kuna --check-config /var/lib/kuna --unix-socket /run/kuna/data.sock \
  --operator-socket /run/kuna/operator.sock --entries-max 256 \
  --disk-bytes-max 1073741824 --core-pool-bytes-max 67108864
```

Expect `valid arguments:` with the effective limits and required Core pool bytes. This uses the
startup parser, including its defaults. It doesn't check filesystem access, memory availability or
readiness. For the installed trial,
[check the actual files](protected-access.md#check-the-configuration-before-starting) instead. That
also requires all three explicit limits and checks the rendered profiles. Use the binary and
instructions from the same archive. The published 0.2.0 binary lacks `--check-config`.

In this checkout, `kuna --help` lists the serving and replay modes and `kuna --version` prints the
package version. Neither opens a store or listener. The [0.1.0 binary](releases/0.1.0.md) predates
both options.

`STORAGE_DIRECTORY` must already exist on local storage. Give the server exclusive use of an empty
directory or an existing Kuna store. It locks the directory and verifies retained files before
opening a listener. See [storage ownership and recovery](DESIGN.md#storage-ownership-and-recovery)
for the file format and startup failures.

Choose one data endpoint:

- **`PORT`** binds to `127.0.0.1` only. Supply a port from 1 to 65535, or `0` to let the OS choose
  an available port. Read the bound address from the `listening` line. There's no authentication.
- **`--unix-socket DATA_PATH`** opens a Unix socket instead of TCP. Add
  `--operator-socket OPERATOR_PATH` to give inspection separate connection slots. Use distinct
  absolute paths. Follow the
  [directory and socket requirements](protected-access.md#prepare-storage-and-sockets) before
  starting. The operator socket isn't available in TCP mode.

Put named options after the directory and data endpoint in any order. Supply each at most once. The
optional positional `DISK_BYTES_MAX` goes immediately after the endpoint, before any named options.
Don't combine it with `--disk-bytes-max`.

## Capacity

Use decimal integers. Byte options take bytes, not suffixes such as `MiB`.

| Option                  | Default | Accepted values                                                           |
| ----------------------- | ------: | ------------------------------------------------------------------------- |
| `--entries-max`         |     256 | 1 to 4,294,967,295, subject to allocation bounds and the Core pool budget |
| `--disk-bytes-max`      |   1 GiB | At least 48 bytes, up to the maximum `u64`                                |
| `--core-pool-bytes-max` |  64 MiB | Positive byte count that fits a `usize` and covers all three Core pools   |

The server validates these settings before allocating pools, recovering storage or binding a
listener. The startup line reports `entries_max`, `disk_bytes_max`, the required `core_pool_bytes`
and the configured `core_pool_bytes_max` ceiling. The ceiling doesn't reserve that much RAM or limit
the whole process. [Memory accounting](DESIGN.md#memory-accounting) covers the other buffers,
workers and stacks.

> [!CAUTION]
> Lowering limits on an existing store can discard retained values. Reducing the entry count can
> also leave more directory records than [recovery](DESIGN.md#storage-ownership-and-recovery) will
> examine, preventing startup. Use a fresh directory to try smaller limits without changing the old
> store.

### Size a store

Budget one entry slot and the body length plus a 48-byte envelope for each object, including empty
objects. Sixteen 64 MiB bodies require 1 GiB plus 768 bytes. At the default entry limit, 256
one-byte objects exhaust the slots while using only 12,544 bytes of logical storage.

Allow space for uploads and [overlapping versions](DESIGN.md#replacement-with-an-active-reader). The
server can evict older publications to make room, but an open reader can keep an old file charged.
The [logical budget](DESIGN.md#logical-storage-accounting) excludes filesystem overhead. Check both
`/_inspect` and free space on the device when
[diagnosing a 507](protected-access.md#diagnose-storage-and-resource-pressure).

### Which limit evicted my file?

To isolate entry pressure from byte pressure, run each case with a fresh store and no other clients.
Stop the [quick-start server](../README.md#start-kuna) and reuse its `$kuna` executable in the same
shell:

```sh
cache_dir=$(mktemp -d)
"$kuna" "$cache_dir" 8080 --entries-max 2 --disk-bytes-max 156
```

Once the server is listening, run the following in a second terminal. Each four-byte body costs 52
bytes with its envelope. The fourth key is an unpublished control:

```sh
base=http://127.0.0.1:8080
for n in 1 2 3; do
  curl -fsS -w '%{http_code}\n' -X PUT --data-binary "$(printf '%04d' "$n")" \
    "$base/rust-ci/v1/0/0/0/$(printf '%064d' "$n")"
done
curl -fsS "$base/_inspect"
for n in 1 2 3 4; do
  curl -sS -o /dev/null -w '%{http_code}\n' "$base/rust-ci/v1/0/0/0/$(printf '%064d' "$n")"
done
```

Expect three 201s. Look at `core.last_admission_failure` and `core.stored_bytes` in the inspection
response. Stop the server with Ctrl-C between runs. Repeat both blocks with a new directory each
time, changing only the two limits:

| Entries | Bytes | Last failed attempt | Stored bytes | GETs in order      |
| ------: | ----: | ------------------- | -----------: | ------------------ |
|       2 |   156 | `MetadataFull`      |          104 | 404, 200, 200, 404 |
|       3 |   104 | `Capacity`          |          104 | 404, 200, 200, 404 |
|       3 |   156 | `null`              |          156 | 200, 200, 200, 404 |

`MetadataFull` indicates slot exhaustion. `Capacity` indicates insufficient logical storage. Both
describe the initial reservation attempt. In each case, the third PUT returned 201 after the server
[evicted the first file](DESIGN.md#making-room-for-a-put).

The evicted key and the unpublished key both return 404. On a shared cache, the
[last failed attempt](protected-access.md#identify-the-resource-under-pressure) can belong to
another request. A snapshot can't identify which keys were evicted.

## Fixed limits

Changing capacity doesn't change these server limits. A proxy or client can impose tighter ones.

| Resource                                          |                                              Limit |
| ------------------------------------------------- | -------------------------------------------------: |
| Object body                                       |                          64 MiB (67,108,864 bytes) |
| Collection request body                           |                                        1,024 bytes |
| Data request lifetime                             | 10,000 ms from acceptance, not renewed by progress |
| Data connections / uploads / reads                |                                       16 / 16 / 16 |
| Request head bytes / fields per connection        |                                        8,192 / 128 |
| Transfer buffer per connection                    |                                       65,536 bytes |
| PUT read-ahead buffer per connection              |                                      262,144 bytes |
| Disk workers / queue capacity / operation credits |                           4 / 8 / 8 (not additive) |
| Inspection entries / transfers per page           |                            At most 16 of each kind |
| Separate operator connections / lifetime          |                                       2 / 1,000 ms |
| Operator input / output per connection            |                               8,192 / 17,408 bytes |

A PUT declaring more than 64 MiB gets 413. An otherwise valid upload that can't fit its body and
envelope into the entire storage budget gets 507. A request deadline ends the request, not work
already issued to disk. If the PUT reply is lost,
[keep the local result](client.md#publish-the-result) rather than automatically replacing the key
again.

See the [HTTP protocol](DESIGN.md#http-protocol) for request framing and the
[inspection reference](DESIGN.md#inspection-and-replay) for paging and counters.
