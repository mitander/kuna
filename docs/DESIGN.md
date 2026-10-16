# Executable cache design

This document owns the demonstrated state machine and the selected implementation direction.
Source is in `research/executable-design/`. The prototype is not an installed daemon.
[Testing](TESTING.md) distinguishes executed behavior, modeled assumptions and remaining qualification.

## Vocabulary

| Term | Meaning and source type |
| --- | --- |
| Object key | Opaque client identity, `Key: [64]u8`. Not a payload digest. The probe has a separate internal representation. |
| Stored-byte digest | `Digest: [32]u8`, SHA-256 of the stored body in the filesystem adapter. Detects byte changes, not an incorrect compilation result. |
| Request identity | Monotonic `RequestId: enum(u64)` within one process. No cross-restart identity claim. |
| Handle | `{ slot: u32, generation: u64 }`, identifying one incarnation of a pool record. |
| Entry | One private, live, retired or garbage value, including its key, length, digest and reader count. |
| Upload | A request's entry handle, written-byte position and receiving/ready/publishing state. |
| Read | A request's pinned entry handle. Its file descriptor remains valid across replacement. |
| Reservation | The full declared body plus envelope charge for an unfinished upload. |
| Garbage | Cancelled private storage that remains charged until I/O has settled and unlink succeeds. |
| Retired entry | An unlinked complete value still pinned by at least one reader. |
| Diagnostic capture | A bounded observation. It is not a restorable checkpoint. |
| Replay bookmark | Source/configuration/initial-state/seed/event-prefix identity sufficient to rerun a simulator prefix. |

Generations never wrap. A slot whose generation reaches `maxInt(u64)` is permanently unavailable until restart.
Request identity exhaustion rejects new requests. No old completion survives a process restart.
Diagnostic counters saturate. `event_position` is an in-process observation position, not a durable ordering identifier.

## Ownership and dependency direction

```text
HTTP adapter ───┐
                ├──> Core transitions and const inspection
simulator ──────┘          │
                          └── plain records, no OS/clock/RNG/allocator calls

HTTP adapter ──> Files ──> libc/POSIX
simulator ──────> modeled private files, complete values, pending I/O and pinned reads
independent model/checker ──> externally meaningful values and ownership/resource observations
```

The metadata owner serializes every transition. `Core.init` allocates typed pools at startup.
Core transitions do not allocate. The network adapter owns socket and file descriptors.
The simulator calls the same `Core` functions as the real adapter. It does not call a second cache implementation.
The independent oracle is a simpler key-to-complete-value map plus private/pinned value records.

The prototype has 16 connection records and synchronous file calls, with file-I/O concurrency one.
A poll loop prevents one idle socket from monopolizing progress. Each transfer advances by at most 64 KiB per turn.
A slow file syscall can still stall every connection. Nonblocking sockets do not make disk I/O asynchronous.

The installed-daemon design replaces that disk scheduling seam with four workers and eight operation slots.
One metadata owner remains. Jobs carry immutable arguments, an entry handle, an operation identity and an owned transfer-buffer handle.
Workers never access a reusable request record or mutate metadata. Queue capacity includes issued work and completions awaiting delivery.
Cancellation can free a request record, but cannot free a job's buffer, file descriptor or entry charge.
A completion fence is required before private-file cleanup.

Initially, one adapter-owned namespace fence serializes read-open, publication and eviction until both the
filesystem result and its metadata transition are applied. It does not serialize private-file chunks or reads through already-open descriptors.
This preserves the synchronous adapter's ordering without adding per-key lock queues. Cancellation cannot release a fence still owned by a job.
New namespace operations may wait behind one slow operation. If that becomes a measured bottleneck, per-key fencing is a later contract change.
This worker adapter is not yet implemented or qualified.

## Upload and publication

1. Validate the path, framing and declared body length before admission.
2. Reserve one upload record, one new entry record, and the full body-plus-envelope charge.
3. Create a private generation-named file. Record ownership before its first fallible write.
4. Stream chunks into that file. Advance `written_bytes` only after a successful write.
5. Require exact length, finish the SHA-256 digest, and seal the entry.
6. Enter `publishing`, write the envelope, and rename the private file over the key's file.
7. Apply the rename result to metadata before processing another namespace operation. Only then return success.

