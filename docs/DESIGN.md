# Design

When a PUT replaces a cached file, the worker renames it, the coordinator records the new version,
then the server replies with HTTP 201. Those events can't happen atomically. After rename but before
the index update, a new reader could open the right filename with the wrong checksum. After the
update but before the reply, the client could lose its connection without learning that the write
succeeded. The coordinator prevents the first race by delaying opens for that key. It can't tell a
disconnected client whether its PUT succeeded.

Kuna uses ordinary files on local disk, one process to manage them and one thread to decide what's
visible. The rest of this page follows the [client contract](#artifact-and-client-contract),
[publication](#upload-publication), [reads and eviction](#reads-replacement-and-eviction) and
[disk execution](#coordination-and-resource-ownership). For reference, jump to the
[store format](#storage-ownership-and-recovery),
[wire protocol and limits](#http-protocol-and-resource-limits),
[inspection schema](#inspection-and-replay) or
[protected access](#protected-cache-and-operator-access).

## Artifact and client contract

A client chooses a key of exactly 64 lowercase hex digits. It can PUT different bytes at the same
key. A GET returns the complete stored value or fails. The key needn't be the hash of the body. The
server computes a separate SHA-256 digest to detect storage corruption. A valid checksum can protect
the wrong compiler result just as well as the right one.

Compiler caching with sccache is experimental. The client hashes compiler inputs, requests an
archive over WebDAV and restores the output on a usable hit. On a miss it can compile and upload the
result. To the server, the archive is opaque. The [client tests](testing/client-qualification.md)
compare outputs restored by sccache 0.18.0 with outputs from an uncached build.

For another application, start with the same object route and a dedicated loopback instance and
store. Include the source identity, recipe version, settings and scope in an unambiguous,
domain-separated key. Put any application version and provenance you need in the payload. On a hit,
validate that payload and the caller's _current_ permission to use it. Versioned keys reduce
accidental collisions. They don't isolate tenants: clients sharing a cache also share its eviction
and capacity limits.

The client owns refresh, derivation and fallback. Keep authoritative inputs, records and
instructions outside the cache. Bound the total time spent on optional lookups, retries and
publication. If a PUT reply disappears after an expensive derivation, the client already has its
result. It shouldn't have to redo the work just to find out whether the write landed. A later GET
can hit a complete value or miss. There is no conditional write, immutable-object or exactly-once
guarantee. See the
[application trial requirements](testing/artifact-qualification.md#qualify-a-selected-artifact-client).

### Observable results and failure domains

| Observation             | Meaning                                                                                                                                                                                                |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| GET returns 404         | No visible entry for a valid key. A bad route can also return 404. Eviction can turn a previous hit into a miss.                                                                                       |
| Request rejected        | Invalid framing or limits can return 400/411/413/431. A competing upload for the same key can get 409. Upload pressure returns 507, read pressure 503. An admission can evict files and still fail.    |
| Known I/O failure       | The coordinator records the failure and any bytes written before it. The client may see 500, 507 or a closed connection. A 507 alone does not identify the failing operation.                          |
| Corrupt value           | Before sending 200, the server checks the envelope and hashes the body. Confirmed corruption fails the detecting read and hides that incarnation from new reads. An I/O error alone leaves it visible. |
| Truncated GET after 200 | Verification succeeded, delivery didn't. A later read or socket write can fail. Require the complete declared body and validate it before use.                                                         |
| PUT interrupted         | Before publication is accepted, an interrupted replacement leaves the old complete value or a miss. After acceptance, the server must settle publication even if nobody is waiting for the response.   |
| PUT reply lost          | The client doesn't know whether publication succeeded. Another PUT is a new replacement, not a harmless acknowledgment retry.                                                                          |

An **unknown filesystem outcome** is a different problem from a lost HTTP reply. The server itself
can't tell what happened. It must keep the operation credit, key fence, pins and charges that depend
on that outcome. A timeout can't release them. The executable aborts on a reported unknown outcome
or contradictory metadata and goes through store recovery at the next start. It doesn't turn
uncertainty into an ordinary I/O error. For returning I/O and a recoverable driver failure, there's
a separate [drain path](#worker-shutdown).

## Upload publication

An early experiment interrupted a 4,550-byte sccache upload to
[rclone 1.75.2](https://github.com/rclone/rclone/releases/tag/v1.75.2) after forwarding 2,275 bytes.
The next GET returned those 2,275 bytes with HTTP 200.
[sccache 0.18.0](https://github.com/mozilla/sccache/tree/v0.18.0) rejected the archive, recompiled
and repaired it. The build recovered because the _client_ caught the error.

Kuna writes under a private name. GET can't open that file, regardless of how far the upload got.

```text
reserve body + envelope → create private file → write body → seal → rename → apply → 201
                                  │
                         cancel before accepted publication
                                  ↓
                            charge as garbage → settle I/O → close → unlink → reap
```

1. **Reserve.** Validate the path, framing and length. Claim an upload slot, a new entry and space
   for the entire body plus a 48-byte envelope. Nothing has been written yet. Two concurrent uploads
   can't both spend those bytes.
2. **Write.** A setup job creates a generation-specific private file and writes a placeholder
   envelope. Even a partly failed setup returns any descriptor it created. Between writes the
   request holds the file and SHA-256 state. Each write job takes both, plus a fixed buffer, then
   returns the actual successful prefix. `written_bytes` counts acknowledged disk writes, not bytes
   received over HTTP.
3. **Publish.** Once exactly the declared body has been written, seal the upload with its digest. A
   publication job writes the final envelope, renames the file over the object's name and closes the
   descriptor on the worker. The coordinator applies the result before it allows another open,
   publication or eviction for that key. Only applied success earns a 201.

The key and declared length don't change during upload. The sealed digest describes the bytes that
were written. Workers receive those facts, not the authority to change visibility.
[Engine](../crates/kuna-engine/src/lifecycle.rs) coordinates the jobs. The
[file adapter](../crates/kuna-server/src/files.rs) performs the I/O.

### Cancellation and cleanup

A cancelled receiving or ready upload gives up its upload slot immediately. It transfers its **full
reservation** to garbage. Reusing the upload slot is safe because a late write carries the old
generation and offset. Reusing the disk space is a different matter: the file can still exist, and a
worker can still hold its descriptor.

Publication preparation blocks conflicting work on the key. If the executor refuses submission, the
driver gets the unissued job back and can roll it back. Once the executor accepts it,
`cancel_upload` refuses cancellation. On known success the reservation becomes stored bytes. On
known failure the upload becomes garbage. A collector can reclaim garbage only after outstanding
work settles, descriptors close and private unlink succeeds or confirms absence. Failed unlink
retains the slot and charge for retry. Dropping a Rust `File` by itself establishes none of that
except closure.

## Reads, replacement and eviction

### Replacement with an active reader

Suppose a GET has opened a 1 KiB value A, and a PUT replaces it with a 2 KiB value B. Each file has
a 48-byte envelope. With enough free capacity and no other work:

| Point                                           | New GET sees | Existing GET holds | Reserved bytes | Stored bytes |
| ----------------------------------------------- | ------------ | ------------------ | -------------: | -----------: |
| B is private                                    | A            | A                  |          2,096 |        1,072 |
| Publication applied                             | B            | A                  |              0 |        3,168 |
| Last reader of A closes and its pin is released | B            | Nothing            |              0 |        2,096 |

A pin keeps a version in the accounts. The open descriptor keeps that version's bytes accessible
after rename. The coordinator takes the pin and fences the key until the worker's open result has
been applied. Even on the error-response path, the descriptor must close before the pin is released.
Reserving just the size difference would undercount the overlap. A smaller replacement can therefore
fail admission near capacity.

### GET verification

A GET checks the envelope's digest and length against the pinned metadata and hashes the entire
body, including an empty body, before sending HTTP 200. It then streams the body in a second pass
from the same descriptor. The extra read catches damaged files before a success response without
allocating an object-sized buffer. Removing it would change the integrity guarantee. This assumes no
external writers. Verification can't prevent a hardware or transmission error on the second pass.

### Admission and eviction

Useful work still needs a turn when the cache is full. Eligible reads, reserved uploads, result
application and cleanup must get bounded turns while new requests compete for space. The operator
needs to see _which_ limit is binding: bytes, slots or identities, reader pins, cleanup, a conflict
on one key, or disk execution capacity. A quick rejection keeps the server bounded but doesn't make
it a useful cache. The [sustained trial](testing/measurements.md#sustained-trial-result) checks
successful reads, replacements and new writes under churn.

Before asking Engine to reserve space, the HTTP driver checks for a sustained worker stall. If
**every** worker has been executing its current private setup or body write for at least 2,000 ms,
an eligible new PUT waits in its data slot. The driver measures from applying `Started` until it
receives that operation's result, even if the request has gone away. Queue time doesn't count. This
is a scheduling heuristic, not a disk health check or a change to readiness.

Each waiter keeps its deadline and input, but takes no upload identity, storage, operation credit,
job buffer or reclamation claim. It still occupies a connection and reports `headers`. The wait ends
when any of those operations returns, even on failure. A new job on that worker can't extend the
wait. Engine checks the key and limits again at admission. For example, two waiters for the same key
can both wait, but once one reserves it the other can get 409. An existing conflict, an oversized
body or a charge that could never fit takes the ordinary admission path instead of this extra wait.

Lookup scans the entry array. If an upload fits at admission, Engine reserves it immediately. If the
body plus envelope couldn't fit even in an empty store, Engine rejects it **without evicting
anything**. Only entry or byte pressure can start reclamation. The key, object limit and available
request/upload identities must still be valid. Callers that don't allow eviction can request a
reservation directly.

One pending admission at a time gets to make room. Otherwise a series of small uploads could spend
the capacity just reclaimed for a larger one. While it owns reclamation, other new uploads wait.
Reads, reserved uploads and cleanup can still run. A stuck eviction can hold up new admissions even
with a spare disk worker. That's the cost of avoiding another allocator for competing claims.

Core links live entries in publication order using links in the entry pool. Retirement unlinks in
constant work. Replacement appends a new publication, reads don't move it, and recovery rebuilds the
order from directory traversal. Slot number makes a poor proxy for age: evicting by slot could throw
out the value just written to a reused slot while older files stayed untouched.

Each turn inspects at most 16 live entries, oldest first, and selects at most one unlink. Pins and
key fences skip a candidate but consume a visit. If another operation removes the next entry,
retirement advances the cursor before the slot can be reused. An attempt ends at the end of the list
or after `entries_max` visits. Waiting for an operation credit costs no visits. A constant-time byte
check avoids retrying a linear admission scan while a known byte deficit remains. Entry and identity
checks can still scan their pools.

Engine keeps the key, length, nonwrapping admission ID, remaining scan budget, pending unlink and
cancellation flag inline. It reserves the whole upload as soon as it fits, **after** applying the
necessary unlinks. No reservation or private file exists during reclamation. The original ten-second
deadline holds throughout. Cancellation rolls back an unissued victim. An issued unlink retains its
credit, fence and admission claim until application. A known unlink failure retains the victim and
its charge and ends the attempt. An unknown result keeps all outstanding obligations.

Eviction isn't transactional. Pins, conflicts, unavailable identities, the scan limit or the
deadline can defeat an admission after successful evictions. Publication order isn't LRU: a popular
value can be evicted before a newer one that nobody has read.

## Coordination and resource ownership

### Production coordination and simulation

```text
HTTP driver or simulator → kuna-engine → kuna-core
                               │              visibility, pins, charges
                          owned jobs
                               ↓
                            executor → files
                               │
                          completions → back to Engine for application
```

`kuna-core` owns the entry, upload and reader pools. Transitions don't allocate, call the OS, read a
clock or draw random numbers. `kuna-engine` privately owns Core and is the sole coordinator.
`kuna-server` supplies the HTTP driver, workers, filesystem adapter and diagnostic transport. It can
inspect Core facts but has no mutable path around Engine. These are internal Rust interfaces, not an
SDK.

The simulator uses Engine's actual preparation, submission and completion methods. A test can let a
rename succeed, hold the completion, then try to open both the renamed key and an unrelated one. No
second cache implementation has to guess which operations production allows. An independent oracle
still has to say which value each reader should get. [Simulation and replay](testing/simulation.md)
covers that split. Native tests check the things a model can't observe, including inode identity and
lock lifetime.

A job owns what its worker needs: a file, hash state, buffer or immutable value description,
depending on the operation. Setup can create a file, publication takes a sealed file and cleanup
needs only an entry identity. Separate payload types keep those operations distinct on one
heterogeneous queue. A completion returns the resources and physical result. A copied receipt
identifies work but owns none of it. Engine checks generation, phase, operation kind, exact outcome
and progress before applying a completion, even when the originating request no longer exists.

### Keys and operation identities

`ObjectKey` contains 64 validated lowercase hex bytes. `Key::Probe` is a separate case for sccache
startup. Neither is a stored-byte `Digest` (32 SHA-256 bytes). Admitted reads and uploads get a
monotonic `RequestId(u64)` within the process. Other HTTP requests don't. Disk operations have
identities independent of requests.

`EntryId`, `UploadId` and `ReaderId` contain a private slot and generation. A copied handle
identifies one use of that slot, not a reference that keeps it alive. Revalidate it before issuing
work. Generations don't wrap: a slot at `u64::MAX` retires until restart. Exhausting request IDs
rejects new work. Pool counts must fit `u32`. Completions don't survive process restart. Diagnostic
counters saturate rather than wrap.

### Namespace fences

A fence excludes conflicting changes to one key. Consider a worker that has renamed B over A's old
filename but hasn't returned the result. The index still describes A. A new open mustn't combine B's
descriptor with A's length or digest. The fence therefore spans **application**, not just the
syscall:

```text
prepare → issue → change filesystem → return result → apply metadata → release fence
```

Engine uses the pending operation record itself as the fence. Its generation-checked entry supplies
the key. No second key table or key copy is needed. Checking a conflict scans at most
`operations_max` records (at most 16). An eviction scan checks at most `min(scan_max, entries_max)`
candidates against them. A fenced candidate costs a visit but no new credit. Direct victim selection
with no eligible entry reports Busy if it encountered a fence, otherwise None (including
all-pinned). An admission can skip a fenced candidate and keep scanning.

Read-open, publication, eviction and private descriptor close hold a fence. Preparation claims it,
rollback of unissued work or application of a known outcome releases it. Successful unlink that
hasn't been applied still holds the fence and charge. A failed unlink keeps the entry charged. A
healthy value stays visible and a corrupt value stays hidden. An unknown result can't be retried as
a known failure.

A GET that encounters a fence waits in its connection slot, without taking a pin or credit. The
driver retries on a later turn within the original deadline. A client that has sent its GET can
close its write half and still read the reply. Read EOF alone therefore doesn't retire the waiter.
If a client leaves without a distinguishable socket error, its slot can remain occupied until the
fence clears or the deadline expires.

Cancelling an _issued_ read-open is different: the fence and pin remain until the open result is
applied. If it returned a descriptor, only close application can release the pin. Existing readers
and private body writes don't change the namespace. Other keys can progress with spare workers,
credits and storage.

### Operation credits and buffers

A credit reserves space to track one disk operation. Removing a job from the queue does not return
that credit. For Q operation slots:

```text
available + retired + preparing + queued + executing + awaiting_application = Q
```

The server has eight credits and eight 64-KiB operation buffers shared by reads, writes and
eviction. Engine checks `0 < buffers_max <= operations_max <= 16` at startup. Body writes,
verification and streaming need a buffer. Open, publication, close and unlink need only a credit. A
rejected submission returns the exact job in Preparing. Rollback restores its resources without
applying bytes. Simply receiving a completion restores neither credit nor buffer.

A verification job takes the descriptor, hash state and buffer. A streaming job returns a chunk for
the driver to copy into connection-owned output. That copy lets a slow socket hold unsent bytes
without holding a disk buffer. Cancellation suppresses delivery but not settlement: `apply_read`
returns the pin and descriptor to the caller. The worker closes the descriptor, but only
`apply_close` releases the pin. The
[native close test](../crates/kuna-server/src/server/native_tests/workers.rs) pauses between those
steps and checks that the pin, operation credit and old version's storage charge are still held. An
unissued open or descriptor-free failed read can release its pin without a close job. Private close
fences the key until applied. Read close needs only its pin.

### HTTP continuations and passive maintenance

A connection waiting on disk retains an operation ID, cancellation state and progress, not a
borrowed worker buffer. Completion routing matches that ID against fixed slots. A reused socket slot
can't receive an old result. The driver still applies it and closes returned files. Progress in
inspection and in the eventual response comes from the same pending record. A short socket write
keeps the unsent output intact.

A PUT can read ahead after 1,500 ms waiting for stalled workers before admission, or after a private
setup or body write has been pending that long, including queue time. Each wait starts its own
delay, but the whole request gets **one** 256 KiB allowance, at most 64 KiB per turn. Draining the
socket immediately can fill that space too early to help a sender with an inactivity timeout.
Delaying the read gives the sender another chance to make progress during a temporary stall. It
doesn't guarantee a timer refresh, extend Kuna's deadline or improve sustained disk throughput.

At the limit or the declared body length, the driver stops polling for input during the wait. It
writes the initial prefix before the extra bytes and drains both before resuming ordinary reads. EOF
accounts for all received bytes, but inspection and publication count only applied writes.

A one-byte peek can see queued data even when the sender has already stopped one byte short. A
truncated PUT could then evict a live value before the driver reaches EOF. Just before a deferred
PUT first tries to reserve space or reclaim a victim, the driver takes one nonblocking input turn if
the body is incomplete. It tries up to four reads totaling at most 64 KiB, then peeks once for EOF
if bytes are still missing. Only actual EOF with missing input proves truncation. A short read or a
full buffer doesn't. The driver never waits for more input before trying admission.

The turn spends unused read-ahead first. To make room beyond that, the driver moves the oldest
suffix bytes after the prefix in transfer storage and compacts the suffix once. With a full suffix
and an 8,037-byte prefix, at most 57,499 more bytes fit. Neither moving nor writing those bytes
refills the delayed allowance. EOF beyond the turn can still race admission. Disconnect discards
unissued input but doesn't release the resources of an issued job.

A queue refusal leaves an unissued job in its bounded continuation for another nonblocking offer. On
disconnect, unissued publication rolls back and the ready upload is cancelled. Existing work can
defer for a buffer or credit, but a read unable to claim its initial resources gets 503. Eviction
resumes admission on the next connection turn rather than recursively picking more victims while
draining completions.

Pending closes get first use of returned credits. While a private descriptor is waiting for close
preparation, admission, publication and private cleanup defer. Otherwise the charge could disappear
before the descriptor did. At most 32 returned or disconnected descriptor owners can wait. The
driver doesn't allocate a retirement record per request.

Idle stores need cleanup too. Maintenance scans at most 16 entries per opportunity, twice per poll
turn. A full sweep takes `ceil(entries_max / 16)` opportunities and doesn't sleep between chunks.
The idle interval between sweeps is at most 100 ms. This gives garbage a turn without letting
repeated failed unlinks spin. With credits available, a lone garbage entry gets an opportunity
within that idle interval plus a sweep. Removal still requires returning I/O and a successful unlink
or confirmed absence. Credit pressure can defer it to the next sweep.

### Native executor protocol

The [native executor](../crates/kuna-server/src/executor.rs) uses standard-library bounded
`sync_channel`s. Workers share one receiver mutex, held only to dequeue, never through I/O. At
startup the Engine must have no pending work, readers or uploads (recovered live files are fine).
The queue and worker counts must each be positive and at most Q. The server uses a queue of eight,
four workers and 2 MiB of requested stack per worker (permitted range 64 KiB to 8 MiB).

Before `try_send`, reserve **two** return slots: one for Started, one for Completed or Unknown. A
full input queue or insufficient return capacity returns the unissued job, with no filesystem
effect. Reserving returns before issue prevents workers from blocking behind a full return channel
during shutdown. A full return channel despite the reservation is a fatal protocol error. Receiving
a notification frees transport capacity, not the Engine credit. Started precedes the terminal result
for that job. The worker may already be finished before either event is applied. Engine holds the
key fence across submission so no conflicting transition can slip between acceptance and
noncancellable publication.

A nonblocking Unix socket pair wakes the poll loop. The queue, not the wake byte, carries the
outcome. Drain wake hints, check the queue once more before polling and check again after wake. Full
wake sockets coalesce hints. A finite poll timeout covers missing hints. If a worker's wake write
fails permanently, the executor stops accepting work. A result already in the return queue remains
known. The failed notification doesn't undo a rename or authorize retrying it.

Queued jobs, running jobs and returned completions retain the locked store via `Arc<Files>`.
Returned fields drop descriptors before the lease. A caller extracting a completion must keep the
lease until the descriptor closes or transfers to another owner of the store. On delivery failure,
worker-owned returns close on the worker, but the undelivered Engine operations remain unresolved.
Dropping the executor closes input and detaches workers. Channel destruction can drop queued
resources on the destroying thread. `Drop` doesn't promise off-thread close, drain or settlement.

### Worker shutdown

On a recoverable listener or poll failure, the driver stops data admission, cancels requests, drains
and applies known outcomes, schedules descriptor closure and garbage cleanup, closes executor input
and joins finished workers. Inspection remains available during drain. Progress assumes fair turns,
returning I/O and eventually successful cleanup. A stuck call or permanent unlink failure can keep
the process draining with the store locked. Signals terminate Kuna instead of initiating this
sequence.

A latched wake failure is not a recoverable poll failure. The driver can apply an already queued
completion, but it aborts the process rather than promising to drain through a broken executor. If
the client hasn't received a PUT acknowledgement, it cannot infer which version is on disk. After
process exit, the next owner locks the store and verifies the named files during recovery.

A worker exit guard sends a wake before its queues drop and marks failure on an escaping unwind. A
caught job panic reports Unknown and retires the worker. The owner aborts on Unknown or an ownership
contradiction rather than unwinding file-bearing locals on the metadata thread. The guard doesn't
run on abort. Store leases last until their owners retire or the process terminates. A kill request
is not proof of retirement.

### Confidence disciplines in Rust

Kuna borrows the emphasis on bounded work and independent fault histories from
[TigerStyle](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md)
and
[TigerBeetle's simulator](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md),
not their storage architecture. Moving a `File` makes the next owner unambiguous. It doesn't
establish that unlink succeeded or that this reader opened the right version.

Keep cheap ownership checks active in release builds. Core validates entry and upload phase before
transferring charges. `end_read` checks the reader still names the same entry incarnation. Engine
claims only a Free, nonexhausted operation slot. Release checks the exact generation and Preparing
or AwaitingApplication phase. Buffer return requires an empty destination. These guards catch an
overwrite. They can't detect a semantically premature release from an otherwise valid phase.
[Independent tests](TESTING.md#test-boundaries) check values, charges and owners across those
intervals. Whole-pool audits belong there, not in every serving turn.

Resource arithmetic and conversions are checked, including layout sizes and conversions from
fixed-width external IDs to `usize`. Release overflow checks stay on. Steady-state allocations,
scans, queues and retries need an owner and a bound. `#[must_use]` on jobs, completions, pins and
result wrappers catches accidental discard, not every way of losing an obligation. Explicit drop,
bindings and unannotated wrappers can bypass it. Known failures, stale notifications, invalid input
and exhausted pools are handled outcomes, not invariant panics. See [Style](../STYLE.md#unsafe-code)
for the allocator-measurement exception.

## Storage ownership and recovery

The [file adapter](../crates/kuna-server/src/files.rs) locks an explicitly supplied directory
exclusively. First use requires a successful enumeration of an empty directory before creating the
`.kuna` marker. It doesn't follow a symlink in the final directory component. A familiar-looking
filename is not permission to delete it.

| Name                               | Contents                                                                                      |
| ---------------------------------- | --------------------------------------------------------------------------------------------- |
| Validated 64-digit key, or `probe` | 48-byte envelope followed by body: `KUNA0001`, little-endian u64 body length, 32-byte SHA-256 |
| `.upload-{slot}-{generation}`      | Private upload. Canonical decimal u32 slot and nonzero u64 generation, no leading zeros       |
| `.kuna`                            | Ownership marker                                                                              |

Recovery inspects at most `2 * entries_max + uploads_max + 3` directory records. It removes
recognized private files, validates file type and length, hashes retained bodies and rebuilds
metadata through Core admission and publication. It can discard recognized corrupt or excess values.
Unknown names, open failures, enumeration and I/O errors stop startup.
[`rustix::fs::Dir`](https://docs.rs/rustix/latest/rustix/fs/struct.Dir.html) distinguishes an
enumeration error from end of directory. Recovery can allocate within its record limit. Never serve
from a partially recovered index.

A hidden corrupt entry still owns its pathname and charge. Replacement retires it just like a live
value. Otherwise, once its readers close, the bounded cleanup sweep rechecks the incarnation and
uses the ordinary eviction fence to unlink it. A failed unlink keeps the charge for another sweep. A
late failure on an already replaced descriptor never authorizes removing the new name.

A possible alternative is to validate names, types, envelopes and lengths at startup, rebuild _all_
retained charges and defer hashes to GET. That could improve readiness time but leaves unread
corruption occupying capacity. It needs version-specific retirement: proving A corrupt doesn't
authorize deleting B, which may just have replaced it. A transient I/O failure proves neither
corrupt. An index that can't represent every recognized file (including collision overflow) must
discard recognized excess or refuse startup. Kuna uses eager verification until the alternative
meets those conditions and the startup cost justifies it.

Process-crash recovery is not power-loss durability.
[Rename](https://man7.org/linux/man-pages/man2/rename.2.html) preserves an existing reader's open
file across replacement. There is no [fsync](https://man7.org/linux/man-pages/man2/fsync.2.html)
policy promising that acknowledged bytes survive a power cut. Clients must tolerate losing the whole
cache. The format isn't a public interchange standard. A change needs a compatibility or cache-loss
policy. Earlier prototype caches have no migration path. Kuna doesn't replicate data or require
direct I/O.

## HTTP protocol and resource limits

Kuna implements the WebDAV subset used by sccache 0.18.0, not a general WebDAV server. The same
route works for non-compiler artifacts. Adding a neutral URL or an SDK wouldn't change the storage
contract.

| Request                                   | Behavior                                                                                                                    |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `GET /rust-ci/v1/a/b/c/KEY`               | No request body. The path components must match the first three digits of the key. A hit returns 200 and the declared body. |
| `PUT` to the same path                    | Requires one numeric Content-Length. Returns 201 after publication is applied.                                              |
| `GET` or `PUT /rust-ci/v1/.sccache_check` | sccache startup probe.                                                                                                      |
| `PROPFIND` on a collection                | Requires exactly one `Depth: 0`. Reports collection type and `getlastmodified`.                                             |
| `MKCOL` on a recognized collection        | Returns 405. The collections already exist.                                                                                 |
| `GET /_inspect` or `/_inspect?slot=N`     | Bounded applied-state page. See [inspection](#inspection-and-replay).                                                       |

Paths must match their ASCII spelling. The parser doesn't decode aliases or traversal into
filesystem names. [httparse](https://docs.rs/httparse/) handles HTTP syntax. The request parser
requires CRLF and rejects duplicate or nonnumeric lengths, Transfer-Encoding, nonidentity
Content-Encoding, expectations and unsupported discovery depth. Every response closes the
connection. There's no HEAD, DELETE, listing or conditional write API.

[`server/response.rs`](../crates/kuna-server/src/server/response.rs) encodes headers and the final
CRLF for buffered and streamed responses. Indentation in the
[collection XML](../crates/kuna-server/src/server/response/collection.xml) counts toward
Content-Length. Collection and inspection bodies are borrowed until encoded into a connection
buffer. Overflow is an error, never a successful partial response.

### Startup options

```text
kuna STORAGE_DIRECTORY (PORT | --unix-socket DATA_PATH) [DISK_BYTES_MAX | --disk-bytes-max N]
     [--entries-max N] [--core-pool-bytes-max N] [--operator-socket OPERATOR_PATH]
```

`kuna --help` lists the serving and replay modes. `kuna --version` prints the package version.
Neither opens a store or listener. Named startup options follow the directory and data endpoint in
any order. `--operator-socket` requires Unix data mode and a distinct absolute path. Repeated
options and combining named and positional byte limits are errors. Pool counts must be nonzero, fit
u32 and have representable allocation layouts. The byte budget must fit at least a 48-byte envelope
and the Core-pool ceiling must be positive. Validation precedes pool allocation, store recovery and
listener binding. Lowering limits can discard retained files or exceed the recovery-record bound.

| Resource                                  |                                   Limit |
| ----------------------------------------- | --------------------------------------: |
| Data connections / uploads / reads        |                            16 / 16 / 16 |
| Entries                                   |            `--entries-max`, default 256 |
| Head bytes / fields per connection        |                             8,192 / 128 |
| Transfer buffer per connection            |                            65,536 bytes |
| PUT read-ahead buffer per connection      |                           262,144 bytes |
| Object / collection request body          |                67,108,864 / 1,024 bytes |
| Absolute data request lifetime            |      10,000 ms, not renewed by progress |
| Logical storage                           |       `--disk-bytes-max`, default 1 GiB |
| Core pool payloads                        | `--core-pool-bytes-max`, default 64 MiB |
| Disk workers / queue capacity / credits   |                4 / 8 / 8 (not additive) |
| Inspection entries / transfers per page   |                 At most 16 of each kind |
| Protected operator connections / lifetime |                            2 / 1,000 ms |
| Operator input / output per connection    |                    8,192 / 17,408 bytes |

### Logical storage accounting

```text
charge = declared_body_bytes + 48
stored_bytes = live + named corrupt + reader-pinned retired + garbage charges
reserved_bytes + stored_bytes <= disk_bytes_max
```

A byte budget isn't a device quota. Account for block rounding, directories, inodes and journals
separately. The page cache also sits outside these accounts.

### Current memory accounting

For E entries, U uploads, R readers, C data connections, Q operation slots and T operation buffers,
the heap pool payloads are:

```text
M_heap_pools = E * sizeof(Entry) + U * sizeof(Upload) + R * sizeof(Read)
             + C * (header_bytes + transfer_bytes + read_ahead_bytes) + Q * sizeof(OperationRecord)
             + T * (sizeof(BufferSlot) + transfer_bytes)
```

`Config::pool_bytes` checks layouts and the Core ceiling before allocation. U and R stay at 16. The
server and fixed connection records are stack-owned. Each connection retains separate
request-prefix, transfer and read-ahead buffers. One `usize` per request tracks the read-ahead limit
across compaction. Body bytes from the prefix or read-ahead buffer pass through the transfer buffer
into job-owned storage. No job borrows reusable connection storage. A socket turn transfers at most
64 KiB. Pending jobs return control to polling.

The driver has at most 16 inline pending continuations and 32 descriptor-retirement records (16
connections plus up to 16 operation returns). Engine's pressure-admission intent is inline too. The
submission transport needs `queue_max * size_of::<Issued>()` and the return transport
`2 * Q * size_of::<Event>()`, plus channel bookkeeping, shared references and at most 16 join
handles. Startup reserves handle storage fallibly before spawning. Standard-library allocation can
still abort on OOM. The pinned standard library can lazily allocate one cached wait context per
worker. The executable check allows four such allocation calls and 256 requested bytes **in total**,
not per job.

### Worker memory qualification model

```text
M_owned = M_heap_pools + inline driver/connection records
        + submission/return transport + operator buffers + W * configured_stack_bytes
```

Count embedded fields once. The 16 connections use 1 MiB for transfer buffers and 4 MiB for PUT
read-ahead. Eight operation buffers cost another 512 KiB and the operator buffers 50 KiB. Four
requested 2-MiB stacks, OS stack rounding, guard pages and runtime overhead are additional. Neither
this equation nor the Rust allocation meter measures RSS. The meter totals calls and requested
bytes, including startup and recovery. It doesn't measure live heap, allocator bookkeeping, libc,
stacks, kernel buffers or page cache.

The [standalone trial](testing/measurements.md#sustained-trial-result) measured Kuna **and** nginx
on two x86-64 CPUs with 2 GiB RAM and local ext4 on SSD. Its
[workload and headroom requirements](testing/artifact-qualification.md#standalone-final-qualification-criteria)
are a tested configuration, not a minimum host size. The [release notes](releases/0.1.0.md) report
the separate measurements on the installed archive.

When changing these limits, measure successful mixed work against a full cache. Separate GET and PUT
tail latency, retention, CPU and RSS. Include proxy and cleanup costs. The metadata thread can
saturate while the disk is idle. Measure scanning, copying, hashing, filesystem time and coordinator
contention before picking a remedy. Neither a representable allocation nor a fast 507 demonstrates
useful capacity.

## Inspection and replay

`GET /_inspect` reports what the owner has **applied**. A job reported as queued may already have
finished on disk. Pages include process and event positions, connection phases, reservations,
charges, entry states, transfer owners and failure counters. Keys, headers, credentials, paths and
payloads are excluded. Failure tags are static, not formatted OS errors.

[Core](../crates/kuna-core/src/inspection.rs) defines the pool pages.
[Engine](../crates/kuna-engine/src/inspection.rs) adds operation and credit records. The
[server](../crates/kuna-server/src/inspection.rs) combines these with connection state and
[encodes the result](../crates/kuna-server/src/diagnostic.rs) into bounded buffers. Capture takes
immutable access and doesn't change metadata. Running out of buffer space fails the capture.

### Inspection schema

The aggregate and Engine schemas are version 4. Core is version 1. Incompatible changes need a new
version and consumer handling.

- Pool IDs are `{slot, generation}`. Operations have separate IDs. `namespace_owners` contains 16
  operation slots: a publication, read-open, eviction or private-close owner, otherwise null.
- Each operation has a nullable reader identity and lifecycle kind. Read jobs retain the originating
  read/request IDs after cancellation. Cleanup and eviction have no request, upload or reader ID.
  Body writes have a null lifecycle kind. Close jobs have kind `close`.
- Available credits exclude preparing, queued, executing, awaiting-application and permanently
  retired slots. Verification, streaming and body writes each hold a buffer. `file_io_queue_depth`
  counts owner-applied queued work, not instantaneous channel occupancy.
- `pressure_admission` is null or reports the admission ID, body length, remaining visits, pending
  unlink and cancellation flag. It isn't a disk credit and doesn't contain the key.

Use `?slot=N` to advance the entry page. Each request is a new observation. Combine pages only if
they come from the same process and their event positions match. If an event position has reached
`u64::MAX`, keep the pages separate: the counter can no longer show that state changed between
requests. Rejection counters count attempts, not unique requests: a failed reservation followed by
eviction and retry can count more than once. An upload larger than the byte budget records one
`Capacity` rejection (507) without a futile eviction. Exceeding the separate object limit
returns 413.

Inspection costs CPU and scheduler time. The data listener spends a data slot on it. The protected
operator listener has separate buffers and slots. Measure its cost separately from cache traffic.

A capture isn't a replay image. A [replay bookmark](testing/simulation.md#replay-a-failure)
identifies source, compiler, config, initial state, scheduler version, seed and event prefix.
Restoring execution would also need pending I/O, filesystem, RNG and scheduler state. Production
HTTP exposes no fault injection, mutation or rollback controls.

## Protected cache and operator access

The [operator guide](protected-access.md) covers setup and rotation. The target is Debian 13 x86-64
on local ext4 SSD. One unprivileged nginx gateway terminates TLS and streams bodies. A second
foreground nginx process checks Basic credentials on a private Unix socket. A synchronous bcrypt
check on the forwarding loop would stop unrelated uploads while their inactivity timers run. Adding
more mixed workers would still let a check stall every upload on the same worker. The two processes
share a service identity, not an event loop. This separates scheduling, not privileges. Kuna opens
two private Unix sockets and no backend TCP port:

```text
                       gateway → auth socket → verifier (decision only)
cache TLS listener    → gateway → data socket      → GET / PUT / PROPFIND / MKCOL
operator TLS listener → gateway → operator socket  → GET /_inspect[?slot=N]
```

Both sockets share one metadata owner. Separate admission matters _before parsing_: clients with
incomplete headers can occupy all data slots before the server knows which routes they want.
Operator slots have their own input and response storage and can't hold upload reservations, pins or
disk jobs. Omit the operator socket and there's no independent operator capacity. nginx still shares
CPU between the two TLS listeners.

The gateway asks for a decision on each accepted target, without sending the client body or its
framing. Separate upstream groups allow four outstanding cache decisions and one operator decision.
A decision occupies a slot from nginx peer selection through upstream finalization, not for the
subsequent transfer. The gateway ignores client aborts on this leg so an ordinary disconnect doesn't
free a slot mid-check. It allows one second to connect and two between writes or reads. Completion,
timeout or teardown releases the gateway's connection, not proof that the verifier stopped work. The
verifier has one synchronous executor, 16 nginx connection slots including its listener and a
requested Unix listen backlog of five. The kernel queue is separate and OS-dependent. A queued
request or running hash can outlive a gateway timeout or exit. Stop and retire both processes before
rotation or replacement. The operator slot reserves neither CPU nor a place in a full kernel queue.

Only a 2xx [auth subrequest](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html)
permits forwarding. A 401 carries the challenge and a 403 stays forbidden. Exhausted upstream slots,
a failed verifier connection or timeout and unexpected decision statuses fail closed with 500 if the
gateway can still reply. A service stop can instead break the connection. Backend errors keep their
own status. The transport waits don't guarantee the two-second protected inspection or five-second
client budgets. Measure those end to end.

Readers can GET and PROPFIND. Other methods require the writer password file, so a reader's PUT
gets 401. An authorized MKCOL still gets Kuna's 405. The public proxy rejects malformed or encoded
targets, inspection and readiness routes before authentication. It strips Authorization,
Proxy-Authorization and Accept-Encoding before forwarding. There's no anonymous fallback. Keep
credentials out of argv, source, logs, diagnostics and captures. With
[`SCCACHE_WEBDAV_RW_MODE=READ_ONLY`](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md),
sccache 0.18.0
[skips the startup write probe](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).
No write exception is needed.

TLS doesn't protect a cache from its own writers. Each writer can replace every other writer's
results. Use service-owned private storage, trusted socket parents and group-restricted 0660 sockets
to prevent local bypass. Don't put end users in the proxy group. Kuna won't replace or unlink stale
endpoints automatically.
[Storage and socket provisioning](protected-access.md#prepare-storage-and-sockets) gives the exact
modes and checks.

### Installed boot and restart

A normal Debian reboot gives the host a fresh `/run`. A service restart doesn't: a socket name can
still belong to a live listener. The optional
[boot setup](protected-access.md#opt-in-for-the-next-boot) automates creation on fresh boot, not
removal on restart. Boot stays disabled in the manual installation.

Opting in selects two units for the next boot: a root `Type=oneshot` preparer and the gateway, which
pulls in Kuna and the static verifier. The preparer creates one leaf under the trusted, root-owned
`/run` with an exclusive `mkdir` (mode `0700`, no `-p`). Only after success may it set
`kuna:kuna-edge` and mode `2750` on that new directory. Any existing entry, even a correctly owned
directory, fails preparation untouched. The preparer has no stop hook and never touches the store or
proxy configuration.

An opt-in drop-in for `kuna.service` uses
[`Requisite=` and `After=`](https://manpages.debian.org/trixie/systemd/systemd.unit.5.en.html) for
the preparer. Its success must precede sandbox setup, which needs `/run/kuna` to exist.
`RemainAfterExit=yes` keeps the preparer active across stops of Kuna. Unlike `Requires=`,
`Requisite=` won't start an inactive preparer: an ordinary start cannot recreate a missing directory
or turn a failed boot check into a repair.

This extra unit buys a narrow permission: create, never repair. systemd's
[`RuntimeDirectory=`](https://manpages.debian.org/trixie/systemd/systemd.exec.5.en.html) can
recursively change ownership on a mismatch and normally removes the directory at stop. Even a
`tmpfiles.d` directory rule with create-only mode, user and group can
[relabel an existing directory](https://github.com/systemd/systemd/blob/v257.13/src/tmpfiles/tmpfiles.c#L973-L1079).

On **every backend start**, a read-only `ExecStartPre` check running as `kuna` must open the
directory without following a link, verify the exact owner, group and mode, reject unexpected access
or default ACLs, and require it to be empty. An unreadable directory, either socket name or any
other entry fails the start before the gateway can use it. A bind error is too late:
[server startup](../crates/kuna-server/src/server.rs) can create a store marker or remove private
uploads during recovery before binding `data.sock`, then `operator.sock`. Keep the exclusive store
lock and no-replace binds. The check assumes trusted ancestors and no competing launcher using the
service identity between check and bind. If that exclusion or the previous owner's retirement is
unknown, don't start. A store lock doesn't identify a socket's owner.

The [verifier unit](../config/kuna-verifier.service) runs after Kuna. Before nginx validation it
[checks](../config/check_verifier.py) the separate private prefix and refuses any existing socket
name. Its `ExecStartPost` verifies the Unix peer's PID and identity and requires an anonymous 401.
`After=` includes that check in the gateway's startup ordering. `BindsTo=` stops the gateway on
verifier loss and `StopWhenUnneeded=yes` retires the verifier when the gateway no longer needs it.
nginx normally removes its own socket on exit. The persistent prefix means an unclean exit can
require operator intervention even after reboot. No service adopts a previous listener.

Kuna still creates the two `0660` sockets, with no backend TCP listener. No service restarts
automatically or clears backend endpoints on failure. To restart the backend, the operator must
prove retirement and account for both names before clearing either. The
[installed boot trial](testing/service-qualification.md#check-installed-boot) distinguishes a
successful reboot from a test that repaired the installation itself.

### Proxy transport choices

nginx was selected after tests of a stalled response body over both TCP and Unix upstreams. Its
two-second upstream read timeout closed both. The tested Caddy 2.11.7 and Ferron 2.8.1
configurations left Unix bodies open until the five-second test cutoff. Caddy's
[timeout wrapper](https://github.com/caddyserver/caddy/blob/v2.11.7/modules/caddyhttp/reverseproxy/httptransport.go#L361-L370)
covered TCP, not Unix streams. This is a result for those versions and settings.

The [profile](../config/protected.nginx.conf) runs unprivileged in the foreground, without a
master/worker supervisor or hot reload. It streams HTTP/1.1 without whole-body proxy buffering,
upstream keepalive or retries. It explicitly rejects Transfer-Encoding because nginx can otherwise
de-chunk a received body and synthesize Content-Length. Downstream connections close even on
authentication refusal. With short idle reuse, released sccache failed a parent PROPFIND before
artifact PUT. This costs a TLS handshake per request rather than retrying the operation.

Timeouts are one second to connect, two between upstream reads/writes, two for client headers, ten
between client body reads and twelve between downstream writes. These are transport waits, not
end-to-end deadlines. Header storage is a 1-KiB initial buffer plus two 4-KiB large buffers. Normal
request/access logging is off and diagnostics are critical-only. See nginx's
[Basic authentication](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) and
[proxy module](https://nginx.org/en/docs/http/ngx_http_proxy_module.html) references.

### Readiness

Listeners open only after argument validation, recovery and worker startup. Before then, a failed
connection means unavailable. Once connected, HTTP 200 from inspection means the response is
complete. Read `readiness` for admission state, in this order:

| Value       | Meaning                                                               |
| ----------- | --------------------------------------------------------------------- |
| `draining`  | Data admission stopped. Kuna is settling work or joining workers.     |
| `degraded`  | Descriptors await close preparation. Pins and charges are still owed. |
| `saturated` | All data slots, operation credits or transfer buffers are occupied.   |
| `ready`     | Recovery finished, admission is open and none of the above applies.   |

A key can still be fenced and a syscall can still fail when the server reports `ready`.
`io_failure_count` and `last_io_failure` are historical, not a health probe. Use
`data_admission_open`, `close_debt`, `operator` and the ownership records to
[diagnose pressure](protected-access.md#diagnose-pressure). There is no `/_ready` endpoint.

Each poll turn allows one operator accept and one nonblocking operation per occupied operator slot
before ordinary data work. The [operator driver](../crates/kuna-server/src/server/operator.rs) has
two slots, 8 KiB input and 17 KiB output each (50 KiB total, plus records and kernel costs). Neither
capture nor parsing claims an Engine credit. A peer failure closes only that slot. Drain keeps
servicing inspection, including while joining workers. Terminal drain logging happens afterward so a
blocked sink can't strand drain inspection.

A slot expires one second from backend acceptance, checked each turn. Trickled input or blocked
output doesn't extend it. A third connection is closed rather than queued in userspace. Expiry
releases no data resource. Progress requires a runnable owner and proxy: starvation, blocked startup
logging, process failure or expensive proxy authentication can make inspection unavailable. Use a
whole-request deadline on the external probe. It can report a wedged owner, not repair one.

## Client reuse and outage limits

### Whole-build outage allowance

To qualify bounded fallback, a build using released sccache must finish with the same outputs as a
matched uncached build and take at most five additional seconds during a cache outage. Measure the
**whole build** from client startup through shutdown, including remote attempts, retries and local
compilation. A per-lookup timeout starts over at each step in a dependency chain. Direct sccache
hasn't met the allowance. Changing the allowance requires requalifying the affected client behavior.

### Workflow feasibility decision

A Linux/ext4 build trial with Rust 1.96.1 and sccache 0.18.0 got 108 of 108 eligible hits per
variant at matching worker paths, but no full-CI speedup at 256 entries and 1 GiB. Outputs matched
each worker's uncached references. sccache hashes the compilation directory and relevant Cargo
paths, so even identical source at different roots needn't share keys. Kuna doesn't normalize them.

The [timeout experiment](testing/client-qualification.md#why-per-lookup-timeouts-are-insufficient)
exceeded the outage allowance on successive clean builds. Further compiler workload and capacity
trials depend on bounding those waits while preserving healthy hits, reuse after recovery and the
build's local output when a PUT reply is lost. Standalone artifact-cache qualification proceeds
independently.

### Installed-service qualification

The [standalone API trial](testing/artifact-qualification.md) uses a small consumer with
independently specified bytes, not a compiler or a sibling product. Each optional GET or PUT gets
five seconds total and no retries. Miss, rejection, invalid or incomplete data, and unavailability
return control to the consumer. An uncertain PUT mustn't invalidate an already available result.

Test the installed archive when evaluating publication, capacity, protected access, worker failure,
readiness, restart, same-artifact replacement and storage-preserving removal. The
[installed trial](testing/service-qualification.md#installed-artifact-trial) and the
[0.1.0 release](releases/0.1.0.md) have distinct archive hashes. Neither result transfers to a
rebuild. Public distribution also needs a verified download. No cross-version upgrade has been
tested. To support a particular application, check correct reuse, avoided work and bounded fallback
on its workload.
