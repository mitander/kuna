# How Kuna works

Start with two requests: a PUT replacing a value and a GET still reading the old one. The new bytes
must stay private until complete. The old reader must keep its file, even after replacement. Those
two facts explain much of the ownership and accounting below.

The running Rust adapter is synchronous and loopback-only. The
[selected coordinator](#selected-coordinator-boundary) and
[remote access boundary](#selected-remote-access-boundary) describe chosen architecture that is not
yet implemented. [Testing](TESTING.md) explains how current guarantees are checked and what remains
unqualified.

Follow a value through [publication](#upload-and-publication),
[replacement](#replacement-with-an-active-reader) and [recovery](#storage-and-recovery). For sizing,
use the [resource budget](#protocol-and-resource-budget).

## Provisional operating contract

| Dimension        | Selected profile                                                                                                          |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------- |
| Users/client     | One trusted Rust team using sccache's WebDAV backend                                                                      |
| Initial workload | [Pinned ripgrep clean-build fixture](TESTING.md#linux-client-and-benchmark-qualification), not every Rust workspace       |
| Initial sizing   | Retain the [current metadata/byte budgets](#protocol-and-resource-budget), not larger capacities projected from one build |
| Server           | Debian 13 Linux x86-64, baseline CPU settings                                                                             |
| Storage          | Owned local ext4 on SSD                                                                                                   |

The coordinator and protected remote boundary are selected, not implemented. Cross-root reuse,
outage behavior, capacity costs and proxy behavior still need qualification. Measurements may revise
this profile, not weaken complete-value, ownership or access guarantees.

## Vocabulary

Keys, digests and handles answer different questions. A key names a client's result. A digest checks
stored bytes. A handle identifies one incarnation of a metadata record.

| Term               | Meaning and source type                                                                                                                     |
| ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Object key         | Opaque client identity, `Key::Object(ObjectKey)`. Exactly 64 validated lowercase hex bytes, not a payload digest. `Key::Probe` is separate. |
| Stored-byte digest | `Digest = [u8; 32]`, SHA-256 of the body. Detects byte changes, not an incorrect compilation result.                                        |
| Request identity   | Monotonic `RequestId(u64)` for admitted reads/uploads, not every HTTP request. No cross-restart identity claim.                             |
| Pool identity      | Distinct `EntryId`, `UploadId` and `ReaderId` types with private slot/generation fields. Capacities cannot exceed `u32::MAX`.               |
| Entry              | One private, live, retired or garbage value, including key, length, digest and reader count.                                                |
| Upload             | A request's entry handle, written-byte position and receiving/ready/publishing state.                                                       |
| Read               | A request's pinned entry handle. Its owned file remains valid across replacement.                                                           |
| Reservation        | The full declared body plus envelope charge for an unfinished upload.                                                                       |
| Garbage            | Cancelled private storage, charged until I/O settles and unlink succeeds.                                                                   |
| Retired entry      | An unlinked complete value still pinned by at least one reader.                                                                             |
| Diagnostic capture | A bounded observation, not a restorable checkpoint.                                                                                         |
| Replay bookmark    | Source/configuration/initial-state/seed/event-prefix identity sufficient to rerun a simulator prefix.                                       |

Generations never wrap. A slot at `u64::MAX` is permanently unavailable until restart. Request
identity exhaustion rejects new requests. No old completion survives a process restart. Diagnostic
counters saturate. `event_position` is an in-process observation position, not a durable order.

## Ownership and dependency direction

### Current synchronous adapter

The root manifest is a virtual workspace with one lockfile, shared release profiles and inherited
package metadata and lints.

| Package              | Owns                                                                        | Dependency boundary                                      |
| -------------------- | --------------------------------------------------------------------------- | -------------------------------------------------------- |
| `crates/kuna-core`   | Policy, typed keys/identities, accounting and bounded Core observations     | Serialization traits, not HTTP, storage or server        |
| `crates/kuna-server` | CLI/configuration, HTTP, local storage, simulation and aggregate inspection | Application package, default member, binary named `kuna` |
| `xtask`              | Contributor tooling                                                         | Not a product package                                    |

```text
HTTP adapter ───┐
                ├──> Core transitions and immutable inspection
simulator ──────┘          │
                          └── plain records, no OS/clock/RNG/allocation in transitions

HTTP adapter ──> Files ──> std + rustix
simulator ──────> modeled private files, complete values, pending I/O and pinned reads
independent model/checker ──> semantic values and ownership/resource observations
```

One metadata owner serializes transitions, deciding visibility and charges. `Core::new` allocates
three boxed pools at startup. Records and identity fields are private. Inspection encodes identities
as `{slot, generation}`.

Adapters receive copied descriptions through bounded scans and generation-checked lookups, not
mutable records. Copying an identity grants neither lifetime nor permission. After another
transition, revalidate it before issuing work. Storage receives only key, length and digest in
`Value`, without metadata state or pins.

The real adapter and simulator call the same Core. The oracle instead keeps a map of complete values
and records for private operations/pins. It does not copy pool layout or eviction algorithms.

#### Request lifetime

The server owns 16 connection slots. Each keeps fixed request-prefix and transfer buffers across
requests. The prefix holds the head and any body bytes buffered with it. An active request owns its
socket and phase-specific resources. For example, a GET moves its pin and file through these phases:

```text
OpeningRead(pin) --> Verify(file + pin) --> Send(file + pin)
      |                    |
      +-- 500 response ----+--> Response(retained owner)
```

A 500 response can still own its file and pin. Closing a request drops its file before releasing the
pin or cancelling an upload. Connections retain buffers for reuse. Diagnostic tags describe phases,
not control them.

The poll loop transfers at most 64 KiB per turn so idle sockets cannot monopolize progress. Only one
synchronous file operation runs at a time. A stalled syscall can still stall every connection.

Expected admission failures, such as capacity, conflicts or request-identity exhaustion, receive
HTTP rejections. Unexpected metadata or state failures propagate to the driver and stop serving.
They must not be flattened into ordinary capacity responses.

### Selected coordinator boundary

**Selected, not implemented.** Separating metadata from physical I/O lets a slow private operation
avoid stalling unrelated admissible work. One owner still applies every metadata transition.

The first working owned-write coordinator introduces `kuna-engine`: server → engine → core, with
server → core allowed for identities and immutable facts. No Engine package/API exists yet. Core
stays concrete and I/O-free, without an application-wide common-types package.

```text
HTTP adapter ──> coordinator ──> Core
                     │            policy and metadata transitions
                     │ owned jobs
                     v
                bounded executor ──> local storage
                     │
                     └── owned completions ──> coordinator

simulator ──> the same coordinator and Core, with controlled execution and modeled storage
inspection <── immutable observations at an applied-transition boundary
```

| Boundary        | Responsibility                                                            | Interface obligation                                                                               |
| --------------- | ------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| Core            | Policy, metadata pools and logical charges                                | Private records, typed identities, bounded descriptions, no OS/clock/RNG/allocation in transitions |
| Coordinator     | Admission rollback, pending operations, namespace ordering and settlement | Apply every physical outcome once, even when its request is obsolete                               |
| Disk operations | Immutable arguments and owned file/buffer/hash state                      | Return resources and explicit progress on ordinary success and failure                             |
| Executor        | Submission, completion delivery and worker lifecycle                      | Rejected submission returns its job. Queue capacity does not define total ownership                |
| Local storage   | Ordinary files, envelope, publication and recovery                        | Preserve partial-I/O, reader-lifetime, cleanup and cache-loss contracts                            |
| Inspection      | Bounded, versioned, redacted records                                      | Observe applied state without changing policy. Transport does not own the schema                   |

#### Jobs, cancellation and settlement

Operation identities do not replace entry, upload, reader or request identities. Phase-specific
records own the state. Jobs move files, fixed buffers and hash state into disk work. Completions
return those resources with the physical outcome and actual progress. Rejected submission returns
the job so admission can roll back.

Cancellation suppresses a response, not settlement. Work retains its file, buffer, charge and
namespace fence until its outcome is applied, even after request-slot reuse. Ambiguous/lost outcomes
retain ownership and stop affected admission. They do not permit reclamation or blind publication
retries.

A small private disk contract supports real/simulated execution, not a public SDK or hypothetical
remote backend. Core is not generic over a filesystem/runtime. Threaded `Send` requirements stay at
the worker boundary.

#### Namespace ordering

A rename can finish before Core reflects it. A coordinator-owned fence prevents the next read-open,
publication or eviction until both the filesystem result and metadata transition have been applied.
A token's lifetime alone does not prove that order.

Private chunks and already-open reads need no fence. A slow namespace operation can delay other
namespace work.

#### Worker credits, buffers and shutdown

Workers share a bounded job queue. Its receiver mutex covers dequeue, never I/O or Core state.
Per-worker round-robin queues can strand work behind a stalled worker. Operation credits survive
dequeue and completion delivery until the coordinator applies the outcome. For Q credits:

```text
available + preparing + queued + executing + awaiting_application = Q
```

Buffers have a separate bound: not every operation needs one. Queue occupancy proves neither
ownership bound and cannot justify a growing buffer pool. Initially select four workers, eight
operation credits and eight 64-KiB buffers, independently of the 16 connection slots.

Shutdown stops admission, drains/applies outcomes, then joins workers assuming calls return. Safe
Rust and `join` cannot cancel a permanently blocked syscall. Worker/shutdown qualification remains
unexecuted.

## Upload and publication

A PUT does not write over the visible value. It builds a private file, then publishes that file only
when the body is complete:

1. Validate path, framing and declared length before admission.
2. Reserve one upload, one new entry and the full body-plus-envelope charge.
3. Create a private generation-named file. Record ownership before its first fallible write.
4. Stream chunks into it. Advance `written_bytes` only after a successful write.
5. Require exact length, finish SHA-256 and seal the entry.
6. Enter `publishing`, write the envelope and rename the private file over the key's name.
7. Apply the rename result to metadata before another namespace operation. Only then return success.

A second writer for the same key receives 409 while the first private entry exists. A complete
replacement may contain different bytes. Keys are not content-addressed identities. The old value
remains readable until replacement, unless capacity eviction already removed it. An interrupted
replacement can preserve the old value or yield a miss. It must never publish partial bytes.

### Cancellation and cleanup

```text
receiving ── disconnect ──> charged garbage ── I/O settled + successful unlink ──> reap
publishing ─ disconnect ──> apply publication outcome, even without a response
```

Before publication, cancellation moves the full reservation to garbage accounting. The upload slot
can be reused, but private storage/outstanding I/O retain independent ownership. Late chunks are
rejected by upload generation and offset.

Once publication starts, `cancel_upload` rejects cancellation. The adapter must apply `published` or
an observed `publication_failed`, even after disconnection. An unknown outcome is not failure.

No synchronous call remains in flight after returning. The bounded collector retries private unlink
independently of connection lifetime. Failed unlink retains charge and entry slot. Only successful
cleanup, including confirmed absence, permits reaping. Dropping a `File` is not that proof.

## Reads, replacement and eviction

A read pins a live entry and opens its file before the owner can process another metadata
transition. Replacement unlinks the old name, not an existing reader's descriptor. The old entry
stays charged until the file closes and its last reader releases it.

### Why read a GET twice?

Kuna reads a stored body twice for a successful GET. This checks stored bytes without holding the
whole object in memory. It checks the envelope length and digest against metadata, then verifies the
body before sending HTTP 200. It rereads the same file to stream the response.

The storage directory must have no external writers. A new hardware read error can still cut
transmission short. A transmission error closes the connection. Client archive validation provides
another defense.

### Replacement with an active reader

Suppose a GET has value A open when a PUT starts replacing it with B. A has a 1 KiB body and B has a
2 KiB body. Each value also costs a 48-byte envelope. Assume enough capacity for both values and no
other operations:

| Moment                  | New GET sees | Existing GET holds | Reserved bytes | Stored bytes |
| ----------------------- | ------------ | ------------------ | -------------: | -----------: |
| B is private            | A            | A                  |          2,096 |        1,072 |
| B is published          | B            | A                  |              0 |        3,168 |
| The existing GET closes | B            | Nothing            |              0 |        2,096 |

Publication changes the name that new readers open. It does not change the existing reader's file.
That reader's pin keeps A's full charge until the descriptor closes and the pin is released.
Reserving only the size difference, or releasing A's charge at publication, would hide storage that
still has an owner.

### Admission and eviction

Eviction is a bounded search, not an LRU list. Admission can scan the fixed metadata pool once and
evict at most one unpinned live value before retrying once. Selection rotates through the array.
Scanning fewer entries could miss an eligible victim in a sparse store, so the bound is the
configured entry count.

Pinned values, full pools or insufficient reservation budget can reject admission. Kuna does not
promise to admit a request under arbitrary saturation or keep evicting in an unbounded loop.

## Storage and recovery

### Owned directory and file format

Storage uses ordinary files in one owned local directory, with an ownership marker and exclusive
lock.

| Name/format      | Rule                                                                                               |
| ---------------- | -------------------------------------------------------------------------------------------------- |
| Complete object  | Lowercase hexadecimal key validated by `Key::object`                                               |
| Probe            | Fixed name                                                                                         |
| Private upload   | Canonical `.upload-{slot}-{generation}`: u32 slot, nonzero u64 generation, no leading zeros        |
| Ownership marker | `.kuna`                                                                                            |
| Envelope         | `KUNA0001`, 48 bytes: eight magic/version bytes, little-endian body length, 32-byte SHA-256 digest |

`ObjectKey` prevents HTTP/recovery adapters from constructing unchecked names. A prefix such as
`.upload-notes` does not prove ownership. Open only an existing, explicitly supplied directory.
Reject traversal, encoded aliases and symlink-following opens, including a symlink as the final
directory component. Create a first-use marker only after a successful empty enumeration.

This local format is not a frozen public interchange format. Earlier prototype caches have no
migration/compatibility support. Discard them and start with an empty directory.

### Bounded recovery

Recovery examines at most `2 * entries_max + uploads_max + 3` directory records. It removes private
files, validates complete files and rebuilds bounded metadata with Core admission/publication
accounting.

| Observation              | Recovery policy                                             |
| ------------------------ | ----------------------------------------------------------- |
| Invalid envelope/digest  | Miss                                                        |
| Capacity excess          | Can be discarded                                            |
| Unknown name             | Stop startup                                                |
| Enumeration or I/O error | Stop startup, never treat it as successful end-of-directory |

`rustix::fs::Dir` surfaces enumeration errors as results. Recovery allocation is startup work and
can vary with directory contents, within the record bound.

### Crash, power loss and corruption are different

| Failure       | Guarantee and limit                                                                                                                                                                     |
| ------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Process crash | Rename supplies complete-name replacement. A reply may be lost after publication. Recovery accepts only complete, verified files. The native lane kills/restarts with retained storage. |
| Power loss    | No persistence promise and no `fsync`. The entire cache may be lost. Atomic rename alone is not durability.                                                                             |
| Corruption    | Verification detects changed bytes, not a wrong client key/result. Trusted writers can store a structurally valid but incorrect compilation result.                                     |

The [Linux rename contract](https://man7.org/linux/man-pages/man2/rename.2.html) preserves open
files during replacement. The [fsync contract](https://man7.org/linux/man-pages/man2/fsync.2.html)
distinguishes file data from directory-entry persistence. No replication, custom storage engine,
direct I/O or stronger persistence policy is selected.

## Protocol and resource budget

### Accepted request profile

Parsing HTTP is not permission to use the cache. `httparse` supplies syntax. Kuna applies its own
request rules, and every response closes its connection.

| Boundary             | Rule                                                                                                             |
| -------------------- | ---------------------------------------------------------------------------------------------------------------- |
| Framing              | Strict CRLF heads and one numeric Content-Length                                                                 |
| Objects              | GET/PUT                                                                                                          |
| Collections          | PROPFIND with one `Depth: 0`, including collection type and `getlastmodified`                                    |
| MKCOL                | 405. Recognized collections already exist, so no storage directory is created.                                   |
| Operator observation | Inspection endpoint                                                                                              |
| Rejected features    | Duplicate lengths, transfer encoding, nonidentity content encoding, expectations and unsupported discovery depth |

Response heads share one bounded encoder in
[`server/response.rs`](../crates/kuna-server/src/server/response.rs). It supplies CRLF after every
line and the final blank line for both buffered and streamed responses. Handlers select named
response values whose status, body text and content type are declared in that module. Inspection and
collection responses borrow their encoded bodies only until encoding into the connection buffer.
Collection discovery uses an
[indented XML template](../crates/kuna-server/src/server/response/collection.xml). Its whitespace is
part of the body and included in `Content-Length`.

### Current capacities

| Resource                                   |                                                                  Capacity |
| ------------------------------------------ | ------------------------------------------------------------------------: |
| Connections / uploads / reads              |                                                              16 / 16 / 16 |
| Metadata entries                           |                   `--entries-max`, default 256, independent of disk bytes |
| Header bytes / fields per connection       |                                                               8,192 / 128 |
| Transfer bytes per connection              |                                                                    65,536 |
| Object body bytes                          |                                                                67,108,864 |
| Collection request body bytes              |                                                                     1,024 |
| Request lifetime                           |                        10,000 ms, absolute, not renewed by trickled input |
| Logical object bytes                       | `--disk-bytes-max` or the legacy third positional argument, default 1 GiB |
| Core pool payload bytes                    |                                   `--core-pool-bytes-max`, default 64 MiB |
| File operations in flight / queued         |                                                                     1 / 0 |
| Inspection entry/transfer records per page |                                                   At most 16 of each kind |

Named limits follow `STORAGE_DIRECTORY PORT` in any order. Do not repeat an option or combine named
and positional byte limits. Counts must be nonzero u32 values with representable allocation layouts.
The storage budget must fit at least one 48-byte envelope, and the Core-pool ceiling must be
positive.

Settings are validated before pool allocation, storage recovery and listener creation. Limits apply
at startup, not as an online resize. On restart, smaller limits can discard recognized excess cache
values or hit the existing recovery-record bound. Do not treat shrinking a store as a lossless
migration.

### Current memory ownership

Let E/U/R/C be entry/upload/read/connection capacities. Retained application heap storage is:

```text
M_heap_pools = E * sizeof(Entry) + U * sizeof(Upload) + R * sizeof(Read)
            + C * (header_bytes + transfer_bytes)
```

`Config::pool_bytes` validates counts/layouts and calculates the three Core pool payloads with
checked arithmetic before allocation. Startup rejects a result exceeding `--core-pool-bytes-max`.
Upload and reader capacities remain fixed at 16. Larger entry settings do not imply qualified
scaling performance.

These are three pool allocations and two buffer allocations per connection. `Server` and the fixed
connection-record array, including hash state, are stack-owned. The Rust global allocation meter
reports cumulative calls and requested bytes, not live heap usage. It also observes Rust
library/runtime startup and recovery allocations. Libc allocation, allocator bookkeeping, stack
reservation, kernel buffers and filesystem cache are separate. Use process CPU, RSS and resident
high-water marks in addition to allocation observations.

### Selected worker memory budget

For the selected worker architecture, retained storage also includes operation records and worker
stacks. With C connections, T transfer buffers, Q operation credits and W workers:

```text
M = core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

T/Q include preparing, queued, issued and completion-pending ownership. This is the selected
architecture's budget, not the current adapter's allocation layout. Worker-stack and runtime
overhead need measurement, separate from logical object bytes and kernel memory.

### Logical storage charges

Storage accounting obeys:

```text
reserved_bytes + stored_bytes <= disk_bytes_max
stored_bytes = live + reader-pinned retired + garbage charges
charge = declared_body_bytes + 48
```

This bounds logical object/envelope bytes, not physical device allocation. Block rounding,
directories, inodes and journal space are outside it. An operator needs headroom or a qualified
filesystem quota for a hard device-space ceiling. Disk-full is still a handled condition. The design
does not control the kernel page cache.

For a 1 MiB PUT, admission reserves 1 MiB plus 48 bytes. Chunks stream through a fixed buffer. Bytes
arriving with the head are copied once into that buffer. The adapter hashes and writes each body
byte. GET hashes one pass, then reads and transmits another. Cancellation releases the request slot
but preserves the full charge until cleanup.

## Inspection and test control

When admission fails, it helps to see what still owns the space. Inspection shows reservations,
storage charges and reader ownership without exposing the cached values.

### Schema and implementation owners

| Owner                                  | Responsibility                                                                                          |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| `crates/kuna-core/src/inspection.rs`   | Redacted Core page records and bounds, copied without application dependencies                          |
| `crates/kuna-server/src/inspection.rs` | Connection-phase tags, connection records and process capture, using facts supplied by the HTTP adapter |
| `crates/kuna-server/src/diagnostic.rs` | Encode the capture into bounded JSON                                                                    |

Pool records are not serializable. Schema version 1 defines field names/tags. Incompatible changes
require an explicit version change and consumer handling.

### Capture and pagination

`GET /_inspect` captures a page after a completed metadata transition. It reports schema versions,
process/adapter/Core event positions, connection phases, reservations, charges, transfer owners,
entry states, queue depth and rejection/failure counters. Failure names are static tags. Keys,
headers, credentials, paths and payloads are absent, including from error messages.

Admission counters count attempts, including failed admission followed by successful eviction/retry.
They are not counts of unique offered requests.

`?slot=N` advances the entry page. Pages are independent observations, not a frozen whole-store
snapshot. Discard a multipage view if event positions differ.

Caller-owned fixed buffers and immutable Core access bound inspection work/output. Serialization
cannot return partial success on buffer exhaustion. Tests compare authoritative state before/after
capture. Inspection costs CPU, a connection and scheduler time. Report that cost in measurements.

### Replay is not production control

The replay CLI explores pending/partial/duplicate/failed I/O, cancellation, publication, held reads,
eviction, restart and inspection. A fixed debugging history covers cancellation, slot reuse, stale
completion and success. Its reviewed snapshot retains the cleanup charge.

A bookmark binds compiler/source, configuration, the two-value initial store, seed, scheduler
version and event position. A seed alone is not portable across source changes. Full state restore
is absent: it would also need RNG, filesystem, pending-I/O and scheduler state. Production HTTP
exposes no fault injection, mutation control, rollback or simulation commands.

## Transport and access

### Current access boundary

Kuna binds only to the IPv4 loopback address. It has no TLS or authentication and assumes trusted
local accounts. Inspection shares that listener without a separate operator access control.

Do not expose this listener to a network or use it with untrusted writers. A reverse proxy alone
does not establish a qualified deployment. Protected remote access and service installation are not
supported by the current implementation.

### Selected remote access boundary

The selected design places Caddy in front of a protected Unix-socket upstream. This reuses
maintained TLS and authentication rather than adding custom cryptography to the cache. Caddy
supports
[Basic authentication with hashed credentials](https://caddyserver.com/docs/caddyfile/directives/basic_auth)
and
[Unix-socket upstreams](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#upstream-addresses).
This boundary is not installed or qualified.

```text
client ── TLS/auth ──> Caddy ── protected Unix socket ──> Kuna
operator ── separate protected boundary ──> inspection
```

| Boundary             | Selected access rule                                                                           |
| -------------------- | ---------------------------------------------------------------------------------------------- |
| Writers              | Only trusted writers may mutate objects.                                                       |
| Read-only clients    | GET and PROPFIND, not PUT or MKCOL. No anonymous fallback.                                     |
| Transport            | TLS protects credentials/payloads. Strip authorization headers before forwarding.              |
| Direct daemon access | Network clients cannot reach it. Socket/storage permissions prevent unprivileged local bypass. |
| Inspection           | Outside the public proxy, behind a separate protected operator boundary                        |
| Diagnostics/logs     | Never include credential values                                                                |

For sccache 0.18.0, `SCCACHE_WEBDAV_RW_MODE=READ_ONLY` skips the write probe, so read-only clients
need no probe-write exception. The
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup check](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318) ground this
choice. They do not establish executed authorization evidence.

## Design choices

These costs protect complete values, explicit ownership and bounded work. Reconsider a choice only
with evidence that its replacement preserves those guarantees.

### Ownership and capacity choices

| Choice                                  | Protects                                                       | Costs                                          |
| --------------------------------------- | -------------------------------------------------------------- | ---------------------------------------------- |
| One metadata owner and explicit handles | One transition order. Stale records cannot authorize new work. | Handle validation and explicit lifecycle state |
| Bounded arrays and rotating eviction    | Visible memory/work limits and operating failures              | Linear lookup and imperfect eviction           |
| Full replacement reservation            | Ownership of both old readers and new bytes                    | Rejection near capacity                        |

Alternatives and reasons to revisit:

- **Metadata owner:** a blocking request handler is simpler. Reconsider when owner CPU saturates
  while disk/network remain idle.
- **Arrays:** dynamic maps and unbounded LRU are an alternative. Reconsider when metadata cost
  dominates at accepted capacity.
- **Reservation:** reserving only the size difference is an alternative. Reconsider only with a
  reclamation policy that preserves reader and space bounds.

### Storage integrity choices

| Choice                         | Protects                                                         | Costs                      |
| ------------------------------ | ---------------------------------------------------------------- | -------------------------- |
| Private files plus rename      | Whole old/new value or miss                                      | Temporary space and rename |
| Verify before GET, then reread | Corruption detection before success without object-sized buffers | Hash pass and second read  |

- **Publication alternative:** writing directly to the final path. Reconsider only with another
  independently qualified complete-publication mechanism.
- **Verification alternative:** trusting disk/client validation. Reconsider when measured cost
  justifies an explicit integrity-contract decision.

### Access, observation and tooling choices

| Choice                                     | Protects                                                           | Costs                                                |
| ------------------------------------------ | ------------------------------------------------------------------ | ---------------------------------------------------- |
| External TLS/access boundary (selected)    | Reuse of maintained crypto/auth                                    | Proxy and deployment qualification                   |
| Bounded semantic inspection                | Diagnosis without secrets or whole-state copies                    | Schema maintenance and scheduler cost                |
| Real-Core simulation and independent model | Failure exploration without copying Core internals into the oracle | Scheduler/model maintenance and explicit assumptions |
| Standard tooling and one bounded encoder   | Familiar workflow and bounded diagnostics                          | Dependency/tool pins and a fixed writer              |

- **Access alternative:** a loopback-only product. Reconsider when operational/cross-boundary
  failures justify an in-process maintained library.
- **Inspection alternative:** ad hoc text logs. Reconsider when captures do not help reproduce or
  localize failures.
- **Simulation alternative:** separate examples. Reconsider when native defects repeatedly lie
  outside the selected seam.
- **Tooling alternative:** a custom lexical policy engine. Reconsider when a concrete missing
  invariant warrants a smaller specialized check.
