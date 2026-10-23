# Design

A client is reading a cached result when another starts replacing it. The writer disconnects halfway
through. The first reader still has its file open, and the unfinished replacement still occupies
space. What should the next GET see? Which bytes can the cache safely stop counting?

Those are different questions. Renaming a file changes what a new reader opens, not what an existing
reader holds. Ending a request doesn't remove its private file or settle a write already in
progress. Kuna tracks visibility and resource ownership separately so neither event can make
occupied space disappear from the accounts.

The aim is useful service from a full cache, with predictable resource use and ordinary operation.
Files provide storage and rename semantics. One metadata owner decides visibility and logical
charges. That separation lets disk execution change without redefining a complete value or
forgetting who still owns it.

## Implementation and qualification status

The current server executes disk calls synchronously and binds loopback only. Implementation and
qualification are separate: an existing path may have bounded test coverage, while a selected
architecture still needs both code and observations.

| Area                         | Implementation                                                                                                                                        | Qualification                                                                                                                                                                                 |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Upload lifecycle             | Serving and simulation share Engine's owned setup, body-write, publication and cleanup operations. Engine privately owns Core.                        | Simulation checks credits, buffers, cancellation and held outcomes. Native tests observe partial files, rename/unlink and pinned descriptors across application.                              |
| Read and eviction lifecycles | Serving and simulation use owned read-open, verification, streaming and eviction jobs with the shared namespace fence. Execution remains synchronous. | Fixed histories hold results, cancel reads in every pending phase and challenge independent pin, credit, buffer and fence observations. Native tests observe descriptors and unlink outcomes. |
| Real workers                 | Planned. Real disk execution remains synchronous.                                                                                                     | Actual startup, failure, disconnect, completion-delivery and shutdown checks are outstanding.                                                                                                 |
| Protected remote service     | TLS/authentication, protected operator access and service installation are not implemented.                                                           | Proxy, permissions and the assembled installed client/operator journey remain unqualified.                                                                                                    |

The mechanisms below describe current behavior or identify selected but unimplemented paths.
[TESTING](TESTING.md) explains what each observation establishes. [README](../README.md) covers
running the current server.

