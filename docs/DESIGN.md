# Cache design

Stuva currently serves requests through one synchronous, loopback-only Rust adapter. This page
explains its state machine, ownership and resource limits, then describes the selected coordinator
design. That coordinator is not yet implemented. [Testing](TESTING.md) records what has run and what
remains untested. The [original Zig reports](../research/executable-design/RESULTS.md) describe the
historical implementation.

## Vocabulary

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

```text
HTTP adapter ───┐
                ├──> Core transitions and immutable inspection
simulator ──────┘          │
                          └── plain records, no OS/clock/RNG/allocation in transitions

HTTP adapter ──> Files ──> std + rustix
simulator ──────> modeled private files, complete values, pending I/O and pinned reads
independent model/checker ──> semantic values and ownership/resource observations
```

One metadata owner serializes every transition. `Core::new` allocates three boxed pools at startup.
Pool records and identity fields are private. Adapters receive copied descriptions through bounded
scans and generation-checked lookups. They cannot mutate authoritative records. After another
transition, they must revalidate an identity before issuing work. `Value` carries only key, length
and digest to storage, without metadata state or pins.

The real adapter and simulator call the same core. The independent oracle uses a simpler map of keys
to complete values, plus records for private operations and pinned values. It does not copy the
core's pool layout or eviction algorithm.

The server owns 16 connection slots. Each keeps its fixed header and transfer buffers across
requests. An active request owns its socket and phase-specific resources. For example, a GET moves
its pin and file through these phases:

```text
OpeningRead(pin) --> Verify(file + pin) --> Send(file + pin)
      |                    |
      +-- 500 response ----+--> Response(retained owner)
```

An error response does not settle the resources it retains. Closing the request drops its file
before releasing the pin or cancelling an upload. The connection keeps its buffers for reuse.
Runtime phases map to diagnostic tags, but those tags do not control execution.

A poll loop prevents an idle socket from monopolizing progress. Each turn transfers at most 64 KiB,
with only one synchronous file operation at a time. A slow filesystem syscall can still stall every
connection. Nonblocking sockets do not make disk I/O asynchronous.

### Selected coordinator boundary

The following boundaries are selected design, not an implemented asynchronous runtime. Keep one
application package plus xtask. Add modules when their responsibilities exist, not as empty
scaffolding.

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

The implemented core distinguishes entry, upload, reader and request identities. Operation identity
belongs to the future coordinator lifecycle. Pool identities retain the existing
`{slot, generation}` wire spelling. Identity is not resource ownership. A copied description cannot
authorize an effect after an intervening transition. Storage receives only immutable
value/publication facts, not a full metadata entry.

The coordinator owns phase-specific operation records, not a collection of unrelated optional
resources. A job moves its file, fixed transfer buffer and necessary hash state. A completion
returns them with its outcome and actual progress. The executor's rejection returns the unsubmitted
job so the owner can roll back admission. Successful submission retains its credit until application
of the outcome, not until dequeue or completion delivery. Ordinary errors do not bypass settlement.

Use one small private disk contract for real and simulated execution, with an associated owned file
type if needed. Keep runtime-specific `Send` bounds at the threaded boundary. The core must not
become generic over filesystem/runtime types. Do not introduce a general `Cache` trait, public SDK,
backend registry or hypothetical remote-storage implementation. A replacement must preserve failure,
publication, reader-lifetime and cleanup semantics, not just method signatures.

For an upload, the coordinator reserves metadata and acquires bounded operation resources, submits
owned work, applies returned progress, and either issues the next step or settles the operation. A
client disconnect suppresses its response. It cannot release a file, buffer, charge or fence owned
by outstanding work. Late request notifications reject by identity, but the physical operation still
receives settlement. Ambiguous/lost outcomes retain ownership and stop affected admission rather
than falsely reclaim resources or blindly retry publication.

Initially one coordinator-owned namespace fence serializes read-open, publication and eviction until
both the filesystem result and metadata transition are applied. It does not serialize private chunks
or reads through open files. A token's lifetime alone does not prove result-application ordering.
Existing reads and eviction must obey this fence while the upload path migrates. New namespace
operations can wait behind one slow operation. Per-key fencing requires a later explicit contract
change and evidence.

The selected executor uses four workers and eight total operation credits. The shared bounded queue
uses a receiver mutex only for dequeue, never I/O or core state. Per-worker round-robin queues can
strand work behind a stalled worker and are not selected. Workers never borrow a reusable request
record or mutate metadata. For Q credits:

