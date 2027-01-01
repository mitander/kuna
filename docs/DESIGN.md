# Design

A worker has just replaced a file. The directory names the new version. The in-memory index still
describes the old one. If a GET opened the file now, it could check the new bytes against the old
checksum.

Disk workers change files, but a single coordinator decides what a new reader can open. It delays
new opens for that key until it has applied the rename result. A reader that already opened the old
file can finish the download. Requests for other keys can proceed if resources are available.

The request, the disk operation and the file have separate lifetimes. A write can finish after the
driver cancels an upload. The private file still counts against capacity until cleanup succeeds.

- **Follow a value:** [publication](#how-a-put-becomes-visible) →
  [replacement and eviction](#reads-replacement-and-eviction) →
  [recovery](#storage-ownership-and-recovery).
- **Follow the code:** [one PUT in Rust](#follow-a-put-in-the-source) →
  [the shared coordinator](#one-coordinator-for-the-server-and-simulator) →
  [disk jobs and shutdown](disk-jobs.md).
- **Look up a contract:** [client responsibilities](#client-and-server-responsibilities) ·
  [HTTP](#http-protocol) · [capacity](configuration.md) · [accounting](#resource-accounting) ·
  [inspection](#inspection-and-replay) · [protected access](#protected-cache-and-operator-access).

<a id="upload-publication"></a>

## How a PUT becomes visible

An early experiment interrupted a 4,550-byte sccache upload to
[rclone 1.75.2](https://github.com/rclone/rclone/releases/tag/v1.75.2) after forwarding 2,275 bytes.
The next GET returned those 2,275 bytes with HTTP 200.
[sccache 0.18.0](https://github.com/mozilla/sccache/tree/v0.18.0) rejected the archive, recompiled
and repaired it. The build recovered because the _client_ caught the error.

The server can prevent a partial upload from reaching readers without knowing the archive format. It
writes each upload to a private file and checks the byte count against the declared length.

Sealing the upload doesn't commit the replacement. A PUT can still expire while it waits for a
credit. Once the executor accepts publication the coordinator needs the outcome, even if the client
has disconnected.

1. **Reserve.** Check the path, framing and length. Claim an upload slot, a new entry and space for
   the entire body plus a 48-byte envelope. Nothing has been written to the private file yet. Two
   concurrent uploads can't both spend those bytes.
2. **Write.** A setup job creates a generation-specific private file and writes a placeholder
   envelope. Even a partly failed setup returns any descriptor it created. Between writes the
   request holds the file and SHA-256 state. Each write job takes both, plus a fixed buffer, then
   returns the actual successful prefix. `written_bytes` counts acknowledged disk writes, not bytes
   received over HTTP.
3. **Seal and submit.** Once exactly the declared body has been written, seal the upload with its
   digest. The key and declared length haven't changed. Preparing publication blocks conflicting
   work on the key. A prepared job already has
   [room in the queue](disk-jobs.md#reserve-the-return-trip). The driver offers it once. A failed
   handoff stops the process. After acceptance, `cancel_upload` refuses cancellation. The rename can
   still fail.
4. **Publish.** A worker writes the final envelope and attempts to rename the file over the object's
   name. It closes the descriptor before returning either success or known failure. The completion
   carries no file. The coordinator applies the result before allowing another open, publication or
   eviction for that key. The server sends 201 only after the coordinator applies a successful
   result. By then the client may have disconnected.

### Follow a PUT in the source

To see why losing a reply doesn't undo a replacement, follow the last write back from disk:

1. In the [HTTP driver](../crates/kuna-server/src/server/requests.rs), `publish_upload` hands the
   private file to [`Engine::prepare_publication`](../crates/kuna-engine/src/lifecycle.rs). Find
   [`Engine::submit`](../crates/kuna-engine/src/operation.rs) for the point where acceptance makes
   publication noncancellable.
2. The worker runs [`DiskJob::Publish`](../crates/kuna-server/src/executor/work.rs).
   [`Files::try_publish`](../crates/kuna-server/src/files.rs) attempts the rename and classifies the
   result. The worker doesn't change the index.
3. In [`apply_return`](../crates/kuna-server/src/server/jobs.rs), look at the order of the
   `Continuation::Publish` branch. It calls
   [`Engine::apply_publication`](../crates/kuna-engine/src/lifecycle.rs) even when there's no
   request left to answer. On success, `settle_upload_work` calls
   [`Core::published`](../crates/kuna-core/src/transitions.rs) to retire the old entry and make the
   new one live.

In the [worker tests](../crates/kuna-server/src/server/native_tests/workers.rs), search for
`native_worker_late_publication`. Another client has already taken the connection slot. It mustn't
receive the old client's 201.

### Cancellation and cleanup

Finishing the last private write doesn't authorize publication. The driver applies the result, then
checks the request deadline before offering publication. The same check applies after setup for an
empty PUT. If the deadline has passed, the driver cancels the upload instead. Once the executor
accepts publication, even an expired request can't undo it.

Closing the client socket isn't a cancellation request. Once the driver has the full body, it can
still submit publication before the deadline even if the client has disconnected.

When the driver cancels a receiving or ready upload, the **full reservation** moves to garbage, even
if the worker has written only part of the body.

| Resource                     | Available for reuse                                      |
| ---------------------------- | -------------------------------------------------------- |
| Upload slot                  | Immediately, with a new generation                       |
| Entry slot and charged bytes | When the coordinator applies a successful cleanup result |

Engine records the upload generation and offset when it prepares a write. A late result can't
advance a new upload in the same slot, but the worker can still hold the old file open.

Engine can roll back an unissued publication and return its live file. Executing the job instead
closes the file. Applying success turns the reservation into stored bytes. Applying a known failure
leaves garbage. Cleanup can reclaim garbage only after outstanding work settles, descriptors close
and private unlink succeeds or confirms absence. Failed unlink retains the entry slot and charge for
retry. Dropping a Rust `File` by itself establishes none of that except closure.

An envelope write can fail before the worker attempts rename. The old name is then untouched. On
local storage with
[POSIX rename semantics](https://pubs.opengroup.org/onlinepubs/9799919799/functions/rename.html),
Kuna also treats explicit refusals such as permission denied, a read-only directory or a full disk
as known failures. The [file adapter](../crates/kuna-server/src/files.rs) lists those errors. POSIX
excludes `EIO` from its guarantee that the destination stays unchanged. On `EIO` or an unrecognized
rename error, the worker reports `Unknown`. The server aborts without retrying, acknowledging the
PUT or reclaiming either version. [Recovery](#storage-ownership-and-recovery) checks the file
actually named on disk and rebuilds its charge.

The [cancellation example](testing/simulation.md#capture-a-checkpoint) reuses the upload slot with
seven bytes still in flight. When that write finishes, the new upload's `written_bytes` stays at
zero.

## Reads, replacement and eviction

### Replacement with an active reader

GET 1 opens A (1 KiB) and a PUT replaces it with B (2 KiB). Each file also has a 48-byte envelope.
The table shows what GET 2 would see if it arrived at each point, assuming enough free capacity and
no other work.

| Point                                    | GET 1 holds | GET 2 sees | Reserved bytes | Stored bytes |
| ---------------------------------------- | ----------- | ---------- | -------------: | -----------: |
| B reserved, publication not yet prepared | A           | A          |          2,096 |        1,072 |
| Rename succeeded, result not yet applied | A           | Waits      |          2,096 |        1,072 |
| Publication applied                      | A           | B          |              0 |        3,168 |
| Engine releases GET 1's pin after close  | Nothing     | B          |              0 |        2,096 |

A **pin** keeps a version in the accounts. The open descriptor keeps that version's bytes accessible
after rename. The coordinator takes the pin and blocks conflicting changes until it applies the
worker's open result.

The driver frees the connection slot as soon as the socket accepts the last response byte. If the
read holds a descriptor, the pin and storage charge remain until the coordinator applies the close
result, even for an error response. With no operation credit, the driver keeps the descriptor as
close debt. If the open failed without returning a descriptor, the coordinator can release the pin
without a close job.

Reserving just the size difference would undercount the overlap. Even a smaller replacement can fail
admission near capacity. If you're investigating a 507,
[look for the reader](protected-access.md#diagnose-storage-and-resource-pressure) as well as the
writer.

### GET verification

A successful download takes **two passes** over the body using the same descriptor. The server
checks the envelope's digest and length against the pinned metadata and hashes the entire body,
including an empty body, before sending HTTP 200. For a body with two chunks, A and B, the server
finishes hashing B and sends the response headers before it reads A again.

```text
Pass 1                             Headers    Pass 2
hash A → hash B → digest matches → send 200 → read A → send A → read B → send B
```

Reading twice lets the server detect corruption before replying without holding the entire object in
memory. This assumes no external writers. Verification can't prevent a hardware or transmission
error on the second pass. [Clients](client.md#read-before-generating) still have to check that the
whole response arrived.

### Admission and eviction

While new uploads compete for space, the server must keep giving other work bounded turns. That
includes serving reads, processing uploads that already have reservations, applying disk results and
cleaning up files. The [sustained trial](testing/measurements.md#run-the-sustained-capacity-trial)
measures successful reads, replacements and new writes under churn.

Even if every PUT succeeds, a worker can miss on every GET. Start with an empty store that fits two
of three equal-sized files. Request A, B and C in order, one at a time, and publish each miss.

| Request | GET  | PUT evicts | After PUT, oldest first |
| ------- | ---- | ---------- | ----------------------- |
| A       | Miss | None       | A                       |
| B       | Miss | None       | A, B                    |
| C       | Miss | A          | B, C                    |
| A       | Miss | B          | C, A                    |
| B       | Miss | C          | A, B                    |
| C       | Miss | A          | B, C                    |

Once the store fills, each PUT evicts the **next** file the worker will request. Every pass ends
with B and C in the store and A due next.

Ownership rules decide **which files are safe to remove**. The eviction policy chooses among them.
In this example, [room for one more file](configuration.md#which-limit-evicted-my-file) breaks the
cycle. When the working set won't fit,
[compare policies](testing/measurements.md#compare-useful-work-at-capacity) by what workers can
reuse before the next eviction. Only the client knows which results still apply and what they'd cost
to regenerate.

#### When all upload workers stall

A new upload could evict a healthy entry just to sit in a queue. Before reserving space, the driver
can [wait for a stalled worker](disk-jobs.md#when-all-upload-workers-stall) without claiming a file
or storage. The original request deadline still applies.

#### Making room for a PUT

To find a competing writer, Core scans at most `uploads_max` slots. Each private entry belongs to
one active upload until publication or discard. Core checks that upload's entry generation before
comparing keys. Finding a free entry or looking up a published key still scans the entry array.

If an upload fits, [Engine](../crates/kuna-engine/src/admission.rs) reserves it immediately. If the
body plus envelope couldn't fit even in an empty store, Engine rejects it **without evicting
anything**. Only entry or byte pressure can start reclamation. The key, object limit and available
request/upload identities must still be valid. Callers that don't allow eviction can request a
reservation directly.

One pending admission at a time gets to make room. Otherwise a series of small uploads could spend
the capacity just reclaimed for a larger one. Other new uploads wait. Reads, reserved uploads and
cleanup can still run. A stuck eviction can hold up new admissions even with a spare disk worker.
That's the cost of avoiding another allocator for competing claims.

Core links live entries in publication order using links in the entry pool. Retirement unlinks in
constant work. Replacement appends a new publication, reads don't move it, and recovery rebuilds the
order from directory traversal. Slot number makes a poor proxy for age: evicting by slot could throw
out the value just written to a reused slot while older files stayed untouched. This isn't LRU
either. A popular value can go before a newer one nobody has read.

Each turn inspects at most 16 live entries, oldest first, and selects at most one unlink. Pins and
[key fences](#namespace-fences) skip a candidate but consume a visit. If another operation removes
the next entry, retirement advances the cursor before the slot can be reused. An attempt ends at the
end of the list or after `entries_max` visits. Waiting for an operation credit costs no visits. A
constant-time byte check avoids retrying a linear admission scan while a known byte deficit remains.
Entry and identity checks can still scan their pools.

Engine keeps the key, length, nonwrapping admission ID, remaining scan budget, pending unlink and
cancellation flag inline. It reserves the whole upload as soon as it fits, **after** applying the
necessary unlinks. No reservation or private file exists during reclamation. The original ten-second
deadline holds throughout.

Eviction isn't transactional. Engine can roll back an unissued victim. An issued unlink retains its
credit, fence and admission claim until application.

In this [admission test](../crates/kuna-engine/src/admission/tests.rs), six files of 49 bytes each
fill a 294-byte store. A PUT needs 98 bytes including its envelope. A second PUT needs just 49. Even
after the first eviction frees enough for the smaller PUT, it can't spend that space while the
larger request still has an unlink pending.

| Event                                             | Stored bytes | Reserved bytes | Smaller PUT |
| ------------------------------------------------- | -----------: | -------------: | ----------- |
| First eviction applied, second unlink issued      |          245 |              0 | Must wait   |
| Larger PUT cancelled after second unlink succeeds |          245 |              0 | Must wait   |
| Engine records the result                         |          245 |              0 | Must wait   |
| Engine applies the result, smaller PUT retries    |          196 |             49 | Admitted    |

A known unlink failure retains the victim and its charge and ends the attempt. An unknown result
keeps all outstanding obligations. Pins, conflicts, unavailable identities, the scan limit or the
deadline can defeat admission after successful evictions.

## Coordination and resource ownership

<a id="production-coordination-and-simulation"></a>

### One coordinator for the server and simulator

The HTTP driver and the simulator each use their own instance of Engine to change Core. The driver
sends jobs to disk workers. The simulator runs the same jobs against a model of the disk. In both
cases Engine applies the completion.

```text
HTTP driver → Engine → Core
simulator   → Engine → Core
```

[`kuna-core`](../crates/kuna-core/src/lib.rs) owns the entry, upload and reader pools. Its
transitions track visibility, pins and storage charges without allocating, calling the OS, reading a
clock or drawing random numbers. [`kuna-engine`](../crates/kuna-engine/src/lib.rs) privately owns
Core. [`kuna-server`](../crates/kuna-server/src/server.rs) supplies the HTTP driver, workers,
filesystem adapter and diagnostics. It can inspect Core facts but has no mutable path around Engine.
These are internal Rust interfaces, not an SDK.

The [simulator](testing/simulation.md#model-the-intervals-another-operation-can-observe) can pause
after a successful rename but before the coordinator receives the result. A test can then check that
a new open on the renamed key waits while an unrelated key remains accessible. The simulator uses
the same Engine methods as the server to prepare, submit and complete jobs.

The simulator derives
[expected values and owners](../crates/kuna-server/src/simulation/seeded/oracle.rs) from the history
it generated. Deriving them from Engine's own records could hide an error such as a pin on the wrong
file. [Native tests](../crates/kuna-server/src/server/native_tests.rs) check what the model can't
observe, including inode identity and lock lifetime.

A job owns what its worker needs: a file, hash state, buffer or immutable value description. Setup
can create a file, publication takes a sealed file and cleanup needs only an entry identity.
Separate payload types keep those operations distinct on one queue. A completion returns resources
and a physical result. A copied receipt identifies work but owns none of it. Engine checks
generation, phase, operation kind, exact outcome and progress before applying a completion, even if
the request no longer exists.

### Keys and operation identities

| Identity                          | What it tells you                                                                                                                          |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `ObjectKey` or `Key::Probe`       | A client's 64 validated lowercase hex bytes or the separate sccache startup probe. Neither is the stored-byte `Digest` (32 SHA-256 bytes). |
| `RequestId(u64)`                  | One admitted read or upload, monotonic within the process. Other HTTP requests don't get one.                                              |
| `EntryId`, `UploadId`, `ReaderId` | One generation of a private pool slot. Copying a handle doesn't keep the slot alive. Revalidate it before issuing work.                    |
| `OperationId`                     | One disk operation. A single upload can have many of these, and a job can outlive its request.                                             |

Generations don't wrap. A slot at `u64::MAX` retires until restart. Exhausting request IDs rejects
new work. Pool counts must fit `u32`. Completions don't survive process restart. Diagnostic counters
saturate rather than wrap.

### Namespace fences

A fence blocks conflicting operations on one key. Engine claims the fence when it prepares the job,
before the driver submits it. Here a GET arrives before the rename. Even after the worker reports
success, the GET waits for Engine to **apply the result** and update the index.

```text
      job prepared     file renamed    result reported   result applied
Fence       ╰─ held ─────────┴────────────────┴─────────────────╯ → released
GET              wait ┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄╯ → can open
```

Engine uses the pending operation record itself as the fence. Its generation-checked entry supplies
the key. No second key table or key copy is needed. Checking a conflict scans at most
`operations_max` records (at most 16). An eviction scan checks at most `min(scan_max, entries_max)`
candidates against them. A fenced candidate costs a visit but no new credit. Direct victim selection
with no eligible entry reports Busy if it encountered a fence, otherwise None (including
all-pinned). An admission can skip a fenced candidate and keep scanning.

Read-open, publication, eviction and private descriptor close hold a fence. Rolling back unissued
work or applying a known outcome releases it. Successful unlink that hasn't been applied still holds
the fence and charge. Failed unlink keeps the entry charged. A healthy value stays visible and a
corrupt value stays hidden. An unknown result can't be retried as a known failure.

A GET that encounters a fence waits in its connection slot without taking a pin or credit. The
driver retries on a later turn within the original deadline. A client can close its write half after
sending the GET and still read the reply. Read EOF alone therefore doesn't retire the waiter.
Without a distinguishable socket error the slot can remain occupied until the fence clears or the
deadline expires.

Cancelling an _issued_ read-open is different. The fence and pin remain until the open result is
applied. If it returned a descriptor, only close application can release the pin. Existing readers
and private body writes don't change the namespace. Other keys can progress with spare workers,
credits and storage.

### Operation credits and buffers

A credit is room to track one disk job until Engine applies the result. A buffer holds bytes for a
transfer. Neither comes back just because a worker took a job off the queue.
[Follow the credit and buffer](disk-jobs.md#operation-credits-and-buffers) through a slow download
and cancellation.

<a id="http-continuations-and-passive-maintenance"></a>
<a id="native-executor-protocol"></a>
<a id="worker-shutdown"></a>

The [HTTP driver](disk-jobs.md#http-continuations-and-passive-maintenance) can reuse a connection
slot while the [executor](disk-jobs.md#native-executor-protocol) still owes a result. During
[shutdown](disk-jobs.md#worker-shutdown), the difference between a delayed result and an unknown one
determines whether the driver can drain or must abort.

<a id="confidence-disciplines-in-rust"></a>

### What Rust can and can't guarantee

Moving a `File` makes the next owner unambiguous. It doesn't establish that unlink succeeded or that
this reader opened the right version. Kuna borrows the emphasis on bounded work and independent
fault histories from
[TigerStyle](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md)
and
[TigerBeetle's simulator](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md),
not their storage architecture.

Cheap ownership checks stay active in release builds. Core validates entry and upload phase before
transferring charges. `end_read` checks the reader still names the same entry incarnation. Engine
claims only a free, nonexhausted operation slot. Releasing it checks the exact generation and
`Preparing` or `AwaitingApplication` phase. Buffer return requires an empty destination. These
guards catch an overwrite. They can't detect a premature release from an otherwise valid phase.
[Independent tests](TESTING.md#what-the-tests-establish) check values, charges and owners across
those intervals. Whole-pool audits belong there, not in every serving turn.

Resource arithmetic and conversions are checked, including layout sizes and conversions from
fixed-width external IDs to `usize`. Release overflow checks stay on. Steady-state allocations,
scans, queues and retries need an owner and a bound. `#[must_use]` on jobs, completions, pins and
result wrappers catches accidental discard, not every way of losing an obligation. Explicit drop,
bindings and unannotated wrappers can bypass it. Known failures, stale notifications, invalid input
and exhausted pools are handled outcomes, not invariant panics. See [Style](../STYLE.md#unsafe-code)
for the allocator-measurement exception.

## Storage ownership and recovery

Kill the process just before or just after rename. In either case there's no new in-memory index to
consult on restart. The name on disk tells the next owner which file to verify. The
[replacement crash test](../crates/kuna-server/src/server/native_tests/workers/replacement.rs) stops
a real process on both sides of that boundary.

The [file adapter](../crates/kuna-server/src/files.rs) locks an explicitly supplied directory
exclusively. First use requires a successful enumeration of an empty directory before creating the
`.kuna` marker. It doesn't follow a symlink in the final directory component. A familiar-looking
filename isn't permission to delete it.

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

Verifying every body delays startup. Deferring verification until the first GET would leave corrupt
files occupying capacity indefinitely if nobody reads them. The server would still have to account
for every retained file at startup.

If a file becomes corrupt during service, hiding it doesn't release its pathname or charge.
Replacement retires it just like a live value. Otherwise, once its readers close, the bounded
cleanup sweep rechecks the incarnation and uses the ordinary eviction fence to unlink it. A failed
unlink keeps the charge for another sweep. A late failure on an already replaced descriptor never
authorizes removing the new name.

**Process-crash recovery is not power-loss durability.**
[Rename](https://man7.org/linux/man-pages/man2/rename.2.html) preserves an existing reader's open
file across replacement. There is no [fsync](https://man7.org/linux/man-pages/man2/fsync.2.html)
policy promising that acknowledged bytes survive a power cut. Clients must tolerate losing the whole
cache. The format isn't a public interchange standard. A change needs a compatibility or cache-loss
policy. Earlier prototype caches have no migration path. The store is local, with no replication or
direct I/O requirement.

<a id="artifact-and-client-contract"></a>

## Client and server responsibilities

If you upgrade the [API index generator](client.md#key-the-work-not-the-result) on one worker, that
worker must use a new key even if the source hasn't changed. Otherwise it can reuse an index from
the old generator without ever running the new one.

Derive the key from an unambiguous encoding of the source identity, recipe version, settings and
scope. Include a distinct domain tag for each kind of artifact, such as `api-index/v1`. Versioned
keys reduce collisions, but they don't isolate tenants. All clients share capacity and eviction.

The key must be exactly 64 lowercase hex digits, but it needn't be a hash of the body. A client can
PUT different bytes at the same key. A GET returns the complete stored value or fails. Kuna computes
a separate SHA-256 digest to detect storage corruption. A valid checksum can protect the wrong
compiler result just as well as the right one.

Before using a hit, validate the payload and check the caller's current permission to use it. On a
miss or an unusable hit, regenerate the result locally from authorized inputs. Keep authoritative
inputs, records and instructions outside the cache.

The client decides when to refresh the cached copy. Bound the total time spent on lookups, retries
and publication. If the PUT fails or you lose the reply, keep the local result. Kuna offers no
conditional write, immutability or exactly-once guarantee.

<a id="observable-results-and-failure-domains"></a>

### What failures mean for clients and the server

| Observation             | Meaning                                                                                                                                                                                                |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| GET returns 404         | No visible entry for a valid key. A bad route can also return 404. Eviction can turn a previous hit into a miss.                                                                                       |
| Request rejected        | Invalid framing or limits can return 400/411/413/431. A competing upload for the same key can get 409. Upload pressure returns 507, read pressure 503. An admission can evict files and still fail.    |
| Known I/O failure       | The coordinator records the failure and any bytes written before it. The client may see 500, 507 or a closed connection. A 507 alone does not identify the failing operation.                          |
| Corrupt value           | Before sending 200, the server checks the envelope and hashes the body. Confirmed corruption fails the detecting read and hides that incarnation from new reads. An I/O error alone leaves it visible. |
| Truncated GET after 200 | Verification succeeded, delivery didn't. A later read or socket write can fail. Require the complete declared body and validate it before use.                                                         |
| PUT interrupted         | If the driver cancels before the executor accepts publication, a GET can see the old value or a miss. Disconnect alone doesn't guarantee cancellation. Accepted publication must settle.               |
| PUT reply lost          | The client doesn't know whether publication succeeded. Another PUT is a new replacement, not a harmless acknowledgment retry.                                                                          |

A lost HTTP reply leaves the **client** uncertain. An unknown filesystem outcome leaves the
**server** uncertain. It must retain the operation credit, key fence, pins and charges that depend
on the outcome. A timeout can't release them. The executable aborts on a reported unknown outcome or
contradictory metadata and recovers the store at the next start. A recoverable driver failure with
returning I/O takes a separate [drain path](disk-jobs.md#worker-shutdown).

<a id="http-protocol-and-resource-limits"></a>

## HTTP protocol

The HTTP API implements the WebDAV subset used by sccache 0.18.0. [Other clients](client.md) use the
same object route. `KEY` is the full 64-digit lowercase hex key, including the three digits in the
path.

| Request                                   | Behavior                                                                                                                    |
| ----------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `GET /rust-ci/v1/a/b/c/KEY`               | No request body. The path components must match the first three digits of the key. A hit returns 200 and the declared body. |
| `PUT` to the same path                    | Requires one numeric Content-Length. Returns 201 after publication is applied.                                              |
| `GET` or `PUT /rust-ci/v1/.sccache_check` | sccache startup probe.                                                                                                      |
| `PROPFIND` on a collection                | Requires exactly one `Depth: 0`. Reports collection type and `getlastmodified`.                                             |
| `MKCOL` on a recognized collection        | Returns 405. The collections already exist.                                                                                 |
| `GET /_inspect` or `/_inspect?slot=N`     | Bounded applied-state page. See [inspection](#inspection-and-replay).                                                       |

Paths must match their ASCII spelling. The [parser](../crates/kuna-server/src/protocol.rs) doesn't
decode aliases or traversal into filesystem names. [httparse](https://docs.rs/httparse/) handles
HTTP syntax. Kuna requires CRLF and rejects duplicate or nonnumeric lengths, Transfer-Encoding,
nonidentity Content-Encoding, expectations and unsupported discovery depth. Every response closes
the connection. There's no HEAD, DELETE, listing or conditional write API.

The [data listener](../crates/kuna-server/src/server/requests.rs) decides what to do from the
bounded request prefix before consulting Engine. A PUT can start with just the head. A collection
request waits for the declared body, even for an unsupported method. Invalid targets get a 404 with
`not found` and a newline. A valid key with no value gets an empty 404. The separate operator
listener accepts only its inspection profile.

[`server/response.rs`](../crates/kuna-server/src/server/response.rs) encodes headers and the final
CRLF for buffered and streamed responses. Indentation in the
[collection XML](../crates/kuna-server/src/server/response/collection.xml) counts toward
Content-Length. Collection and inspection bodies are borrowed until encoded into a connection
buffer. Overflow is an error, never a successful partial response.

## Resource accounting

<a id="startup-options"></a>

[Startup options](configuration.md#startup-options) set the endpoint and capacity. The
[fixed limits](configuration.md#fixed-limits) on requests, workers and buffers hold independently of
the storage budget. Raising the budget lets Kuna retain more bytes without raising the per-object
limit.

### Logical storage accounting

```text
charge = declared_body_bytes + 48
stored_bytes = live + named corrupt + reader-pinned retired + garbage charges
reserved_bytes + stored_bytes <= disk_bytes_max
```

A byte budget isn't a device quota. Account for block rounding, directories, inodes and journals
separately. The page cache also sits outside these accounts.

<a id="current-memory-accounting"></a>

### Memory accounting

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
across compaction. Engine copies the next bytes directly from the transfer buffer or the saved
read-ahead range into job-owned storage. No job borrows reusable connection storage. A socket turn
transfers at most 64 KiB. Pending jobs return control to polling.

The driver has at most 16 inline pending continuations and 32 descriptor-retirement records (16
connections plus up to 16 operation returns). Engine's pressure-admission intent is inline too. The
submission transport needs `Q * size_of::<Issued>()` and the return transport
`2 * Q * size_of::<Event>()`, plus channel bookkeeping, shared references and at most 16 join
handles. Startup reserves handle storage fallibly before spawning. Standard-library allocation can
still abort on OOM. The pinned standard library can lazily allocate one cached wait context per
worker. The executable check allows four such allocation calls and 256 requested bytes **in total**,
not per job.

<a id="worker-memory-qualification-model"></a>

#### Estimating memory with workers and buffers

```text
M_owned = M_heap_pools + inline driver/connection records
        + submission/return transport + operator buffers + W * configured_stack_bytes
```

Count embedded fields once. The 16 connections use 1 MiB for transfer buffers and 4 MiB for PUT
read-ahead. Eight operation buffers cost another 512 KiB and the operator buffers 50 KiB. Four
requested 2 MiB stacks, OS stack rounding, guard pages and runtime overhead are additional. Neither
this equation nor the Rust allocation meter measures RSS. The meter totals calls and requested
bytes, including startup and recovery. It doesn't measure live heap, allocator bookkeeping, libc,
stacks, kernel buffers or page cache.

The
[current capacity criteria](testing/artifact-qualification.md#standalone-final-qualification-criteria)
count Kuna and **both** nginx processes. The test guest isn't a minimum host size. When changing
these limits, measure successful mixed work against a full cache. Separate GET and PUT tail latency,
retention, CPU and RSS. Include proxy and cleanup costs. The metadata thread can saturate while the
disk is idle. Measure scanning, copying, hashing, filesystem time and coordinator contention before
picking a remedy. Neither a representable allocation nor a fast 507 demonstrates useful capacity.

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

Use the [operator guide](protected-access.md#diagnose-storage-and-resource-pressure) to inspect a
running cache. The [kuna-observe proposal](observability.md) shows how a separate client could
explain a held resource and what even repeated probes can't tell you about a timed-out PUT.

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

The driver counts each known disk failure once when it applies the result, even if the request has
ended. For example, a failed write and a failed cleanup add two to `io_failure_count`. Closing the
connection adds nothing by itself. The counter also includes socket I/O errors. It saturates at
`u64::MAX`, but `last_io_failure` still updates with each recorded failure.

Inspection costs CPU and scheduler time. The data listener spends a data slot on it. The protected
operator listener has separate buffers and slots. Measure its cost separately from cache traffic.

A capture isn't a replay image. A [replay bookmark](testing/simulation.md#replay-a-failure)
identifies source, compiler, config, initial state, scheduler version, seed and event prefix.
Restoring execution would also need pending I/O, filesystem, RNG and scheduler state. Production
HTTP exposes no fault injection, mutation or rollback controls.

## Protected cache and operator access

Clients can fill every data slot before sending a single complete header. On a shared listener, that
also prevents an operator from inspecting the stalled requests. The [protected gateway](gateway.md)
routes inspection to a separate Unix socket with its own connection slots. Both sockets reach the
same coordinator. A second nginx process checks credentials without blocking the forwarding loop.

<a id="installed-boot-and-restart"></a>
<a id="proxy-transport-choices"></a>

See [transport choices](gateway.md#proxy-transport-choices) for timeouts and connection closure,
[boot and restart](gateway.md#installed-boot-and-restart) for service ordering, and the
[operator guide](protected-access.md) for provisioning and safe restart.

### Readiness

Listeners open only after argument validation, recovery and worker startup. Before then, a failed
connection means unavailable. Once connected, read the complete inspection response and check
`readiness`. HTTP 200 alone isn't a readiness verdict. The first matching state wins:

| Value       | Meaning                                                               |
| ----------- | --------------------------------------------------------------------- |
| `draining`  | Data admission stopped. Kuna is settling work or joining workers.     |
| `degraded`  | Descriptors await close preparation. Pins and charges are still owed. |
| `saturated` | All data slots, operation credits or transfer buffers are occupied.   |
| `ready`     | Recovery finished, admission is open and none of the above applies.   |

A key can still be fenced and a syscall can still fail when the server reports `ready`.
`io_failure_count` and `last_io_failure` are historical, not a health probe. Use
`data_admission_open`, `close_debt`, `operator` and the ownership records to
[diagnose resource pressure](protected-access.md#diagnose-storage-and-resource-pressure). There's no
`/_ready` endpoint.

Each poll turn allows one operator accept and one nonblocking operation per occupied operator slot
before ordinary data work. The [operator driver](../crates/kuna-server/src/server/operator.rs) has
two slots, 8 KiB input and 17 KiB output each (50 KiB total, plus records and kernel costs). Neither
capture nor parsing claims an Engine credit. A peer failure closes only that slot. During
[drain](disk-jobs.md#worker-shutdown), the driver services this listener through worker join as long
as it remains usable. It logs the final result afterward so a blocked log sink can't stall
inspection.

A slot expires one second from backend acceptance, checked each turn. Trickled input or blocked
output doesn't extend it. A third connection is closed rather than queued in userspace. Expiry
releases no data resource. Progress requires a runnable owner and proxy: starvation, blocked startup
logging, process failure or expensive proxy authentication can make inspection unavailable. Use a
whole-request deadline on the external probe. It can report a wedged owner, not repair one.

<a id="client-reuse-and-outage-limits"></a>

## Compiler reuse and outage limits

### Whole-build outage allowance

To qualify bounded fallback, a build using released sccache must finish with the same outputs as a
matched uncached build and take at most five additional seconds during a cache outage. Measure the
**whole build** from client startup through shutdown, including remote attempts, retries and local
compilation. A per-lookup timeout starts over at each step in a dependency chain. Direct sccache
hasn't met the allowance. Changing the allowance requires requalifying the affected client behavior.

<a id="workflow-feasibility-decision"></a>

### Why sccache remains experimental

A Linux/ext4 build trial with Rust 1.96.1 and sccache 0.18.0 got 108 of 108 eligible hits per
variant at matching worker paths, but no full-CI speedup at 256 entries and 1 GiB. Outputs matched
each worker's uncached references. sccache hashes the compilation directory and relevant Cargo
paths, so even identical source at different roots needn't share keys. Kuna doesn't normalize them.

A
[separate experiment with a configurable read timeout](testing/earlier-results.md#one-timeout-per-lookup)
exceeded the outage allowance on successive clean builds. Further compiler workload and capacity
trials depend on bounding those waits while preserving healthy hits, reuse after recovery and the
build's local output when a PUT reply is lost. Standalone artifact-cache qualification proceeds
independently.

## Installed-service qualification

The [standalone trial](testing/artifact-qualification.md) uses independently specified bytes. Its
consumer allows five seconds per GET or PUT with no retries. That's not the compiler's five seconds
**per build**. A miss, rejection, incomplete or invalid value, or unavailable cache returns control
to the consumer. An uncertain PUT mustn't invalidate a local result.

Test publication, capacity, protected access, worker failure, readiness, restart, same-artifact
replacement and storage-preserving removal on the
[exact installed archive](testing/service-qualification.md#check-an-installed-archive). Public
distribution also needs a verified download. Results don't transfer to a rebuild. No cross-version
upgrade has been tested. Each application needs its own
[reuse test](testing/artifact-qualification.md#qualify-a-selected-artifact-client) for correct
output, work avoided and bounded fallback.
