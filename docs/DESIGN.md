# How Kuna works

Start with two requests: a PUT replacing a value and a GET still reading the old one. The new bytes
must stay private until complete. The old reader must keep its file, even after replacement. Those
two facts explain much of the ownership and accounting below.

The running Rust adapter is synchronous and loopback-only. The
[selected coordinator](#selected-coordinator-boundary) and
[remote access boundary](#selected-remote-access-boundary) describe chosen architecture that is not
yet implemented. [Testing](TESTING.md) explains how current guarantees are checked and what remains
unqualified.

## Provisional operating contract

Kuna targets one trusted Rust team using sccache's WebDAV backend. The initial workload is the
existing [pinned ripgrep clean-build fixture](TESTING.md#linux-client-and-benchmark-qualification),
not every Rust workspace. Initial sizing retains the
[current metadata and byte budgets](#protocol-and-resource-budget), rather than projecting larger
capacity from one build.

The selected server profile is Debian 13 Linux x86-64 with baseline CPU settings and owned local
ext4 storage on SSD. The [coordinator](#selected-coordinator-boundary) and
[protected remote access boundary](#selected-remote-access-boundary) remain selected architecture,
not current capabilities. Cross-root reuse, outage behavior, capacity costs and proxy behavior still
need qualification. Measurements may revise this provisional profile, but not weaken complete-value,
ownership or access guarantees merely to improve a result.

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
package metadata and lints. `crates/kuna-core` owns policy, typed keys and identities, accounting
and bounded Core observations. It depends on serialization traits, not HTTP, storage or the server.
`crates/kuna-server` owns CLI/configuration, HTTP, local storage, simulation and aggregate
inspection. Its package name is `kuna-server`, its binary remains `kuna`, and it is the default
workspace member. `xtask` remains contributor tooling.

```text
HTTP adapter ───┐
                ├──> Core transitions and immutable inspection
simulator ──────┘          │
                          └── plain records, no OS/clock/RNG/allocation in transitions

HTTP adapter ──> Files ──> std + rustix
simulator ──────> modeled private files, complete values, pending I/O and pinned reads
independent model/checker ──> semantic values and ownership/resource observations
```

One metadata owner decides which values are visible and how much space is charged. It serializes
every transition. `Core::new` allocates three boxed pools at startup. Pool records and identity
fields are private. Inspection encodes pool identities as `{slot, generation}`.

Copying an identity does not keep its value alive or grant permission to change it. Adapters receive
copied descriptions through bounded scans and generation-checked lookups. They cannot mutate
authoritative records. After another transition, they must revalidate an identity before issuing
work. `Value` carries only key, length and digest to storage, without metadata state or pins.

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

Sending a 500 response does not close the file or release its pin. The response can still own
resources that need settlement. Closing the request drops its file before releasing the pin or
cancelling an upload. The connection keeps its buffers for reuse. Diagnostic tags describe these
phases, but do not control execution.

A poll loop prevents an idle socket from monopolizing progress. Each turn transfers at most 64 KiB,
with only one synchronous file operation at a time. A slow filesystem syscall can still stall every
connection. Nonblocking sockets do not make disk I/O asynchronous.

### Selected coordinator boundary

This is the selected asynchronous architecture, not the current adapter. It separates metadata
policy from physical I/O so a slow private disk operation need not stall unrelated admissible work.
One owner still applies every metadata transition.

The first working owned-write coordinator introduces `kuna-engine`. The selected dependency
direction is server → engine → core, with server → core also allowed for identities and immutable
value facts. There is no Engine package or coordinator API in the current synchronous application.
Core stays concrete and I/O-free, without an application-wide common-types package.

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

Operation identities belong to this coordinator lifecycle. They do not replace entry, upload, reader
or request identities, and an identity is not resource ownership. Phase-specific operation records
own their state. Jobs move files, fixed transfer buffers and necessary hash state into disk work.
Completions return them with the physical outcome and actual progress. Rejected submission returns
the unsubmitted job so admission can roll back.

The client going away does not make its disk work go away. Cancellation suppresses the response, not
settlement. Outstanding work keeps its file, buffer, charge and namespace fence until its outcome is
applied, even after request-slot reuse. Ambiguous or lost outcomes retain ownership and stop
affected admission rather than falsely reclaiming resources or blindly retrying publication.

A small private disk contract supports real and simulated execution. Core does not become generic
over a filesystem or runtime. Threaded `Send` requirements stay at the worker boundary. This seam
exists to preserve the same ownership rules in production and controlled execution, not to provide a
public SDK or hypothetical remote-storage backend.

Suppose a rename has finished, but Core still describes the old value. Another namespace operation
must not run against that old metadata. One coordinator-owned fence therefore covers read-open,
publication and eviction until both the filesystem result and metadata transition are applied. A
token's lifetime alone does not prove this ordering.

Private chunks and reads through already-open files do not need the fence. This trades namespace
concurrency for one explicit ordering rule: a slow namespace operation can delay others.

Workers share a bounded job queue. Its receiver mutex covers dequeue, never I/O or Core state.
Per-worker round-robin queues can strand work behind a stalled worker. Operation credits survive
dequeue and completion delivery until the coordinator applies the outcome. For Q credits:

```text
available + preparing + queued + executing + awaiting_application = Q
```

Buffers have a separate bounded ownership equation. Not every operation needs a transfer buffer.
Queue occupancy alone cannot establish either bound, and queued work cannot create a hidden growing
buffer pool. Initially select four workers, eight operation credits and eight 64-KiB transfer
buffers. This bounds owned work independently of the 16 connection slots.

Shutdown stops admission, drains and applies outcomes, then joins workers assuming issued calls
return. Safe Rust and `join` cannot cancel a permanently blocked syscall. These are design
obligations, not claims of executed worker or shutdown qualification.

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

If a client disconnects before publication, its private file still needs cleanup. Cancellation moves
the full reservation to garbage accounting. The upload slot can be reused, but private storage and
outstanding I/O retain independent ownership. Late chunk notifications are rejected by upload
generation and offset.

Once publication starts, cancellation cannot undo rename. `cancel_upload` rejects that state. The
adapter must apply `published` or an observed `publication_failed` result even after disconnection.
An unknown outcome cannot use the failure path.

No synchronous file call remains in flight after it returns. The bounded collector retries private
unlink independently of connection lifetime. Failed unlink retains both charge and entry slot. Only
successful cleanup, including confirmed absence, permits reaping. Dropping a `File` is not that
proof.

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

Storage uses ordinary files in one owned local directory, with an ownership marker and exclusive
lock. Object names are lowercase hexadecimal keys validated by `Key::object`. The private
`ObjectKey` representation prevents HTTP and recovery adapters from constructing unchecked storage
names. The probe has a fixed name. Private names are canonical `.upload-{slot}-{generation}` with a
u32 slot and nonzero u64 generation, without leading zeros. A prefix such as `.upload-notes` does
not establish ownership. Path traversal, encoded aliases and symlink-following opens are rejected.
Only an existing, explicitly supplied directory can be opened. The final directory component cannot
be a symlink. A first-use marker is created only after a successful empty enumeration.

The `KUNA0001` envelope is 48 bytes: eight magic/version bytes, a little-endian body length and a
32-byte SHA-256 digest. The ownership marker is named `.kuna`. This is a local storage format, not a
frozen public interchange format. Earlier prototype caches are unsupported. Discard them and start
with an empty directory. There is no migration or compatibility handling.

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

Parsing HTTP is not permission to use the cache. `httparse` supplies the syntax. Kuna applies its
own request rules: strict CRLF heads, single numeric Content-Length, object GET/PUT, collection
PROPFIND and operator inspection. Recognized collections already exist for this profile. MKCOL
returns 405 rather than creating storage directories. Kuna rejects duplicate lengths, transfer
encoding, nonidentity content encoding, expectations and unsupported discovery depth. PROPFIND
requires one `Depth: 0` and includes collection type and `getlastmodified`. Every response closes
its connection.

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
library/runtime startup and recovery allocations. Libc allocation, allocator bookkeeping, stack
reservation, kernel buffers and filesystem cache are separate. Use process CPU, RSS and resident
high-water marks in addition to allocation observations.

For the selected worker architecture, retained storage also includes operation records and worker
stacks. With C connections, T transfer buffers, Q operation credits and W workers:

```text
M = core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

T/Q include preparing, queued, issued and completion-pending ownership. This is the selected
architecture's budget, not the current adapter's allocation layout. Worker-stack and runtime
overhead need measurement, separate from logical object bytes and kernel memory.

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

`crates/kuna-core/src/inspection.rs` owns redacted Core page records and their bounds. Core produces
these copied observations without application dependencies. `crates/kuna-server/src/inspection.rs`
adds connection-phase tags, connection records and process capture. The HTTP adapter supplies those
facts, and `crates/kuna-server/src/diagnostic.rs` encodes the capture into bounded JSON. Pool
records are not serializable. Schema version 1 defines the field names and tags. Kuna does not embed
an LLM-provider API. Incompatible schema changes require an explicit version change and consumer
handling.

`GET /_inspect` captures a page at a completed metadata-transition boundary. JSON includes schema
versions, process/adapter/core event positions, connection phases, reservations, charges, transfer
owners, entry states, queue depth and rejection/failure counters. Failure names are static tags,
never filesystem paths or credential-bearing error messages. Admission counters count attempts,
including an initial capacity failure followed by successful eviction/retry. Keys, headers,
credentials, paths and payloads are absent.

`?slot=N` advances the entry page. A busy cache can change between pages, so each page is an
independent observation. Discard a multipage view if event positions differ. It is not a frozen
whole-store snapshot.

Inspection uses caller-owned fixed buffers and immutable core access. Serialization cannot return a
partial successful body when output exceeds the buffer. It examines bounded entries, transfers and
connections. Tests compare authoritative state before and after capture. Inspection still consumes
CPU, a connection and scheduler time. Measurements must report its cost.

The replay CLI runs a seeded prefix with pending/partial/duplicate/failed I/O, cancellation,
publication, held reads, eviction, restart and inspection. A separate debugging history captures
cancellation, slot reuse, stale completion and success. Its reviewed snapshot retains the cleanup
charge.

A bookmark binds compiler/source, model configuration, initial store, seed, scheduler version and
event position. The model starts from two specified complete values. A seed alone is not portable
across source changes. No full simulator-state restore exists. It would also need RNG, modeled
filesystem, pending-I/O and scheduler state. Production HTTP exposes no fault injection, mutation
control, rollback or simulation commands.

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

The access rules are:

- Only trusted writers may mutate objects. Read-only clients may GET and PROPFIND, not PUT or MKCOL.
  No anonymous fallback exists.
- TLS protects credentials and payloads. The proxy strips authorization headers before forwarding.
- Network clients cannot reach the daemon directly. Socket and storage permissions prevent bypass by
  unprivileged local users.
- Inspection stays outside the public proxy, behind a separate protected operator boundary.
- Credential values never enter diagnostics or ordinary logs.

For sccache 0.18.0, `SCCACHE_WEBDAV_RW_MODE=READ_ONLY` skips the write probe, so read-only clients
need no probe-write exception. The
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup check](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318) ground this
choice. They do not establish executed authorization evidence.

## Design choices

The second GET pass costs I/O. Full replacement reservations cost space. They stay because they
protect complete values and active readers. Each choice below has a cost and a reason to reconsider
it.

| Choice                                     | What it protects                                                | Simpler alternative            | Cost                                                 | When to reconsider                                                           |
| ------------------------------------------ | --------------------------------------------------------------- | ------------------------------ | ---------------------------------------------------- | ---------------------------------------------------------------------------- |
| One metadata owner and explicit handles    | One transition order, stale records cannot authorize new work   | Blocking request handler       | Handle validation and explicit lifecycle state       | Owner CPU saturation while disk/network remain idle                          |
| Bounded arrays and rotating eviction       | Visible memory/work limits and operating failures               | Dynamic maps and unbounded LRU | Linear lookup and imperfect eviction                 | Metadata cost dominates at accepted capacity                                 |
| Private files plus rename                  | Whole old/new value or miss                                     | Write directly to final path   | Temporary space and rename                           | Another independently qualified complete-publication mechanism               |
| Full replacement reservation               | Old readers and new bytes both retain owners                    | Reserve only size difference   | Rejection near capacity                              | A different reclamation policy preserves reader and space bounds             |
| Verify before GET, then reread             | Detect corruption before success without object-sized buffers   | Trust disk/client validation   | Hash pass and second read                            | Measured cost justifies an explicit integrity-contract decision              |
| External TLS/access boundary (selected)    | Reuse maintained crypto/auth                                    | Loopback-only product          | Proxy and deployment qualification                   | Operational/cross-boundary failures justify an in-process maintained library |
| Bounded semantic inspection                | Diagnosis without secrets or whole-state copies                 | Ad hoc text logs               | Schema maintenance and scheduler cost                | Captures do not help reproduce or localize failures                          |
| Real-core simulation and independent model | Explore failures without copying core internals into the oracle | Separate examples              | Scheduler/model maintenance and explicit assumptions | Native defects repeatedly lie outside the selected seam                      |
| Standard tooling and one bounded encoder   | Familiar workflow and bounded diagnostics                       | Custom lexical policy engine   | Dependency/tool pins and a fixed writer              | A concrete missing invariant warrants a smaller specialized check            |
