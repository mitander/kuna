# Design

Kuna stores compiler results in ordinary files. The goals are fast service from a full cache,
predictable resource use and straightforward operation.

One metadata owner controls visibility and resource accounting. Admission reserves capacity before
disk work starts. Uploads stay private until complete, and readers can retain an old value through
replacement. The selected coordinator separates disk execution from metadata processing while
retaining ownership of work that outlives a request.

This is the design being built. The current server is synchronous and loopback-only. Engine owns
Core and the private-body-write lifecycle. Disk workers, coordinated namespace/read lifecycles and
protected remote access remain unimplemented. The [README](../README.md) covers running the current
code.

- [Uploads and cleanup](#upload-and-publication)
- [Readers, replacement and eviction](#reads-replacement-and-eviction)
- [Metadata and disk work](#metadata-and-disk-work)
- [Storage and recovery](#storage-and-recovery)
- [Protocol and budgets](#protocol-and-resource-budget)
- [Inspection and test control](#inspection-and-test-control)
- [Transport and access](#transport-and-access)

## Upload and publication

A PUT arrives with a client key and a declared length. The key looks like a content hash, but it
names the client's compilation inputs, not the bytes we're about to store. Two complete uploads
under the same key can contain different bytes. We keep our own SHA-256 digest of the body.

Path, framing and length checks come first. Admission then reserves an upload record, a new entry
and enough space for the entire body plus its 48-byte envelope. The file hasn't been created yet,
but the space has already been claimed. Accepting a request and hoping there will be room when it
finishes would let concurrent uploads overcommit the store.

The adapter creates a private generation-named file and records ownership before its first fallible
write. Chunks go through a fixed buffer. `written_bytes` advances only after a successful write. At
the declared length, Kuna finishes the digest and seals the entry. Publication writes the envelope
and renames the private file over the key's filename. The owner applies that physical result to
metadata before allowing another namespace operation, then reports success.

A second writer for that key receives 409 while the first private entry exists. The old complete
value remains available until publication, unless admission pressure has already evicted it. An
interrupted replacement may therefore leave the old value or a miss. It must never leave a partially
uploaded value available to readers.

### Why uploads stay private

In the first client experiment, we interrupted a 4,550-byte upload after forwarding 2,275 bytes. The
WebDAV server, [rclone 1.75.2](https://github.com/rclone/rclone/releases/tag/v1.75.2), kept the
truncated file. On the next GET it returned that file with HTTP 200.
[sccache](https://github.com/mozilla/sccache/tree/v0.18.0) rejected the archive, compiled the result
again and replaced it. The next build hit the repaired entry.

Client archive checks recovered the build, but the server had already returned an incomplete object.
Kuna's private uploads keep interrupted writes out of the visible namespace without depending on
that client recovery.

### Cancellation and cleanup

Cancelling a receiving or ready upload releases its request's reservation and moves the full charge
to garbage. The request slot is reusable. The private file still needs cleanup, and issued I/O still
needs its outcome applied. Those owners outlive the request that started them.

Late chunks carry the old upload generation and offset and cannot advance a replacement request. A
bounded collector retries private unlink independently of the connection. Failed unlink keeps the
entry and its charge. Successful cleanup, including confirmed absence, permits reaping. Closing the
descriptor alone doesn't tell us whether the file was removed.

Publication has a different cancellation rule. Once it begins, `cancel_upload` rejects cancellation.
The owner must apply `published` or an observed `publication_failed`, even if there's nobody left to
receive a reply. A lost reply or unknown rename outcome cannot be treated as a failed publish and
retried blindly. Retain ownership and stop affected admission until the outcome is resolved.

## Reads, replacement and eviction

A read pins a live entry and opens its file before another conflicting transition proceeds.
Replacing the filename leaves that open descriptor referring to the old file. New readers open the
replacement. The old reader carries on from the same file it started with.

This matters to storage accounting. Take a 1 KiB value A and replace it with a 2 KiB value B while a
GET still holds A. Each file also has a 48-byte envelope. With enough room and no other operations:

<a id="replacement-with-an-active-reader"></a>

| Point               | New GET sees | Existing GET holds | Reserved bytes | Stored bytes |
| ------------------- | ------------ | ------------------ | -------------: | -----------: |
| B is private        | A            | A                  |          2,096 |        1,072 |
| B is published      | B            | A                  |              0 |        3,168 |
| Existing GET closes | B            | Nothing            |              0 |        2,096 |

At publication the directory no longer names A, but its bytes still occupy storage. Its last reader
closes the file, releases the pin, and only then can the charge go away. Reserving just the size
difference between A and B would miss this overlap. We reserve B in full, which can reject a
replacement near capacity even when the new body is smaller.

The file must close before its pin is released. This also applies to an error response that retains
a file and pin while it is being sent. Request phases own those resources explicitly. A diagnostic
phase tag is only a report of that state.

### Why read a GET twice?

Kuna checks the envelope length and digest against metadata, then reads and hashes the body before
sending HTTP 200. It seeks back and reads the same file to stream the response. This costs a hash
pass and a second read, but avoids needing an object-sized buffer to verify the value first.

The storage directory must have no external writers. Verification can't prevent a new hardware read
error on the second pass. If transmission fails, the connection closes. Client archive validation
provides another check on the received result.

Skipping verification before 200 would change the integrity contract. It needs an explicit decision
supported by measurements and independent qualification, rather than being slipped into a faster
read path.

### Admission and eviction

Entry lookup is a linear scan. Eviction rotates through the fixed entry array, selecting an unpinned
live value. Admission can scan the pool once, evict one value and retry once. A shorter scan could
miss the only eligible victim in a sparse pool. Evicting repeatedly until a request fits would let
one request keep the owner busy for much longer.

We accept the resulting rejections: several evictions might have made room, but the one-victim
policy gives each request a bound on its work. Pins, full pools or insufficient reserved space can
still prevent admission. An index or a different eviction policy needs measurements showing where
this one fails at the intended capacity, plus its own resource bounds.

## Metadata and disk work

Core owns the entry, upload and reader pools and decides visibility and logical charges. Pool
storage is allocated at startup. A transition neither allocates nor reads a clock, calls the OS or
generates randomness. The adapter supplies those facts. One owner applies the transitions in order.

That order is useful when a physical operation and its metadata update have to agree. It also means
metadata processing is serialized. If that work saturates a CPU while disk and network are idle, we
have a reason to revisit the choice.

<a id="selected-coordinator-boundary"></a>

The selected product has three crates plus the optional developer tool `xtask`. Core owns concrete,
deterministic visibility, identity, admission and accounting transitions. The coordinator in
`kuna-engine` owns one private Core, pending operations, credits, admission rollback, namespace
fences and settlement. The server owns HTTP, local files, real workers, process lifecycle and
diagnostic transport. The package direction is server -> engine -> core. Server also uses Core's
identities and immutable facts, but has no mutable-metadata bypass around Engine.

Simulation exercises production Engine coordination and settlement as well as Core for private
writes. Engine privately owns the single Core in both serving and simulation. Jobs move a private
descriptor, hash state and a fixed buffer through preparation, submission, execution and
application. Known partial/error outcomes return those resources and the actual successful prefix.
Cancellation suppresses delivery to the old upload but does not release its operation or storage
ownership.

The real executor remains synchronous. The simulator supplies scheduling and modeled execution, not
a second coordinator. Upload setup/publication, read/verification and eviction still use narrow
transitional Engine methods with synchronous namespace obligations. Their physical coordination,
namespace fences and real worker delivery/failure/shutdown remain to be implemented. The
private-write cut does not qualify those future lifecycles.

```text
HTTP / simulator --calls--> coordinator --calls--> Core
                                 |  ^
                            jobs |  | completions
                                 v  |
                                 executor --I/O--> files
```

_Figure 1. Selected architecture. Call arrows show control flow. Job/completion arrows show
ownership transfer of files, buffers, hash state and outcomes. The independent oracle is omitted._

Each operation has an identity and a phase record that owns its state. Jobs take files, fixed
buffers and hash state into I/O. Ordinary success and failure return the resources, actual partial
progress and a physical outcome. Rejected submission returns its job, allowing admission to roll
back. The coordinator applies each physical outcome exactly once, including outcomes belonging to
obsolete requests.

Real and modeled execution use the same small private operation interface. Core remains concrete and
independent of filesystem and runtime types. Thread-specific `Send` requirements belong at the
worker boundary. Further traits, packages or backend machinery need a demonstrated ownership or
access-pattern benefit. Cross-crate Rust interfaces are private implementation contracts, not a
supported SDK. HTTP, configuration, diagnostics and installation behavior are the external
interfaces. Tests must not require wider visibility or mutable pool exposure.

### Keeping namespace operations in order

Rename can finish before the coordinator applies its completion. In that interval, a reader opening
the new filename against old metadata could get the wrong file. A coordinator-owned fence holds
read-open, publication and eviction apart until both the filesystem result and metadata transition
are applied. Holding a token without enforcing that order would accomplish nothing.

```text
acquire fence --> namespace I/O --> result ready --> apply result to Core --> release fence
```

_Figure 2. Known-outcome path for read-open, publication and eviction. Unknown or lost outcomes keep
the fence held instead of reaching release._

Private write chunks and already-open readers don't need this fence. They can progress while it is
held if they have the resources to do so. Other namespace work waits for it. Ambiguous or lost
outcomes retain the fence and resources and stop affected admission.

### Credits and buffers

Workers share a bounded job queue. Its receiver mutex is held for dequeue, never across I/O or a
Core transition. Per-worker round-robin queues could leave work behind a stuck worker while another
worker is free.

A dequeue doesn't free an operation credit. That operation still exists, and its completion can
still be waiting for the owner to apply it. With Q credits:

```text
available + preparing + queued + executing + awaiting_application = Q
```

Transfer buffers have a separate bound because some operations don't need one. Counting channel
occupancy would miss both executing jobs and unapplied completions. The starting budgets are:

| Resource          |      Count | What it bounds                                                 |
| ----------------- | ---------: | -------------------------------------------------------------- |
| Data connections  |         16 | Admitted client connections                                    |
| Operation credits |          8 | Preparing, queued, executing and unapplied operations together |
| Transfer buffers  | 8 × 64 KiB | Buffers owned by operations, separately from credits           |
| Disk workers      |          4 | Concurrent disk execution                                      |

The current Engine validates `0 < buffers_max <= operations_max <= 16` before allocation or
admission. The serving profile uses eight credits and eight fixed buffers. Rejected submission
returns the job in Preparing state. Explicit rollback returns its buffer and credit without applying
bytes. Receiving a completion alone releases neither. Cleanup cannot reap an entry while any write
for that entry remains pending, including an unapplied or missing outcome. The adapter must still
close the returned descriptor and observe unlink before releasing its charge.

The selected worker shutdown stops admission, drains and applies outcomes, then joins the workers.
This relies on issued filesystem calls returning. Safe Rust and `join` cannot cancel a permanently
blocked syscall. Worker startup, panic, disconnect, completion delivery and shutdown need actual
worker tests.

<a id="vocabulary"></a>

### Keys, identities and copies

`Key::Object(ObjectKey)` contains exactly 64 validated lowercase hex bytes. `Key::Probe` is
separate. The stored-byte `Digest` is a 32-byte SHA-256 value. Neither certifies the compilation
result.

- `RequestId(u64)` is monotonic within the process. It is issued to admitted reads/uploads, not
  every HTTP request.
- `EntryId`, `UploadId` and `ReaderId` each identify one incarnation of an entry record, upload
  record or pinned read, respectively.
- An operation identity identifies a disk operation, separate from its request and pool records.

The three pool identity types have private slot and generation fields. Entry records can be private,
live, retired or garbage. Uploads track their entry and written position through receiving, ready
and publishing states. Reads pin entries.

A copied handle identifies one use of a slot. It doesn't retain the resource. Adapters get bounded,
copied descriptions and revalidate before issuing work. Storage gets immutable key, length and
digest facts, not metadata records or pins.

Generations never wrap. A slot at `u64::MAX` is unavailable until restart, and request identity
exhaustion rejects new requests. Pool capacities cannot exceed `u32::MAX`. No old completion
survives the process restarting. Diagnostic counters saturate.

## Storage and recovery

Kuna uses an explicitly supplied local directory, an ownership marker and an exclusive lock. First
use requires a successful enumeration showing that the directory is empty. Later opens reject
symlink following, including a symlink as the final directory component. An unknown file isn't ours
to remove just because its name resembles a private upload.

Complete objects use the validated lowercase hexadecimal key as their filename. The probe is
`probe`, and the ownership marker is `.kuna`. Private uploads use `.upload-{slot}-{generation}`,
with a canonical u32 slot and nonzero u64 generation, without leading zeros.

The 48-byte object envelope contains eight magic/version bytes (`KUNA0001`), a little-endian body
length and a 32-byte body digest.

`ObjectKey` keeps unchecked names out of the storage interface. `.upload-notes`, for example,
doesn't match the private-file grammar and doesn't establish ownership.

Recovery examines at most `2 * entries_max + uploads_max + 3` directory records. It removes
recognized private files, verifies complete files and rebuilds bounded metadata through Core's
admission/publication transitions.

An invalid envelope or digest makes the value a miss. Recognized values beyond capacity can be
discarded. An unknown name, enumeration error or I/O error stops startup.

[`rustix::fs::Dir`](https://docs.rs/rustix/latest/rustix/fs/struct.Dir.html) returns enumeration
errors as results, so an error cannot masquerade as the end of the directory. Recovery can allocate
at startup within the record bound.

A process crash may lose a reply after publication. Recovery accepts complete, verified files, and
rename preserves open readers across replacement. That is the boundary checked by native kill and
restart tests. There is no fsync or acknowledged power-loss persistence policy. The entire cache may
be lost after power loss.

The Linux [rename](https://man7.org/linux/man-pages/man2/rename.2.html) and
[fsync](https://man7.org/linux/man-pages/man2/fsync.2.html) contracts explain the distinction
between name replacement, open files and persistence. No replication, custom storage engine or
direct I/O is selected. The local format is not a frozen public interchange format. Changes require
an explicit compatibility or cache-loss policy. Earlier prototype caches have no migration support.

## Protocol and resource budget

The protocol is the request profile of sccache 0.18.0. [httparse](https://docs.rs/httparse/) parses
HTTP syntax, then Kuna checks paths, framing and resource admission. Object paths are
`/rust-ci/v1/a/b/c/KEY`, with the first three lowercase-hex key digits repeated as fanout. The
startup probe is `/rust-ci/v1/.sccache_check`. Matching uses exact ASCII spellings, without decoding
aliases into filesystem paths. Traversal and encoded aliases are rejected.

GET and PUT operate on objects. PROPFIND requires exactly one `Depth: 0` and reports collection type
and `getlastmodified`. Recognized collections already exist, so MKCOL returns 405 and creates no
directory. Every response closes the connection.

Heads use strict CRLF framing. A supplied Content-Length must be numeric and unique. Duplicate
lengths, transfer encoding, nonidentity content encoding, expectations and unsupported discovery
depth are rejected. Parsing alone gives no authority to open a file or claim cache capacity.

Response declarations and head encoding share one bounded owner in
[`server/response.rs`](../crates/kuna-server/src/server/response.rs). It supplies CRLF after each
line and the final blank line for buffered and streamed responses. The
[collection XML](../crates/kuna-server/src/server/response/collection.xml) keeps its indentation as
body bytes included in Content-Length. Collection and inspection bodies are borrowed until encoding
into the connection buffer. Output exhaustion is an error, not partial success.

The current startup form is:

```text
kuna STORAGE_DIRECTORY PORT [DISK_BYTES_MAX]
     [--disk-bytes-max N] [--entries-max N] [--core-pool-bytes-max N]
```

Named limits follow the directory and port in any order. Repeated options and mixing named and
positional byte limits are errors. Counts must be nonzero u32 values with representable allocation
layouts. The storage budget must fit one 48-byte envelope, and the Core-pool ceiling must be
positive. Validation happens before pool allocation, recovery and binding. Limits apply at startup.
Reducing them can discard recognized excess values or hit the recovery-record bound. Shrinking a
store is not a lossless migration.

| Resource                                       |                                                Current limit |
| ---------------------------------------------- | -----------------------------------------------------------: |
| Connections / uploads / reads                  |                                                 16 / 16 / 16 |
| Entries                                        |                                 `--entries-max`, default 256 |
| Head bytes / fields per connection             |                                                  8,192 / 128 |
| Transfer buffer per connection                 |                                                 65,536 bytes |
| Object body                                    |                                             67,108,864 bytes |
| Collection request body                        |                                                  1,024 bytes |
| Absolute request lifetime                      |                     10,000 ms, not renewed by trickled input |
| Logical object bytes                           | `--disk-bytes-max` or legacy positional value, default 1 GiB |
| Core pool payloads                             |                      `--core-pool-bytes-max`, default 64 MiB |
| Synchronous file operations in flight / queued |                                                        1 / 0 |
| Inspection entries / transfers per page        |                                      At most 16 of each kind |

Pool exhaustion, conflict, oversized input, disconnect and disk-full are operating conditions. They
get an observable failure or the documented cache-loss policy. Unexpected metadata/state failures
propagate to the driver and stop serving. They cannot be flattened into ordinary capacity responses.

Logical storage follows:

```text
reserved_bytes + stored_bytes <= disk_bytes_max
stored_bytes = live + reader-pinned retired + garbage charges
charge = declared_body_bytes + 48
```

This counts logical body and envelope bytes. Filesystem block rounding, directories, inodes and the
journal need headroom or a qualified device quota. The kernel page cache is outside this bound.

The synchronous server retains three Core pools and two buffers per connection. Engine additionally
preallocates operation records, buffer-slot descriptors and separately bounded transfer buffers. For
entry/upload/read/connection capacities E/U/R/C, Q credits and T operation buffers:

```text
M_heap_pools = E * sizeof(Entry) + U * sizeof(Upload) + R * sizeof(Read)
            + C * (header_bytes + transfer_bytes)
            + Q * sizeof(OperationRecord) + T * (sizeof(BufferSlot) + transfer_bytes)
```

- **Core pools:** `Config::pool_bytes` checks counts, layouts and arithmetic before allocating and
  rejects results above the ceiling. Upload/read capacities remain 16.
- **Connection storage:** `Server` and the fixed connection array, including hash state, are
  stack-owned. Each connection retains its request-prefix and transfer buffers.
- **Transfer path:** the prefix can include body bytes received with the head. Those bytes first
  enter the connection transfer buffer. A PUT chunk is copied into an operation-owned buffer before
  disk execution, so no job borrows reusable connection storage. This cut retains both buffer sets.
  PUT hashes and writes each byte, while GET hashes one pass and sends a second.
- **Loop progress:** at most 64 KiB is transferred per turn. A synchronous call has settled when it
  returns, but a stuck call stalls the whole server.

The selected worker layout moves transfer storage into its bounded operation buffers and adds worker
stacks. With C data connections, T buffers, Q credits and W workers:

```text
M = core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

T/Q include preparing, queued, issued and completion-pending owners. Operator admission has a
separate bounded budget. Worker stacks/runtime overhead need measurement. The Rust allocation meter
counts calls and requested bytes over time, including library/runtime startup and recovery. Live
heap, allocator bookkeeping, libc, stacks, kernel buffers and filesystem cache need separate
observations. Process CPU, RSS and high-water memory complement the allocation count. Raising an
entry limit doesn't establish scaling performance.

### Performance tradeoffs

Measure service from a populated cache under mixed reads, uploads and reclamation. Track successful
throughput, read/write tail latency, useful retention, CPU and memory at declared resident counts.
Ordinary files keep payloads outside the metadata pools, but filesystem cache still consumes memory.
Include cleanup and proxy companions when comparing deployments. Low empty-store RSS or fast
rejection doesn't establish useful service.

Keep full replacement reservations and verification before HTTP 200. Their overlap, hashing and
second read are accepted costs of the ownership and integrity contracts. Measure pool scans,
hashing, copying, filesystem work and coordinator contention separately under a populated cache.
Larger entry pools, worker overhead and cold-page reads need measurement. Neither a larger startup
limit nor a same-root warm build establishes production scalability or fresh-worker usefulness.

## Inspection and test control

`GET /_inspect` captures bounded pages after completed metadata transitions. It reports schema
versions, process/adapter/Core event positions, connection phases, reservations, charges, transfer
owners, entry states, queue depth and rejection/failure counters. Failure names are static tags.
Keys, headers, credentials, paths and payloads stay out, including from error messages.

Core owns its page records and bounds in `crates/kuna-core/src/inspection.rs`. Engine owns bounded
operation/credit records in `crates/kuna-engine/src/inspection.rs`. Application records and capture
belong to `crates/kuna-server/src/inspection.rs`, and bounded JSON encoding to `diagnostic.rs`. HTTP
supplies observations and transports the response. It doesn't define the schema. Pool records aren't
serializable.

Aggregate schema version 2 adds the `engine` observation. Its operation/credit records use version
1, and Core's nested schema remains version 1. Pool identity spelling stays `{slot, generation}`.
Operation identities are separate from request and pool identities. Available credits exclude
preparing, queued, executing and awaiting-application work. These are applied-state facts, not a
claim about an executor's instantaneous scheduling. The synchronous adapter applies writes before
returning to HTTP dispatch, so ordinary HTTP captures observe settled write operations.

Incompatible changes require a version change and consumer handling. `?slot=N` advances the entry
page. Pages are independent observations, so discard a multipage view if event positions differ. The
event position is in-process ordering, not a durable log. Admission counters count attempts,
including a failed admission followed by eviction/retry, rather than unique offered requests.

Capture uses immutable Core access and caller-owned fixed buffers. Buffer exhaustion cannot return
partial success. Tests compare authoritative state before and after capture. Measure the connection,
CPU and scheduler time spent on observation.

A diagnostic capture records what was observed. A replay bookmark identifies compiler/source,
configuration, initial state, seed, scheduler version and event prefix so that history can be rerun.
A seed alone won't reproduce it across source changes. Restoring state would also need RNG,
filesystem, pending-I/O and scheduler state. Production HTTP exposes no fault injection, mutation
control or rollback. Human and agent tools stay outside the runtime.

Simulation runs production Engine/Core transitions against a simpler independent value/resource
model. Production assertions check impossible internal relationships. The oracle checks values,
owners, charges and pending operations after each event and must catch defects without relying on
those assertions. Fixed important schedules and semantic snapshots remain alongside generated
histories. They describe behavior, not private pool layouts.

The current simulator schedules private writes through production Engine, including cancellation,
late/duplicate notifications and partial/error completion. Independent resource owners check credits
and buffers at the coordination boundaries. Publication/read/eviction namespace effects remain
modeled through the transitional synchronous boundary, not their future owned operation lifecycles.
Simulation cannot supply kernel behavior. If native defects repeatedly fall outside the model,
revisit that boundary rather than just adding seeds. [TESTING](TESTING.md) has the actual histories,
observers and commands.

## Transport and access

<a id="selected-remote-access-boundary"></a>

The planned deployment is one unprivileged Kuna service, [Caddy](https://caddyserver.com/docs/) for
TLS and authentication, and owned local ext4 storage on SSD. The selected starting OS is Debian 13
Linux x86-64 with baseline CPU settings. Read-only clients, writers and operators have separate
access.

Write access covers the whole cache: a writer can replace an entry regardless of who created it. A
writer can submit a structurally valid but incorrect compilation result, and a body checksum can't
identify that mistake.

```text
client   --TLS/auth--> Caddy --protected Unix socket--> Kuna cache routes
operator --------separate protected access-----------> Kuna inspection/readiness
```

_Figure 3. Selected access paths. The public proxy excludes inspection and readiness. The operator
transport and its admission mechanism remain open._

Caddy supports
[hashed Basic credentials](https://caddyserver.com/docs/caddyfile/directives/basic_auth) and
[Unix-socket upstreams](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#upstream-addresses).
The proxy adds a failure boundary and configuration we have to test with the client. If that split
proves impractical, a maintained in-process library is an alternative. Custom cryptography isn't.

Read-only credentials permit GET and PROPFIND, and deny PUT and MKCOL. There is no anonymous
fallback. TLS protects credentials and payloads. Authorization headers are stripped before
forwarding, and credentials stay out of source, logs, diagnostics and captures. Network clients
cannot bypass Caddy to reach the daemon. Socket and storage permissions prevent unprivileged local
bypass.

Public cache routes are explicitly allowed. Malformed/encoded aliases and public inspection or
readiness routes are denied. Operator access has its own protected boundary. In sccache 0.18.0,
`SCCACHE_WEBDAV_RW_MODE=READ_ONLY` skips the write probe, so no probe-write exception is needed. See
the [released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup code](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).

Readiness distinguishes startup/recovery, healthy operation, data saturation, unknown physical
outcomes and draining. A running process alone doesn't establish it. When the owner remains
runnable, operator requests need a bounded route independent of exhausted data slots/credits. If the
owner itself can't execute, a bounded external probe reports timeout or unavailability. It cannot
cancel a permanently blocked syscall.

<a id="provisional-operating-contract"></a>

The starting workload is clean ripgrep 15.2.0 debug builds with Rust 1.98.0 and sccache 0.18.0,
without path remapping. Each worker's cached artifacts must match that worker's uncached reference.
Cross-root byte equality is not required. The pinned Rust client hashes the compilation working
directory and most Cargo environment values, including path inputs. Different worker roots therefore
lose reuse even when sources match. Kuna does not rewrite client keys to hide this limitation.
Matching compiler-visible paths and other key inputs require separate qualification.

Kuna requires no client companion. Builds use sccache directly with the configured backend. Python
fixtures and `xtask` are optional developer commands for external qualification and measurement. A
relay required by ordinary builds would add deployment, failure and maintenance obligations. That
needs an explicit product decision, regardless of its implementation language. An experimental fault
relay is a test fixture, not a supported user route.

The selected allowance remains five seconds of additional whole-build outage cost, measured against
each trial's matched uncached reference. Include startup, cache attempts, retries, local compilation
and client retirement. A renewable per-request timeout alone cannot establish it. Server or Caddy
request deadlines do not bound repeated client waits or an unreachable backend. Direct sccache has
not yet met this allowance. A relay-assisted experiment does not resolve it. Supported sccache
configuration or upstream client behavior still needs qualification. Revising the target requires an
explicit operating-policy decision and affected requalification.

Client disconnect or deadline does not cancel server publication, release charges or establish that
a PUT failed. A lost publication reply remains unknown to the client, even when an independent
observer establishes the complete stored value. Existing server settlement rules remain unchanged.
Finite cleanup also relies on issued OS calls returning. A timeout cannot retire a permanently
blocked syscall.

Useful capacity, proxy settings and the installed two-host route still require qualification.
Measurements can revise settings with explicit reasons while preserving publication, ownership and
access rules. The service must preserve these rules through installation, readiness, restart,
upgrade and safe removal, with an explicit cache-data retention policy.

Experimental Linux x86-64 0.1.0 needs correctness, protected access and resource-lifecycle evidence,
including worker failure and shutdown, plus the assembled installed client/operator journey. A
production release follows use of that experimental release. Performance comparisons inform the
work. A universal win over another cache is not a release condition.