A second writer for the same key receives 409 while the first private entry exists.
A completed replacement may contain different bytes. Keys are not content-addressed identities.
The old value remains readable until replacement, unless capacity eviction has already removed it.
An interrupted replacement may therefore preserve the old value or yield a miss. It must not publish partial bytes.

Cancellation before publication moves the full reservation to garbage accounting.
The upload slot can then be reused. The private entry and outstanding I/O retain separate ownership.
Late chunk notifications are rejected by upload generation and offset.
Cancellation during publication cannot undo a rename. The adapter must deliver success/failure even if the client disconnects.

The synchronous adapter has no disk work in flight after a call returns.
Its bounded collector retries garbage unlink independently of connection lifetime.
A failed unlink retains the charge and entry slot. Only successful cleanup, including confirmed absence, permits reaping.

## Reads, replacement and eviction

A read pins a live entry and opens its file before the owner processes another metadata transition.
Replacement unlinks the old pathname, not the existing reader's descriptor.
The old entry remains charged until the descriptor closes and its last reader releases it.

GET checks envelope length and digest against metadata, then verifies the body before sending HTTP 200.
It rereads the same descriptor to stream the response. This trades a second read for bounded memory.
The protected storage directory must have no external writers.
Verification cannot rule out a new hardware read error between the verification and transmission passes.
An I/O error during transmission closes the connection short. Client archive validation remains additional defense.

Admission may scan the fixed metadata pool once and evict at most one unpinned live value before retrying once.
It is not LRU. Selection rotates through the array. A partial 16-slot search rejected sparse stores even when
one eligible victim could satisfy the request, so the search bound is the configured entry count.
A pinned value, full metadata pool, full transfer pool, or insufficient reservation budget can reject a request.
The server does not promise admission under arbitrary saturation, or hide an unbounded eviction loop inside a PUT.

## Storage and recovery

Storage uses ordinary files in one protected local directory, with an ownership marker and an exclusive directory lock.
Object filenames are validated keys. The probe has a fixed filename.
Private files include entry slot and generation. Path traversal, encoded path aliases and symlink-following opens are rejected.

The research envelope is 48 bytes: eight magic/version bytes, a little-endian body length, and a 32-byte SHA-256 digest.
It is a prototype storage format, not a frozen public interchange format.

Recovery enumerates at most `2 * entries_max + uploads_max + 3` directory records.
It removes private files, validates recognized complete files, and rebuilds bounded metadata through the same core accounting.
Invalid envelopes/digests become misses. Capacity excess can be discarded. Unknown filenames or enumeration/I/O errors stop startup.
A `readdir` error is not proof that a directory is empty or fully accounted for.

Distinguish three failures:

- **Process crash:** ordinary filesystem rename supplies complete-name replacement. A reply may be lost after publication.
  Recovery accepts only complete, verified files. Retained-storage restart is exercised with a killed process.
- **Power loss:** success does not promise persistence. The prototype does not call `fsync`.
  The entire cache may be lost. Atomic rename alone does not establish durability.
- **Corruption:** verification can detect changed bytes and reject an entry. It cannot establish that the client's key or result was correct.
  Trusted writers can still store a structurally valid but incorrect compilation result.