```text
available + preparing + queued + executing + awaiting_application = Q
```

Channel occupancy alone is insufficient. Buffers have their own equally bounded ownership equation.
Not every operation needs a transfer buffer. No hidden buffer pool may grow with queued work.
Shutdown stops admission, drains and applies outcomes, then joins workers under the assumption that
issued calls return. Safe Rust and `join` cannot cancel a permanently blocked syscall. Worker
startup, panic/disconnect, wakeups, permanent stalls and process-stop policy still require
implementation and native qualification. An ownership exercise or deterministic model does not
establish those facts.

## Upload and publication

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

Cancellation before publication moves the full reservation to garbage accounting. The upload slot
can be reused, but private storage and outstanding I/O retain independent ownership. Late chunk
notifications are rejected by upload generation and offset. Cancellation during publication cannot
undo rename. `cancel_upload` rejects that state. The adapter must apply `published` or an observed
`publication_failed` result even after disconnection. Unknown outcomes cannot use the failure path.

No synchronous file call remains in flight after it returns. The bounded collector retries private
unlink independently of connection lifetime. Failed unlink retains both charge and entry slot. Only
successful cleanup, including confirmed absence, permits reaping. Dropping a `File` is not that
proof.

## Reads, replacement and eviction

A read pins a live entry and opens its file before the owner can process another metadata
transition. Replacement unlinks the old name, not an existing reader's descriptor. The old entry
stays charged until the file closes and its last reader releases it.

GET checks envelope length and digest against metadata, then verifies the body before sending
HTTP 200. It rereads the same file to stream the response. This trades a second read for bounded
memory. The protected directory must have no external writers. Verification cannot rule out a new
hardware read error between verification and transmission. A transmission error closes the
connection short. Client archive validation remains additional defense.

Admission can scan the fixed metadata pool once and evict at most one unpinned live value before
retrying once. Selection rotates through the array. It is not LRU. A partial scan rejected sparse
stores despite an eligible victim, so the bound is the configured entry count. Pinned values, full
pools or insufficient reservation budget can reject admission. There is no admission promise under
arbitrary saturation or hidden unbounded eviction loop.

## Storage and recovery

Storage uses ordinary files in one owned local directory, with an ownership marker and exclusive
lock. Object names are lowercase hexadecimal keys validated by `Key::object`. The private
`ObjectKey` representation prevents HTTP and recovery adapters from constructing unchecked storage
names. The probe has a fixed name. Private names are canonical `.upload-{slot}-{generation}` with a
u32 slot and nonzero u64 generation, without leading zeros. A prefix such as `.upload-notes` does
not establish ownership. Path traversal, encoded aliases and symlink-following opens are rejected.
Only an existing, explicitly supplied directory can be opened. The final directory component cannot
be a symlink. A first-use marker is created only after a successful empty enumeration.

The preserved `STUVA001` envelope is 48 bytes: eight magic/version bytes, a little-endian body
length and a 32-byte SHA-256 digest. The `.stuva-prototype` marker is also unchanged. Rust can
recover complete values in this Zig-foundation format. No cache-loss migration is needed for this
port. This is not a frozen public interchange format. A future format change needs an explicit
migration or cache-loss policy.

Recovery examines at most `2 * entries_max + uploads_max + 3` directory records. It removes private
files, validates recognized complete files and rebuilds bounded metadata using core
admission/publication accounting. Invalid envelopes/digests become misses. Capacity excess can be
discarded. Unknown names and enumeration/I/O errors stop startup. `rustix::fs::Dir` surfaces
enumeration errors as results. An error is not successful end-of-directory. Recovery allocation is
startup work and can vary with the directory contents, within the record bound.

Distinguish three failures:

- **Process crash:** ordinary rename supplies complete-name replacement. A reply may be lost after
  publication. Recovery accepts only complete, verified files. The native lane kills and restarts
  with retained storage.
- **Power loss:** success does not promise persistence. There is no `fsync`. The entire cache may be
  lost. Atomic rename alone does not establish durability.
- **Corruption:** verification detects changed bytes, not whether the client's key or result is
  correct. Trusted writers can still store a structurally valid but incorrect compilation result.

