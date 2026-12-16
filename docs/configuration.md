# Configure Kuna

Choose the storage directory, listener and capacity when you start `kuna`. For a first run from
source, see the [local example](../README.md#start-kuna). For a downloaded archive, use the operator
guide in its `source/docs/` directory. The
[systemd setup](protected-access.md#prepare-directories-accounts-and-systemd-units) requires
explicit capacity settings instead of relying on the command-line defaults below.

## Startup options

```text
kuna STORAGE_DIRECTORY (PORT | --unix-socket DATA_PATH) [DISK_BYTES_MAX | --disk-bytes-max N]
     [--entries-max N] [--core-pool-bytes-max N] [--operator-socket OPERATOR_PATH]
```

`kuna --help` lists the serving and replay modes. `kuna --version` prints the package version.
Neither opens a store or listener.

`STORAGE_DIRECTORY` must already exist on local storage. Give Kuna exclusive use of it. Start with
an empty directory or reuse a store Kuna owns. Startup locks the directory and verifies retained
files before opening a listener. See
[storage ownership and recovery](DESIGN.md#storage-ownership-and-recovery) for the file format and
startup failures.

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

Kuna validates these settings before allocating pools, recovering storage or binding a listener. The
startup line reports `entries_max`, `disk_bytes_max`, the required `core_pool_bytes` and the
configured `core_pool_bytes_max` ceiling. The ceiling doesn't reserve that much RAM or limit the
whole process. [Memory accounting](DESIGN.md#memory-accounting) covers the other buffers, workers
and stacks.

> [!CAUTION]
> Lowering limits on an existing store can discard retained values. Reducing the entry count can
> also leave more directory records than [recovery](DESIGN.md#storage-ownership-and-recovery) will
> examine, preventing startup. Use a fresh directory to try smaller limits without changing the old
> store.

### Size a store

Sixteen 64 MiB objects in a 1 GiB cache? You're **768 bytes short**. Every body needs a 48-byte
envelope, even an empty one. And each file takes an entry slot, so 256 tiny files can fill the
default store with almost all its byte budget left.

Size for both limits. Count the largest set of files you need at once, then add 48 bytes per file to
their combined body lengths.

Allow space for uploads and [overlapping versions](DESIGN.md#replacement-with-an-active-reader).
Kuna can evict older publications to make room, but an open reader can keep an old file charged. The
[logical budget](DESIGN.md#logical-storage-accounting) excludes filesystem overhead. Check both
`/_inspect` and free space on the device when
[diagnosing a 507](protected-access.md#diagnose-storage-and-resource-pressure).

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