The [Linux rename contract](https://man7.org/linux/man-pages/man2/rename.2.html) preserves open descriptors during replacement.
The [fsync contract](https://man7.org/linux/man-pages/man2/fsync.2.html) distinguishes file data from directory-entry persistence.
No replication, custom storage engine, direct I/O, or stronger persistence policy is selected.

## Resource budget

Default prototype capacities:

| Resource | Capacity |
| --- | ---: |
| Connections / uploads / reads | 16 / 16 / 16 |
| Metadata entries | 256, independently bounded from disk bytes |
| Header bytes per connection | 8,192 |
| Transfer bytes per connection | 65,536 |
| Object body bytes | 67,108,864 |
| Collection request body bytes | 1,024 |
| Request lifetime | 10,000 ms, absolute rather than renewed by trickled input |
| Logical object bytes | CLI-configured, default 1 GiB |
| File operations in flight / queued | 1 / 0 in the synchronous adapter |
| Inspection entry/transfer records per page | At most 16 of each kind |

Let E/U/R be entry/upload/read capacities. The prototype's measured application allocation is:

```text
M_application_heap = sizeof(Server)
                   + E * sizeof(Entry)
                   + U * sizeof(Upload)
                   + R * sizeof(Read)
```

`Server` includes all 16 header and transfer buffers. `allocation_meter.zig` observes the four startup allocations.
Diagnostics report allocator calls and requested bytes. This is not total process memory.
Stack frames, libc directory buffers, allocator bookkeeping, kernel socket buffers, filesystem cache and TLS-terminator memory are separate.
Linux measurements use process CPU counters, RSS and resident high-water marks in addition to application allocation counters.

The selected worker design uses this budget shape instead:

```text
M = core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

Select C=16, T=8, Q=8 and W=4 initially. T/Q include queued, issued and completion-pending work.
Do not allocate an additional hidden object-sized worker buffer. Measure worker-stack and runtime overhead when that adapter is implemented.

Storage accounting obeys:

```text
reserved_bytes + stored_bytes <= disk_bytes_max
stored_bytes = live + reader-pinned retired + garbage charges
charge = declared_body_bytes + 48
```

This is a bound on logical object/envelope bytes, not physical device allocation.
Filesystem block rounding, directories, inodes and journal space are outside it.
An operator needs filesystem headroom or a separately qualified filesystem quota for a hard device-space ceiling.
Disk-full remains a handled condition. The design does not claim control of the kernel page cache.

## Inspection and test control

`GET /_inspect` captures one metadata page at a completed transition boundary.
The JSON includes schema versions, process/adapter/core event positions, connection phases,
reservations, charges, transfer ownership, entry states, queue depth and rejection/failure counters.
OS failure names are static error tags, not filesystem paths or credential-bearing messages.
Admission rejection counters count attempts. A request can encounter `Capacity`, evict a value and then succeed.
Keys, headers, credentials, paths and payloads are absent.
`?slot=N` advances the entry page. Each page is an independent capture.
Discard and retry a multi-page view if its event positions differ. It is not a frozen whole-store snapshot.

Inspection uses caller-owned fixed buffers and const core access. It scans only the bounded page and transfer records.
The tests compare authoritative records and counters before and after capture.
Inspection still consumes CPU, a connection slot and scheduler time. Benchmark results must report that cost.

The replay CLI runs a seeded event prefix. Its schedule includes issued/partial/duplicate/failed I/O,
cancellation, publication, held reads, eviction, restart and inspection.
A separate debugging scenario captures cancellation, slot reuse, stale completion and successful completion.
The reviewed semantic snapshot preserves the released reservation and retained cleanup charge.

A replay bookmark must bind compiler/source, model configuration, initial store, seed, scheduler version and event position.
The model starts with two specified complete values. A seed alone is not portable across source changes.
No full simulator-state restore is implemented. Such a restore would need RNG, scheduler, modeled filesystem and pending-I/O state too.
Production HTTP does not expose fault injection, arbitrary mutation, rollback, or simulator controls.

## Transport and access decision

Remote sharing uses an existing TLS/authentication terminator, not custom cryptography.
Select **Caddy 2.11.7** for the first qualified deployment. Its release was checked against the official release endpoint.
Official documentation supports [Basic authentication with hashed credentials](https://caddyserver.com/docs/caddyfile/directives/basic_auth)
and [Unix-socket upstreams](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#upstream-addresses).
Use sccache's username/password configuration over TLS. Read-only consumers set `SCCACHE_WEBDAV_RW_MODE=READ_ONLY`.
The [released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup check](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318) confirm that this mode skips the write probe.
It is not necessary to grant read-only clients a probe-write exception. This is a source-grounded integration decision, not an executed authorization test.

The installed daemon must use a protected Unix socket behind the proxy. Network clients cannot reach the daemon directly.
The qualification lane must prove:

- Authenticated read-only clients can GET and PROPFIND, but cannot PUT or MKCOL.
- Only trusted writers can mutate objects. No anonymous fallback exists.
- TLS protects credentials and payloads. Authorization headers are stripped before forwarding.
- Inspection is not routed through the public proxy and has a separate protected operator boundary.
- Unprivileged local users cannot bypass access policy through the socket or storage directory.
- Credential values never appear in diagnostic captures or ordinary logs.

The prototype's loopback listener assumes a trusted local account environment. It does not implement these remote controls.
Caddy is selected, not installed or tested here. Remote authorization, Unix-socket transport and service installation belong to daemon integration.

## Consequential choices and disproof criteria

| Choice | Protected invariant / clarity | Simpler alternative | Cost | Evidence that changes the choice |
| --- | --- | --- | --- | --- |
| Single metadata owner, explicit handles | One transition order; late completions cannot modify a reused record | Blocking request handler | Queues/handles when adding concurrent disk work | Owner CPU saturation while disk/network remain idle |
| Plain bounded arrays and rotating eviction | Explicit memory/work limits and visible failure | Dynamic maps and unbounded LRU | Linear lookup and imperfect eviction | Measured metadata cost dominates at the accepted capacity |
| Private files plus rename | A GET sees a whole old/new value or miss | Write directly to final path | Extra temporary space and rename | None for direct overwrite without another complete-publication mechanism |
| Full replacement reservation | Old readers and new bytes both have owners | Reserve only the size difference | Rejects some replacements near capacity | A different reclamation policy independently preserves reader and space bounds |
| Verify before GET, then reread | Detect stored corruption before success without whole-object buffers | Trust disk/client validation | Hash pass and second read | Measured cost outweighs the accepted integrity guarantee, requiring an explicit contract decision |
| External TLS/access boundary | Reuse maintained crypto/auth; keep core independent | Loopback-only product | Proxy process, credentials and deployment qualification | Operator burden or cross-boundary failures justify an in-process maintained TLS library |
| Bounded semantic inspection | Useful diagnosis without exposing credentials or copying all state | Ad hoc text logs | Snapshot/schema maintenance and measured scheduler cost | Structured fields do not help reproduce or localize failures |
| Production-core simulation and independent model | Explore failure ordering without teaching the oracle core internals | Many separate examples | Model/scheduler maintenance and explicit assumptions | Native defects repeatedly arise outside the selected simulation seam |
| Explicit stdx replacements and lexical tidy | Bounded diagnostic encoding and reviewable policy | Review-only convention | Small restrictions on import/alias syntax | False positives or maintenance exceed the invariant's benefit |

For one 1 MiB PUT, admission reserves 1 MiB plus the envelope, then chunks stream through a fixed buffer.
Cancellation releases the request slot but preserves that charge until cleanup.
This single operation explains why handles, private storage, bounded buffers and independent cleanup ownership work together.

## Prototype disposition

| Piece | Bootstrap disposition |
| --- | --- |
| `core.zig`, types and ownership checks | Retain. Move only when the maintained source layout is established. |
| `files.zig`, envelope and recovery | Retain as ordinary-file adapter. Add native fault qualification before stronger recovery claims. |
| `protocol.zig` | Retain the narrow released-client profile, including collection metadata requirements. |
| `server.zig` | Retain as executable evidence. Rework disk scheduling and protected listeners in the installed-daemon slice, then remove the superseded synchronous driver. |
| `simulation.zig`, replay and semantic snapshot | Retain one simulator and independent oracle. Extend its adapter seam with the worker implementation rather than creating a second framework. |
| `stdx.zig`, `tidy.zig`, root build and contributor contracts | Retain. No general lint framework or repository-specific agent skill. |
| Existing client experiment and candidate runner | Reuse the same client/process/trace owner. Keep the incumbent verifier as historical evidence, not the candidate oracle. |

No unresolved selection of language, storage engine, transport boundary, metadata owner or test framework is delegated to bootstrap.
Performance numbers can change capacities or motivate an index. They do not weaken publication or ownership guarantees.