- [Upload publication and cleanup](#upload-and-publication)
- [Reading, replacement and eviction](#reads-replacement-and-eviction)
- [Disk coordination and resource owners](#metadata-and-disk-work)
- [Storage ownership and recovery](#storage-and-recovery)
- [HTTP protocol and resource limits](#protocol-and-resource-budget)
- [Applied-state inspection and replay](#inspection-and-test-control)
- [Protected cache and operator access](#transport-and-access)
- [Client reuse and outage limits](#provisional-operating-contract)

<a id="upload-and-publication"></a>

<a id="keep-uploads-private-until-publication"></a>

## Upload publication

Writing a request body straight into the object's filename makes incomplete bytes available under
the same name as a complete result. If the writer disappears, the next GET can inherit the damage.
Storing bytes is easy. Knowing when they are safe to serve needs another step.

<a id="why-uploads-stay-private"></a>

<a id="what-the-interrupted-upload-experiment-showed"></a>

### Interrupted-upload experiment

The first client experiment interrupted a 4,550-byte upload to
[rclone 1.75.2](https://github.com/rclone/rclone/releases/tag/v1.75.2) after forwarding 2,275 bytes.
Rclone kept the truncated file and returned it with HTTP 200 on the next GET.

[sccache](https://github.com/mozilla/sccache/tree/v0.18.0) rejected the archive, compiled the result
again and replaced the damaged entry. A later build hit the repaired value. The build recovered, but
the server had called an incomplete value a successful read and left the repair to the client.

Kuna gives unfinished uploads private names that GET cannot open. An interrupted file may need
cleanup, but it cannot become a cache hit. Only a complete, sealed body can proceed to publication.

```text
                           seal, publish, apply
        ┌──────────────┐                          ┌────────────┐
body ─→ │ private file │ ───────────────────────→ │  readable  │
        └───────┬──────┘                          └────────────┘
                │ cancel before publish
                ↓
        ┌───────┴──────┐     cleanup succeeds     ┌────────────┐
        │   garbage    │ ───────────────────────→ │ reclaimed  │
        └──────────────┘                          └────────────┘
```

The boxes are storage states, not worker queues. Arrows show order in the current synchronous
server. The upper path requires a complete body and successful publication. The lower path cancels
before publication starts. After that boundary, the publication owner must settle the physical
outcome instead of cancelling the upload.

<a id="from-private-file-to-public-name"></a>

<a id="write-privately-then-publish-a-complete-result"></a>

### Publication lifecycle

A PUT brings a client key and a declared length. Although the key resembles a content hash, it
identifies compilation inputs, not the stored bytes. Two complete uploads under the same key can
differ. Kuna records a separate SHA-256 body digest to check storage integrity. That digest cannot
tell whether the compiler result belongs to the key.

1. **Validate and reserve.** Check the path, framing and length before admission. Then reserve an
   upload record, a new entry and the full body charge, including its 48-byte envelope. No file
   exists at this point. Reserving first stops concurrent uploads from spending the same capacity.
2. **Create and write privately.** Create the generation-named private file and record its owner
   before any fallible write. Even a partial placeholder-envelope write can leave a file to remove.
   Body chunks pass through fixed buffers and owned Engine jobs. Engine applies the actual
   successful prefix, including bytes written before a later error. `written_bytes` counts
   acknowledged progress, not bytes merely received from the socket.
3. **Seal, publish and apply.** Once the declared length is written, finish the digest and seal the
   entry. Publication writes the final envelope and renames the private file over the object's
   filename. Apply that physical result to Core before another read-open, publication or eviction
   proceeds. Only then report success. A later request must not see a new filename with old
   bookkeeping.

While the private entry exists, a second writer for its key gets 409. The previous complete value
stays readable until publication unless admission pressure has already evicted it. An interrupted
replacement can therefore leave the old value or a miss. It cannot leave a partial upload for GET.

This requires temporary space and a full replacement reservation. The benefit is a publication
boundary enforced by the server, rather than a hope that each client will detect and repair an
unfinished value.

<a id="cancel-an-upload-without-forgetting-its-work"></a>

### Cancellation and cleanup

Cancelling a receiving or ready upload releases its reservation and moves the full charge to
garbage. Its upload slot can be reused. Its private file and any issued I/O still have owners and
still need settlement. The request's lifetime isn't the lifetime of everything it started.

A late chunk carries the old upload generation and offset, so it cannot advance the replacement
request. A bounded collector retries private unlink without depending on the connection. Failed
unlink retains the entry and charge. Successful cleanup, including confirmed absence, permits
reaping. A closed descriptor alone is not evidence that the file is gone.

Once publication starts, `cancel_upload` refuses cancellation. The owner must apply `published` or
an observed `publication_failed`, even if the client has left. A missing reply or unknown rename
outcome is not a failed publication to retry blindly. Keep ownership and stop affected admission
until the outcome is resolved. A timeout cannot undo filesystem work.

<a id="read-replace-and-evict-complete-values"></a>

## Reads, replacement and eviction

A read pins a live entry and opens its file before a conflicting transition can proceed. If a
replacement is renamed over that filename, the descriptor still refers to the old file. New readers
open the replacement. The original reader finishes the version it opened.

Both versions can occupy storage at once. Consider replacing a 1 KiB value A with a 2 KiB value B
while a GET holds A. Each has a 48-byte envelope. Assuming enough capacity and no other operations,
the accounts look like this:

<a id="replacement-with-an-active-reader"></a>

| Point               | New GET sees | Existing GET holds | Reserved bytes | Stored bytes |
| ------------------- | ------------ | ------------------ | -------------: | -----------: |
| B is private        | A            | A                  |          2,096 |        1,072 |
| B is published      | B            | A                  |              0 |        3,168 |
| Existing GET closes | B            | Nothing            |              0 |        2,096 |

Publication removes A's name, not the storage held by its reader. The last reader must close the
file and release its pin before A's charge can disappear. Reserving only the size difference would
miss this overlap. Kuna reserves B in full, even if that means rejecting a smaller replacement near
capacity.

Close a file before releasing its pin. An error response that retains a file and pin while sending
has the same obligation. Put those resources in the request phase that owns them. A diagnostic phase
tag reports that ownership. It must not control a second copy of the state machine.

<a id="why-read-a-get-twice"></a>

<a id="verify-a-get-before-sending-http-200"></a>

### GET verification

Before sending HTTP 200, Kuna checks the envelope length and digest against metadata, then reads and
hashes the body. It seeks back to stream the same file in a second pass. That costs another read and
a hash pass. It also avoids retaining an object-sized verification buffer.

This assumes no external writers in the storage directory. Verification cannot prevent a new
hardware read error during the second pass. A transmission failure closes the connection, and the
client's archive validation provides another check on what arrived.

Removing verification before 200 changes the integrity contract. It needs an explicit decision,
measurements and independent qualification. It isn't just a faster implementation of the same read.

<a id="admit-an-upload-under-storage-pressure"></a>

### Admission and eviction

Lookup scans the entry array. Before selecting an eviction victim, admission rejects a
body-plus-envelope charge larger than the total configured logical byte budget. Eviction cannot make
that upload fit even in an empty store, so it must not discard useful values. Core owns this budget
calculation. The executable regression checks the 104-byte budget against a 105-byte charge,
retained bodies, unchanged ownership and private files.

Eviction rotates through the fixed entry array to find an unpinned live value. Admission can scan
the pool once, evict one value and retry once. A shorter scan could miss the only eligible victim in
a sparse pool. Repeated eviction until an upload fits could occupy the metadata owner for much
longer on one request.

The current policy chooses bounded work over finding every possible admission. An upload can be
rejected even when several evictions would have made room. Pins, full pools and insufficient
reserved space can also keep it out. Other failed pressure admissions can still evict a value
without admitting the upload. The pre-eviction check is not a general side-effect-free rejection
promise.

A bounded scan is not necessarily a cheap scan. Measure useful admissions and retention at the
intended entry count, as well as work per request. Fast rejection isn't the goal. An index or
another eviction policy needs evidence of where this one falls short and bounds on its own costs.

<a id="metadata-and-disk-work"></a>

<a id="coordinate-disk-work-through-one-metadata-owner"></a>

## Coordination and resource ownership

Core decides visibility and logical charges using entry, upload and reader pools allocated at
startup. Its transitions don't allocate, call the OS, read a clock or generate randomness. The
adapter supplies external facts, and one owner applies transitions in order.

That owner makes physical outcomes and metadata updates easier to order, but also concentrates
metadata work. If it saturates a CPU while disk and network sit idle, the design needs another look.
A work bound limits cost per operation. It doesn't establish sufficient throughput.

<a id="selected-coordinator-boundary"></a>

<a id="one-coordinator-for-serving-and-simulation"></a>

<a id="share-coordination-between-serving-and-simulation"></a>

### Production coordination and simulation

The selected product separates three responsibilities into three crates, with `xtask` as an optional
developer tool:

- Core implements concrete, deterministic transitions for visibility, identity, admission and
  accounting.
- `kuna-engine` owns one private Core and coordinates pending operations, credits, admission
  rollback, namespace fences and settlement.
- The server handles HTTP, local files, real workers, process lifecycle and diagnostic transport.

Dependencies run `kuna-server` → `kuna-engine` → `kuna-core`. The server also uses Core's identities
and immutable facts. It has no route around Engine for mutable metadata access.

Private writes already follow this split in serving and simulation. A job owns its private
descriptor, hash state and fixed buffer through preparation, submission, execution and application.
A known partial or error outcome returns those resources with the actual successful prefix.
Cancelling the request suppresses old progress delivery, not ownership of the operation or storage.

Real disk execution is still synchronous. Serving and controlled simulation use the same owned jobs,
completions and settlement for upload setup/body/publication/cleanup, read-open, verification,
streaming and eviction. The synchronous read-open and eviction compatibility methods are removed.
Real worker delivery, failure and shutdown remain unimplemented and unqualified.

```text
                       ┌──────────────┐              ┌──────┐
HTTP / simulator ────→ │    Engine    │ ──calls────→ │ Core │
                       └───┬──────┬───┘              └──────┘
                           │      ↑
                      jobs │      │ completions
                           ↓      │
                       ┌───┴──────┴───┐
                       │   executor   │ ──I/O──→ files
                       └──────────────┘
```

_Figure 1. Selected architecture. Calls transfer control. Jobs and completions transfer ownership of
files, buffers, hash state and outcomes. The independent oracle isn't shown._

Each operation has an identity and phase record of its own. All disk work shares one job/completion
envelope and one credit phase machine. Operation-specific payloads own execution and metadata
settlement, so adding work does not require another submission or notification lifecycle. Jobs take
files, fixed buffers and hash state into I/O. Ordinary success and failure return those resources,
partial progress and a physical outcome. Rejected submission returns the job so admission can roll
back. The coordinator applies each outcome exactly once, including work whose request is now
obsolete.

Real and modeled execution share a small private operation interface. Core stays concrete and
independent of filesystem or runtime types. Put thread-specific `Send` requirements at the worker
boundary. Additional traits, packages or backend machinery need a concrete ownership benefit or
measured access pattern.

These cross-crate Rust interfaces are private implementation contracts, not a supported SDK. The
external interfaces are HTTP, configuration, diagnostics and installation behavior. Tests must work
without wider visibility or mutable pool exposure.

<a id="keeping-namespace-operations-in-order"></a>

<a id="fence-namespace-changes-until-metadata-is-applied"></a>

### Namespace fences

An owned rename can finish before the coordinator applies its completion. Opening the new filename
against old metadata in that interval could give a reader the wrong file. The coordinator therefore
fences read-open, publication and eviction until both the filesystem result and metadata transition
have been applied. Releasing at rename would leave the very gap the fence is meant to close.

```text
acquire ─→ namespace I/O ─→ result ready ─→ apply to Core ─→ release
   │                                                            │
   └──────────────────────── fence held ────────────────────────┘
```

_Figure 2. A known outcome reaches metadata application and release. An unknown or lost outcome
keeps the fence held._

Private chunks and already-open readers don't need that fence. They can progress while it is held if
resources allow. Other namespace work and new upload admission wait. An ambiguous or lost outcome
retains the fence and credit, and cannot be retried as an observed failure.

Engine claims publication's fence during preparation. Rejected submission returns the job, and
rollback releases its unissued fence. Acceptance moves the upload to noncancellable Publishing.
Read-open claims the same fence when it pins metadata and releases it only when the adapter applies
the open result, including failure. Eviction claims it at victim selection and releases it after
successful metadata application or observed unlink failure. Unknown outcomes keep the fence held.
Read-open and eviction each own an operation credit and an operation-identity fence. Cancelling an
issued open retains both its pin and fence until application closes any returned file. Rejected
submission returns the job for rollback without issuing I/O. Failed unlink retains the visible value
and charge, while an unapplied successful unlink keeps its charge and fence.

<a id="credits-and-buffers"></a>

<a id="budget-in-flight-operations-and-buffers"></a>

### Operation credits and buffers

The selected workers share a bounded queue. Its receiver mutex protects dequeue only, never I/O or a
Core transition. Separate round-robin queues could leave work behind a stuck worker while another
worker has nothing to do.

Taking a job out of the queue doesn't return its operation credit. The job still exists, and its
completion may later wait for the coordinator. For Q credits, every operation must remain in the
account:

```text
available + retired + preparing + queued + executing + awaiting_application = Q
```

Buffers have a separate bound because not every operation needs one. Queue occupancy alone misses
both running jobs and unapplied completions. The selected starting budgets are:

| Resource          |      Count | What it bounds                                                 |
| ----------------- | ---------: | -------------------------------------------------------------- |
| Data connections  |         16 | Admitted client connections                                    |
| Operation credits |          8 | Preparing, queued, executing and unapplied operations together |
| Transfer buffers  | 8 × 64 KiB | Buffers owned by operations, separately from credits           |
| Disk workers      |          4 | Concurrent disk execution                                      |

The current Engine checks `0 < buffers_max <= operations_max <= 16` before allocation or admission.
Serving uses eight credits and eight fixed buffers. Uploads, reads and eviction share the credit
pool. Body writes, verification and streaming take transfer buffers. Open, publication and unlink
jobs need a credit but no transfer buffer. Exhausted operation generations retire permanently and
are reported separately from available credits. A rejected submission returns the job in Preparing
state. Explicit rollback returns its credit and any buffer without applying bytes. Merely receiving
a completion returns neither. Setup returns a created descriptor even after a partial envelope
failure. Application cancels failed setup and retains its full cleanup charge. Failed unlink retains
that charge for retry, while successful unlink releases it only at application.

An entry cannot be reaped while any write for it remains pending, including an unapplied or missing
outcome. Before releasing its charge, the adapter must close the returned descriptor and observe
unlink.

Verification moves the descriptor, hash state and one fixed buffer into each bounded job. Engine
permits streaming only after the complete body matches the pinned digest, including an empty body.
Streaming uses the same descriptor, then copies the returned chunk into connection-owned output at
application. Partial reads retain actual progress even on error. EOF or failure after HTTP 200
closes the stream rather than completing it successfully. An error response can retain a failed
read's file and pin until connection close.

Cancelling pending read work suppresses delivery, not settlement. Application closes the returned
file before releasing the pin, including a retired version replaced while its read was pending. Idle
read closure also goes through Engine. Operation/buffer pressure produces bounded rejection or
deferred cleanup, not an invariant failure. The synchronous executor does not qualify a future
concurrent queue or worker scheduler.

<a id="drain-and-join-the-selected-workers"></a>

### Worker shutdown

The selected shutdown order is to stop admission, drain and apply outcomes, then join the workers.
That works only if issued filesystem calls return. Safe Rust and `join` cannot cancel a permanently
blocked syscall. Startup, panic, disconnect, completion delivery and shutdown still need tests with
actual workers.

<a id="vocabulary"></a>

<a id="keys-identities-and-copies"></a>

<a id="distinguish-keys-handles-and-operations"></a>

### Keys and operation identities

`Key::Object(ObjectKey)` holds exactly 64 validated lowercase hex bytes. `Key::Probe` is a separate
case. A stored-byte `Digest` holds a 32-byte SHA-256 value. Neither certifies that a compilation
result is correct.

- `RequestId(u64)` increases monotonically within a process. Admitted reads and uploads receive one.
  Other HTTP requests do not.
- `EntryId`, `UploadId` and `ReaderId` identify an incarnation of an entry, upload or pinned read.
- An operation identity names disk work independently of its request and pool records.

Each pool identity has private slot and generation fields. Entries move among private, live, retired
and garbage states. Uploads track their entry and written position through receiving, ready and
publishing. Reads hold entry pins.

A copied handle names one use of a slot. It doesn't keep the resource alive. Adapters receive
bounded copied descriptions and revalidate before issuing work. Storage sees immutable keys, lengths
and digests, not metadata records or pins.

Generations never wrap. A slot reaching `u64::MAX` stays unavailable until restart. Exhausting
request identities rejects new requests, and pool capacities cannot exceed `u32::MAX`. Old
completions don't survive a process restart. Diagnostic counters saturate instead of wrapping.

<a id="storage-and-recovery"></a>

<a id="own-and-recover-the-storage-directory"></a>

## Storage ownership and recovery

Kuna opens an explicitly supplied local directory with an ownership marker and exclusive lock. First
use needs a successful enumeration proving the directory empty. Later opens reject symlink
following, including a symlink in the final directory component. A filename resembling an upload
doesn't make an unknown file Kuna's to delete.

<a id="recognize-owned-files"></a>

### Owned files

A complete object's filename is its validated lowercase hexadecimal key. The probe uses `probe` and
the ownership marker uses `.kuna`. Private files use `.upload-{slot}-{generation}`, with a canonical
u32 slot and nonzero u64 generation. Neither component has leading zeros.

Each object begins with a 48-byte envelope: eight magic/version bytes (`KUNA0001`), a little-endian
body length and a 32-byte body digest. `ObjectKey` prevents unchecked names from reaching storage. A
name such as `.upload-notes` doesn't match the private-file grammar and gives no authority to remove
it.

<a id="rebuild-metadata-from-verified-files"></a>

### Startup recovery

Recovery inspects at most `2 * entries_max + uploads_max + 3` directory records. It removes
recognized private files, verifies complete ones and rebuilds metadata through Core's
admission/publication transitions. A bad envelope or digest turns the value into a miss. Recognized
values beyond capacity can be discarded. Unknown names, enumeration errors and I/O errors stop
startup.

[`rustix::fs::Dir`](https://docs.rs/rustix/latest/rustix/fs/struct.Dir.html) reports enumeration
errors as results, so a failed read cannot look like the end of the directory. Startup recovery may
allocate within the record bound.

<a id="separate-process-crashes-from-power-loss"></a>

### Process crashes and power loss

A killed process can lose a reply after publication. On restart, recovery accepts complete verified
files. Rename also preserves an existing reader's open file across replacement. Native kill/restart
tests observe those behaviors. They don't establish persistence through a power cut.

Kuna has no fsync or acknowledged power-loss persistence policy. The whole cache may be lost after
power loss. The Linux [rename](https://man7.org/linux/man-pages/man2/rename.2.html) and
[fsync](https://man7.org/linux/man-pages/man2/fsync.2.html) contracts explain why changing a name,
retaining an open file and persisting data are separate guarantees.

No replication, custom storage engine or direct I/O is selected. The local format isn't a frozen
public interchange format, but changing it still needs an explicit compatibility or cache-loss
policy. Earlier prototype caches have no migration support.

<a id="protocol-and-resource-budget"></a>

## HTTP protocol and resource limits

Kuna implements sccache 0.18.0's request profile, not general WebDAV.
[httparse](https://docs.rs/httparse/) parses the HTTP syntax. Kuna then validates paths, framing and
admission. Object paths have the form `/rust-ci/v1/a/b/c/KEY`, repeating the first three
lowercase-hex key digits as fanout. The startup probe is `/rust-ci/v1/.sccache_check`.

Paths must match their exact ASCII spelling. Kuna doesn't decode aliases into filesystem names, and
rejects traversal and encoded aliases. GET and PUT address objects. PROPFIND requires exactly one
`Depth: 0` and reports collection type and `getlastmodified`. Recognized collections already exist,
so MKCOL returns 405 without creating directories. Every response closes its connection.

Request heads require strict CRLF framing. Any supplied Content-Length must be numeric and unique.
Duplicate lengths, transfer encoding, nonidentity content encoding, expectations and unsupported
discovery depth are rejected. A parsed request still has no permission to open files or claim
capacity until validation and admission allow it.

<a id="encode-complete-bounded-responses"></a>

### Response encoding

[`server/response.rs`](../crates/kuna-server/src/server/response.rs) owns response declarations and
bounded head encoding. It supplies CRLF after each line and the final blank line for both buffered
and streamed responses. Indentation in the
[collection XML](../crates/kuna-server/src/server/response/collection.xml) is part of the body and
counts toward Content-Length. Collection and inspection bodies remain borrowed until encoded into
the connection buffer. Running out of output space is an error, never partial success.

<a id="validate-startup-options"></a>

### Startup options

The server accepts:

```text
kuna STORAGE_DIRECTORY PORT [DISK_BYTES_MAX]
     [--disk-bytes-max N] [--entries-max N] [--core-pool-bytes-max N]
```

Startup validates the arguments before allocating pools, recovering storage or binding a listener:

- Named limits may follow the directory and port in any order.
- Repeated options and mixing named with positional byte limits are errors.
- Counts must be nonzero u32 values with representable allocation layouts.
- Storage must fit at least one 48-byte envelope. The Core-pool ceiling must be positive.

These limits take effect at startup. Lowering them can discard recognized excess values or exceed
the recovery-record bound. Shrinking a store is not a lossless migration.

### Current request and capacity limits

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

Exhausted pools, conflicts, oversized input, disconnects and disk-full are operating conditions.
They produce an observable failure or follow the documented cache-loss policy. Unexpected metadata
or state failures propagate to the driver and stop serving. They must not be disguised as ordinary
capacity responses.

<a id="separate-logical-storage-from-physical-space"></a>

### Logical storage accounting

The logical budget counts both reserved and stored charges:

```text
reserved_bytes + stored_bytes <= disk_bytes_max
stored_bytes = live + reader-pinned retired + garbage charges
charge = declared_body_bytes + 48
```

This counts body and envelope bytes, not physical device usage. Block rounding, directories, inodes
and journals need additional headroom or a qualified device quota. The kernel page cache is also
outside this bound.

<a id="account-for-memory-in-the-synchronous-server"></a>

### Current memory accounting

The synchronous server keeps three Core pools and two buffers per connection. Engine additionally
preallocates operation records, buffer-slot descriptors and a separately bounded set of transfer
buffers. For entry/upload/read/connection capacities E/U/R/C, Q credits and T operation buffers:

```text
M_heap_pools = E * sizeof(Entry) + U * sizeof(Upload) + R * sizeof(Read)
             + C * (header_bytes + transfer_bytes) + Q * sizeof(OperationRecord)
             + T * (sizeof(BufferSlot) + transfer_bytes)
```

- **Core pools:** before allocation, `Config::pool_bytes` checks counts, layouts and arithmetic,
  rejecting a result above the ceiling. Upload and read capacities remain 16.
- **Connection storage:** `Server` and its fixed connection array are stack-owned, including hash
  state. Each connection retains request-prefix and transfer buffers.
- **Transfer path:** the prefix may already contain body bytes received with the head. They pass
  into the connection transfer buffer, then each PUT chunk is copied into an operation-owned buffer
  for disk execution. No job borrows reusable connection storage. The current implementation keeps
  both buffer sets. PUT hashes and writes each byte. GET hashes one pass and sends the second.
- **Loop progress:** each turn transfers at most 64 KiB. A synchronous call has settled when it
  returns. Until it returns, a stuck call stalls the server.

<a id="account-for-the-selected-worker-memory-costs"></a>

### Selected worker memory costs

The selected worker design moves transfer storage into bounded operation buffers and adds worker
stacks. With C data connections, T buffers, Q credits and W workers, the budget becomes:

```text
M = Core pools + C * (Connection + header_bytes)
  + T * transfer_bytes + Q * Operation + W * configured_stack_bytes
```

T/Q count preparing, queued, issued and completion-pending owners. Operator admission has its own
bounded budget. Worker stacks and runtime overhead still need measurement.

The Rust allocation meter totals allocation calls and requested bytes over time, including library
and runtime startup and recovery. It doesn't measure live heap, allocator bookkeeping, libc, stacks,
kernel buffers or filesystem cache. Observe those separately with process CPU, RSS and high-water
memory. A larger entry limit isn't evidence that the server scales to it.

<a id="performance-tradeoffs"></a>

<a id="measure-useful-service-under-pressure"></a>

### Performance costs and measurements

Fill the cache, then mix reads, uploads and reclamation. Measure successful throughput, read/write
tail latency, useful retention, CPU and memory at stated resident counts. Ordinary files keep
payloads outside metadata pools, not outside memory: filesystem cache still consumes it. Include
required cleanup processes and proxies in deployed comparisons. An empty-store RSS number or a fast
rejection says little about useful service.

Full replacement reservations and verification before HTTP 200 remain part of the contract. Their
overlap, hashing and second read are accepted costs. Measure pool scans, hashing, copying,
filesystem work and coordinator contention separately. Larger pools, worker overhead and cold-page
reads need their own observations. Neither raising a startup limit nor recording same-root warm hits
establishes production scalability or fresh-worker usefulness.

<a id="inspection-and-test-control"></a>

<a id="inspect-applied-state-and-replay-failures"></a>

## Inspection and replay

`GET /_inspect` reports state after metadata transitions have been applied. It doesn't report a
worker's instantaneous activity. Bounded pages contain schema versions, process/adapter/Core event
positions, connection phases, reservations, charges, transfer owners, entry states, queue depth and
rejection/failure counters. Failure names are static tags. Keys, headers, credentials, paths and
payloads stay out of both records and error messages.

Core defines pages and bounds in `crates/kuna-core/src/inspection.rs`. Engine defines bounded
operation/credit records in `crates/kuna-engine/src/inspection.rs`. The application owns records and
capture in `crates/kuna-server/src/inspection.rs`, with bounded JSON encoding in `diagnostic.rs`.
HTTP supplies observations and carries the response. It doesn't own the schema, and pool records
aren't serializable.

<a id="read-versioned-applied-state-records"></a>

### Inspection schema

The versions describe distinct parts of the response:

- Aggregate and Engine operation/credit records use version 3. Core's nested schema remains
  version 1.
- Read-open and eviction namespace owners identify operations, not reader or entry slots.
- Operation records include a nullable reader identity and lifecycle kind. Read jobs retain their
  originating read/request identities after cancellation. Eviction and cleanup have no request,
  upload or reader identity. Body writes have a null lifecycle kind.
- Retired operation records are separate from available credits. Body writes, verification and
  streaming each hold a fixed transfer buffer.
- Pool identities retain the spelling `{slot, generation}`. Operation identities remain separate
  from request and pool identities.
- Available credits exclude work that is preparing, queued, executing or awaiting application.

These records describe applied state, not executor scheduling at the instant of the request. The
synchronous adapter applies disk outcomes before returning to HTTP dispatch, so ordinary HTTP
captures see settled operations. An incompatible schema change requires a new version and consumer
handling.

<a id="page-snapshots-without-mutating-core"></a>

### Paging and observation costs

Use `?slot=N` to advance the entry page. Each page is a separate observation. If event positions
differ, discard the combined view. Event position orders work within the process. It isn't a durable
log. Admission counters likewise count attempts, including a failed attempt followed by eviction and
retry, not unique offered requests. An upload whose charge exceeds the total byte budget records one
`Capacity` rejection and no retry. Skipping futile eviction also avoids a second rejected attempt.
Its HTTP response is 507. The separate object-size limit returns 413.

Capture takes immutable Core access and caller-owned fixed buffers. Exhausting a buffer cannot
produce partial success. Tests compare authoritative state before and after capture to check that it
remains unchanged. Observation still costs connection capacity, CPU and scheduler time. Measure that
cost.

<a id="distinguish-a-capture-from-a-replay-bookmark"></a>

### Captures and replay bookmarks

A capture records what was observed. A replay bookmark records what is needed to rerun a history:
compiler/source, configuration, initial state, seed, scheduler version and event prefix. A seed
alone won't reproduce a history across source changes. Restoring an execution would also require
RNG, filesystem, pending-I/O and scheduler state.

Production HTTP offers no fault injection, mutation control or rollback. Human and agent tools
remain outside the runtime.

<a id="check-the-simulator-at-its-real-boundary"></a>

### Simulation coverage

Simulation runs production Engine/Core transitions against a simpler, independent model of values
and resources. Production assertions catch impossible internal relationships. After every event, the
oracle checks values, owners, charges and pending operations without relying on those assertions.
Keep important fixed schedules and semantic snapshots alongside generated histories. They capture
behavior, not private pool layout.

The simulator schedules upload setup, private writes, publication, cleanup, read-open and eviction
through production Engine. Fixed read histories also execute verification and streaming against
independent byte/digest fixtures. They cover cancellation, late or duplicate notifications,
partial/error completion and healthy progress. Independent resource owners check credits, buffers,
pins and namespace fences at coordination boundaries. Fixed histories hold physical open, rename and
unlink outcomes before application and retain ownership of lost results. This is not evidence of
real worker scheduling or delivery.

A model cannot supply kernel behavior. If native defects repeatedly escape it, revisit the model's
boundary instead of adding seeds indefinitely. [TESTING](TESTING.md) describes the histories,
observers and commands.

<a id="transport-and-access"></a>

<a id="protect-cache-and-operator-access"></a>

## Protected cache and operator access

<a id="selected-remote-access-boundary"></a>

Protected remote access is planned as one unprivileged Kuna service behind
[Caddy](https://caddyserver.com/docs/), with owned local ext4 storage on SSD. The selected starting
platform is Debian 13 Linux x86-64 with baseline CPU settings. Caddy handles TLS and authentication.
Read-only clients, writers and operators have separate access.

Trust every writer. Write access applies to the whole cache, so a writer can replace another
writer's entry or supply a structurally valid but incorrect compiler result. A body checksum cannot
detect that mistake.

```text
                                                                Kuna
                                                      ┌───────────────────────┐
client ──TLS/auth──→ Caddy ──protected unix socket──→ │     cache routes      │
                                                      ├───────────────────────┤
operator ── separate protected access ──────────────→ │ inspection/readiness  │
                                                      └───────────────────────┘
```

_Figure 3. Selected access paths. Inspection and readiness stay outside the public proxy. The
operator transport and its admission mechanism are not yet selected._

Caddy provides
[hashed Basic credentials](https://caddyserver.com/docs/caddyfile/directives/basic_auth) and
[Unix-socket upstreams](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy#upstream-addresses).
The split introduces another failure boundary and configuration to test with the client. If that
proves impractical, a maintained in-process library is an alternative. Custom cryptography is not.

<a id="protect-the-proxy-and-operator-routes"></a>

### Proxy and operator routes

In this selected design, read-only credentials allow GET and PROPFIND but deny PUT and MKCOL. There
is no anonymous fallback. TLS protects credentials and payloads, and the proxy strips Authorization
headers before forwarding. Credentials must stay out of source, logs, diagnostics and captures.
Network clients cannot bypass Caddy. Socket and storage permissions must also prevent unprivileged
local bypass.

The public proxy allows cache routes explicitly and denies malformed or encoded aliases, inspection
and readiness. Operators get a separate protected boundary. sccache 0.18.0 skips its write probe
with `SCCACHE_WEBDAV_RW_MODE=READ_ONLY`, so read-only clients need no probe-write exception. See its
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup code](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).

<a id="distinguish-readiness-from-process-existence"></a>

### Readiness

A live process isn't necessarily ready. Readiness must distinguish startup/recovery, healthy
operation, data saturation, unknown physical outcomes and draining. While the owner can still run,
operator requests need a bounded route independent of exhausted data slots and credits. If the owner
cannot execute, a bounded external probe must report timeout or unavailability. That probe cannot
cancel a permanently blocked syscall.

<a id="provisional-operating-contract"></a>

<a id="the-first-operating-profile"></a>

## Client reuse and outage limits

<a id="keep-worker-local-artifact-references"></a>

### Worker-local artifact references

The starting workload is a clean ripgrep 15.2.0 debug build with Rust 1.98.0 and sccache 0.18.0,
without path remapping. Compare each worker's cached artifacts with that worker's own uncached
reference. They must match. Byte equality between workers is not required.

The pinned Rust client hashes the compilation working directory and most Cargo environment values,
including path inputs. Matching source at different worker roots therefore loses reuse. Kuna does
not rewrite client keys to conceal this. Matching compiler-visible paths and the other key inputs
needs separate qualification.

<a id="keep-ordinary-builds-free-of-a-companion"></a>

### Client companion boundary

A normal build uses sccache directly with its configured backend. Kuna requires no client companion.
Python fixtures and `xtask` are optional external qualification and measurement tools. Making a
relay part of ordinary builds would add deployment, failure and maintenance obligations, whatever
language it used. That requires an explicit product decision. An experimental fault relay is a
fixture, not a supported build route.

<a id="bound-the-whole-build-not-each-request"></a>

### Whole-build outage allowance

The selected outage allowance is still five seconds of additional whole-build cost against each
trial's matched uncached reference. Count startup, cache attempts, retries, local compilation and
client retirement. A renewable per-request timeout can't establish that bound. Neither server nor
Caddy deadlines bound repeated client waits or attempts to reach an unavailable backend.

Direct sccache has not met this allowance. Relay-assisted experiments don't resolve the gap.
Supported client configuration or upstream behavior still needs qualification. Changing the target
requires an explicit operating-policy decision and requalification of the affected behavior.

<a id="do-not-confuse-a-timeout-with-server-settlement"></a>

### Timeouts and server settlement

A disconnect or client deadline doesn't cancel server publication, release its charges or prove that
a PUT failed. When a publication reply is lost, the outcome remains unknown to the client, even if
an independent observer confirms the complete stored value. Server settlement obligations don't
change.

Cleanup can finish only if issued OS calls return. A timeout cannot retire a permanently blocked
syscall.

<a id="qualify-the-assembled-service-before-claiming-support"></a>

### Installed-service qualification

Useful capacity, proxy settings and the installed two-host route all still need qualification.
Measurements may justify different settings, with explicit reasons, while preserving publication,
ownership and access rules. Those rules must survive installation, readiness, restart, upgrade and
safe removal. Cache-data retention needs an explicit policy too.

An experimental Linux x86-64 0.1.0 release needs correctness, protected-access and
resource-lifecycle evidence. That includes worker failure and shutdown and the assembled installed
client/operator journey. A production release follows use of the experimental release. Comparisons
inform that work, but beating every other cache is not a release condition.
