# Executable design decisions

This research uses Zig 0.16.0. It does not install a service.
The intended product is a self-hosted cache shared by machines and CI, not a loopback-only product.
The first executable evidence remains loopback-only.

## Reference filter

Depthbound is unchanged at `a16e4b8d865cb9eddba680a2bcf290a8dc0dbc75`.
Reviewed its style, simulation scheduler, entity allocator, inspection views, scenario schema,
and engine ownership/storage/replay sections.
Keep explicit state ownership and a separate observer interface.
Do not copy SoA, game phases, wrapping u16 generations, allocating whole-world inspection,
or its tracker, commit policy and tooling framework.

TigerBeetle references are pinned at `0450c32b2c3c3ab6114f3402cc601341cc8192aa`:
[architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md),
[style](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md),
[simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md).
Keep startup capacities, mechanical cost estimates, and simulation of the actual core.
Reject consensus, LSM, direct I/O, a dependency prohibition, assertion quotas and function-length quotas.
An opaque cache can lose entries and recompute them. A financial database cannot use that recovery policy.

## Starting cost model (estimates, not measurements)

For an object of B bytes, PUT transfers B bytes, writes B plus a small envelope, and hashes B.
GET verifies B before returning success, then rereads and transmits B.
The second read normally hits the page cache but still costs memory bandwidth and syscalls.
This avoids exposing known-corrupt data with HTTP 200 without allocating an object-sized buffer.
A read error after headers closes the connection short, rather than reporting successful completion.

At 1 Gbit/s, 1 MiB requires at least 8.4 ms of wire time, ignoring overhead.
A 64 KiB transfer buffer requires 16 disk operations per MiB per pass.
A bounded linear metadata lookup costs at most E key comparisons.
At E=256 this is a deliberate baseline, not a scalable-index claim.
The experiments must measure 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8.
Measure pressure separately from healthy throughput, including rejections and inspection latency.

## Toolchain and adapter choices

The installed compiler and official download index both identify Zig 0.16.0.
Linux x86-64 archive SHA-256: `70e49664a74374b48b51e6f3fdfbf437f6395d42509050588bd49abe52ba3d00`.
The prototype uses the pinned standard library's HTTP head parser and SHA-256.
It uses libc POSIX calls behind a small adapter, not a custom event runtime or cryptography.
Zig 0.16.0's `std.http.Server.Request.Head.parse` accepts caller-owned bytes and returns borrowed fields.
Reject unsupported framing before using those fields. Parser acceptance alone is not the server profile.

The real prototype uses a bounded poll loop and synchronous file operations.
Its file-I/O concurrency bound is one. Slow disks can stall every connection.
This is an explicit experiment to quantify that cost, not a claim that nonblocking sockets make disk I/O asynchronous.
Bootstrap promotes the accepted core, protocol, bounded encoding and their tests without creating a second implementation.
The installed-daemon slice replaces synchronous scheduling with the bounded worker/fence design in [the design contract](../../docs/DESIGN.md).
The old adapter remains an explicit research comparison only until its guarantees have migrated, then is removed from the maintained runtime.

TLS terminates outside the daemon at an existing reverse proxy. The daemon must not be directly reachable by remote clients.
Trusted writers may PUT. Read-only clients may GET and use collection discovery, but may not PUT or MKCOL.
Production integration must test this boundary and credential redaction. The prototype has no remote support claim.