The [Linux rename contract](https://man7.org/linux/man-pages/man2/rename.2.html) preserves open
files during replacement. The [fsync contract](https://man7.org/linux/man-pages/man2/fsync.2.html)
distinguishes file data from directory-entry persistence. No replication, custom storage engine,
direct I/O or stronger persistence policy is selected.

## Protocol and resource budget

`httparse` supplies HTTP syntax, not Stuva's request rules. Stuva accepts strict CRLF heads, single
numeric Content-Length, object GET/PUT, collection PROPFIND and operator inspection. Recognized
collections already exist for this profile. MKCOL returns 405 rather than creating storage
directories. Stuva rejects duplicate lengths, transfer encoding, nonidentity content encoding,
expectations and unsupported discovery depth. PROPFIND requires one `Depth: 0` and includes
collection type and `getlastmodified`. Every response closes its connection.

Default capacities:

| Resource                                   |                                           Capacity |
| ------------------------------------------ | -------------------------------------------------: |
| Connections / uploads / reads              |                                       16 / 16 / 16 |
| Metadata entries                           |         256, independently bounded from disk bytes |
| Header bytes / fields per connection       |                                        8,192 / 128 |
| Transfer bytes per connection              |                                             65,536 |
| Object body bytes                          |                                         67,108,864 |
| Collection request body bytes              |                                              1,024 |
| Request lifetime                           | 10,000 ms, absolute, not renewed by trickled input |
| Logical object bytes                       |                      CLI-configured, default 1 GiB |
| File operations in flight / queued         |                                              1 / 0 |
| Inspection entry/transfer records per page |                            At most 16 of each kind |

Let E/U/R/C be entry/upload/read/connection capacities. Retained application heap storage is:

```text
M_heap_pools = E * sizeof(Entry) + U * sizeof(Upload) + R * sizeof(Read)
            + C * (header_bytes + transfer_bytes)
```

These are three pool allocations and two buffer allocations per connection. `Server` and the fixed
connection-record array, including hash state, are stack-owned. The Rust global allocation meter
reports cumulative calls and requested bytes, not live heap usage. It also observes Rust
library/runtime startup and recovery allocations. These are not the old Zig allocator's four scoped
startup allocations and cannot be compared as identical metrics. Libc allocation, allocator
bookkeeping, stack reservation, kernel buffers and filesystem cache are separate. Use process CPU,
RSS and resident high-water marks in addition to allocation observations.

The selected worker budget is:

```text
M = core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

Select C=16, T=8, Q=8 and W=4 initially. T/Q include preparing, queued, issued and
completion-pending ownership. Do not add a hidden object-sized buffer. Measure worker-stack and
runtime overhead with that adapter.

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

`src/inspection.rs` owns the transport-independent schema, record bounds and connection-phase tags.
The core produces a redacted page. The HTTP adapter gathers connection and process observations,
then serializes the capture through `diagnostic::encode`. Pool records are not serializable.
Existing field names and tags are unchanged. A future CLI or agent adapter can consume the same
bounded representation. Stuva does not embed an LLM-provider API. New operation/credit records must
identify applied state, not imply an atomic observation of worker internals. Incompatible schema
changes require an explicit version change and consumer handling.

`GET /_inspect` captures a page at a completed metadata-transition boundary. JSON includes schema
versions, process/adapter/core event positions, connection phases, reservations, charges, transfer
owners, entry states, queue depth and rejection/failure counters. Failure names are static tags,
never filesystem paths or credential-bearing error messages. Admission counters count attempts,
including an initial capacity failure followed by successful eviction/retry. Keys, headers,
credentials, paths and payloads are absent.

`?slot=N` advances the entry page. Each page is independent. Discard a multipage view if event
positions differ. It is not a frozen whole-store snapshot. Inspection uses caller-owned fixed
buffers and immutable core access. Serialization cannot return a partial successful body when output
exceeds the buffer. It examines bounded entries, transfers and connections. Tests compare
authoritative state before/after capture. Inspection still consumes CPU, a connection and scheduler
time. Measurements must report its cost.

The replay CLI runs a seeded prefix with pending/partial/duplicate/failed I/O, cancellation,
publication, held reads, eviction, restart and inspection. A separate debugging history captures
cancellation, slot reuse, stale completion and success. Its reviewed snapshot retains the cleanup
charge.

A bookmark binds compiler/source, model configuration, initial store, seed, scheduler version and
event position. The model starts from two specified complete values. A seed alone is not portable
across source changes. No full simulator-state restore exists. It would also need RNG, modeled
filesystem, pending-I/O and scheduler state. Production HTTP exposes no fault injection, mutation
control, rollback or simulation commands.

## Transport and access decision

Remote sharing uses an existing TLS/authentication terminator, not custom cryptography. Select
**Caddy 2.11.7** for the first qualified deployment. Official documentation supports
[Basic authentication with hashed credentials](https://caddyserver.com/docs/caddyfile/directives/basic_auth)
and
[Unix-socket upstreams](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#upstream-addresses).
Use sccache username/password configuration over TLS. Read-only clients set
`SCCACHE_WEBDAV_RW_MODE=READ_ONLY`. The
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup check](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318) show that
this skips the write probe. Read-only clients need no probe-write exception. This is a
source-grounded decision, not an executed authorization test.

The installed daemon must use a protected Unix socket behind the proxy. Network clients cannot reach
it directly. Deployment qualification must prove:

- Authenticated read-only clients can GET and PROPFIND, but cannot PUT or MKCOL.
- Only trusted writers can mutate objects. No anonymous fallback exists.
- TLS protects credentials and payloads. Authorization headers are stripped before forwarding.
- Inspection is not publicly proxied and has a separate protected operator boundary.
- Unprivileged local users cannot bypass policy through the socket or storage directory.
- Credential values never enter diagnostics or ordinary logs.

The current loopback listener assumes trusted local accounts. Caddy is selected, not installed or
tested. Remote authorization, protected transport and installation belong to later daemon
integration.

## Consequential choices and disproof criteria

| Choice                                     | Protected invariant / clarity                                   | Simpler alternative            | Cost                                                 | Evidence that changes the choice                                             |
| ------------------------------------------ | --------------------------------------------------------------- | ------------------------------ | ---------------------------------------------------- | ---------------------------------------------------------------------------- |
| One metadata owner and explicit handles    | One transition order, stale records cannot authorize new work   | Blocking request handler       | Queues/handles for later disk concurrency            | Owner CPU saturation while disk/network remain idle                          |
| Bounded arrays and rotating eviction       | Visible memory/work limits and operating failures               | Dynamic maps and unbounded LRU | Linear lookup and imperfect eviction                 | Metadata cost dominates at accepted capacity                                 |
| Private files plus rename                  | Whole old/new value or miss                                     | Write directly to final path   | Temporary space and rename                           | Another independently qualified complete-publication mechanism               |
| Full replacement reservation               | Old readers and new bytes both retain owners                    | Reserve only size difference   | Rejection near capacity                              | A different reclamation policy preserves reader and space bounds             |
| Verify before GET, then reread             | Detect corruption before success without object-sized buffers   | Trust disk/client validation   | Hash pass and second read                            | Measured cost justifies an explicit integrity-contract decision              |
| External TLS/access boundary               | Reuse maintained crypto/auth                                    | Loopback-only product          | Proxy and deployment qualification                   | Operational/cross-boundary failures justify an in-process maintained library |
| Bounded semantic inspection                | Diagnosis without secrets or whole-state copies                 | Ad hoc text logs               | Schema maintenance and scheduler cost                | Captures do not help reproduce or localize failures                          |
| Real-core simulation and independent model | Explore failures without copying core internals into the oracle | Separate examples              | Scheduler/model maintenance and explicit assumptions | Native defects repeatedly lie outside the selected seam                      |
| Standard tooling and one bounded encoder   | Familiar workflow and bounded diagnostics                       | Custom lexical policy engine   | Dependency/tool pins and a fixed writer              | A concrete missing invariant warrants a smaller specialized check            |

## Maintained-source disposition

Rust modules own core policy, protocol, files, synchronous serving, bounded diagnostics and
simulation. One small xtask owns contributor orchestration. Cargo owns compilation and caching. The
existing Python native/candidate/client runners remain the only client/process fixture family.

The Zig foundation is preserved at `a3f184d` on `zig-foundation`, with its original reports, source
hashes and [source archive](../research/executable-design/evidence/source-dbc98f90955a.tar.gz). Rust
replaces the active Zig build/runtime/checker files and their applicable proof owners. There is no
parallel maintained Zig product, copied research ledger, public SDK or second simulation framework.
Worker integration must extend this core and its oracle rather than fork synchronous semantics.
