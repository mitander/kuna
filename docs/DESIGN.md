# Design

A client is reading a cached result when another starts replacing it. The writer disconnects halfway
through. The first reader still has its file open, and the unfinished replacement still occupies
space. What should the next GET see? Which bytes can the cache safely stop counting?

Those are different questions. Renaming a file changes what a new reader opens, not what an existing
reader holds. Ending a request doesn't remove its private file or settle a write already in
progress. Kuna tracks visibility and resource ownership separately so neither event can make
occupied space disappear from the accounts.

The payload might be a compiler archive or another derived artifact. Kuna stores complete opaque
values in ordinary files on local SSD. Clients decide which work those values can replace. The
server's job is useful service from a full cache, with explicit limits and accountable failure.

The [client boundary](#artifact-and-client-contract) explains what the bytes mean to Kuna. The
[implementation status](#implementation-and-qualification-status) separates working paths from
unfinished design and qualification. Follow a value through the mechanisms:

- [Upload publication and cleanup](#upload-publication)
- [Reading, replacement and eviction](#reads-replacement-and-eviction)
- [Disk coordination and resource owners](#coordination-and-resource-ownership)
- [Storage ownership and recovery](#storage-ownership-and-recovery)
- [HTTP protocol and resource limits](#http-protocol-and-resource-limits)
- [Applied-state inspection and replay](#inspection-and-replay)
- [Protected cache and operator access](#protected-cache-and-operator-access)
- [Client reuse and outage limits](#client-reuse-and-outage-limits)

## Direction and tradeoffs

V1 keeps Rust, ordinary local files and one metadata owner. Core's deterministic transitions and
Engine's production coordinator run under simulation, with independent expectations for values and
resource lifetimes. The sccache route stays available as an experimental client, without making the
storage engine depend on compiler formats.

CLOCK, a capped-bucket index and recovery without eager body hashing remain candidates, not
implemented requirements. Host size, useful capacity, entry counts and worker/buffer budgets need
workload evidence. The [status table](#implementation-and-qualification-status) distinguishes
implemented paths from remaining qualification.

### Accepted costs

A replacement reserves its entire new value, even while readers hold the old one. A GET hashes the
stored body before sending HTTP 200, then reads it again to stream. These costs buy a clear
publication and integrity boundary without an object-sized buffer.

One metadata owner makes ordering easier to explain. It also concentrates work, so bounded turns and
useful throughput both matter. Under pressure, Kuna can reject work rather than let resource use
grow without a bound. Quick rejection alone doesn't make a useful cache.

Cache loss is an accepted failure mode. Kuna doesn't take on database durability, replication or
consensus. Identity and applicability stay with the client. The backend can't create reuse that its
client's keys and validation rules don't permit.

## Artifact and client contract

### Who decides whether a hit is usable?

A key is exactly 64 lowercase hexadecimal characters chosen by the client. It need not be the body's
hash. Kuna computes a separate digest for stored-byte integrity, not a content-addressed identity,
provenance statement or proof that an artifact belongs to its inputs. Different complete values may
replace one another at the same key. There is no compare-and-swap, immutable-object, exactly-once
publication or server-side recipe execution contract.

The client owns reusable-work identity, artifact schema, provenance, current permissions,
derivation, refresh and fallback. Kuna validates the key, framing and body bounds, publishes
complete bytes and accounts for storage and execution resources.

A valid checksum can protect the wrong result perfectly. Clients must still validate applicability
and current permission on every hit. Source evidence, instructions, recipes, graph/index semantics
and authoritative annotations stay outside Kuna. A warm hit grants no new permission. Clients must
remain correct if the whole cache disappears, so Kuna cannot be the sole home for source or durable
records.

### Standalone artifact transport and isolation

The standalone artifact API uses the existing `/rust-ci/v1/a/b/c/KEY` route, with fanout matching
the first three key characters. It needs GET with no body and PUT with one numeric Content-Length
under the [protocol limits](#http-protocol-and-resource-limits). GET success requires 200 and the
complete declared body. PUT returns 201 after publication application. Connections close. No HEAD,
DELETE, conditional writes, listing or general WebDAV support is implied.

The route spelling is compatibility, not a compiler-format parser. A neutral route would add parser
and qualification work without changing storage ownership. No new route, namespace or SDK is
selected without a demonstrated client requirement. Application integrations qualify separately from
this byte-storage API.

Use a dedicated loopback instance and owned store for each client trial. Mixed-client shared-store
interference is excluded from the first support profile, not qualified isolation. Shared entry and
byte pools permit eviction and resource interference even when keys never collide. Clients should
hash an unambiguous, versioned, domain-separated identity into the required key spelling to avoid
accidental overlap. That convention supplies no authorization, provenance or per-client quota. All
local processes that can reach the listener must be trusted. The optional
[protected profile](#protected-cache-and-operator-access) still trusts every writer across its
cache.

### Build-client traces

The ordinary build route remains compiler → sccache → Kuna, without a companion:

```text
source + compiler/settings → sccache chooses key → GET Kuna
  complete archive hit → sccache validates/restores → build output
  miss → local compilation → build output + optional PUT of complete archive
qualification → compare output with that worker's uncached reference
```

Kuna never unpacks the compiler archive or rewrites sccache's keys. Independent output checks belong
to [client qualification](testing/client-qualification.md), not to a server checksum.

A failure trace separates safe storage from a useful build:

```text
sccache PUT → private partial file → disconnect → cancellation + charged cleanup
next GET → old complete value or miss, never the partial file
sccache recovery → local compilation/repair where the client permits it
backend absent or stalled → repeated client waits or startup rejection can fail the build
```

Fallback is not currently qualified within the whole-build allowance. Preserving this route does not
promise builds always succeed during cache failure. The
[unchanged build outage policy](#whole-build-outage-allowance) remains a condition of build support.

### Artifact-client traces

A producer of derived artifacts can use the same byte-storage boundary without teaching Kuna its
application semantics:

```text
exact source identity + versioned recipe/settings → domain-separated key → GET Kuna
  200 + complete body → client validates versioned artifact envelope and applicability
    applicable + currently permitted → use derived artifact, retain original evidence references
  miss/rejected/inapplicable/unavailable → derive from authoritative source or report client failure
    valid derived artifact → optional bounded PUT, independent of returning the usable result
```

The producer defines the canonical identity and versioned client envelope, including all inputs that
affect applicability, such as source version, recipe, settings and scope. This envelope is inside
the opaque body, distinct from Kuna's storage envelope. Selection and refresh remain client policy
even when several derived outputs are valid for one identity.

```text
cache returns intact bytes for an old recipe → client rejects applicability → derive current result
optional PUT completes, reply is lost → keep the already-derived result, mark publication unknown
later GET may find a complete value or miss → validate again, do not repeat a charged derivation
  merely to resolve the lost PUT reply
```

The client must bound the entire optional-cache path, including lookup, retries and publication, and
define derivation/source-unavailability failures. Kuna neither executes recipes nor recovers source
evidence. The
[client qualification requirements](testing/artifact-qualification.md#qualify-a-selected-artifact-client)
cover applicability, failure trials and comparison with no cache and competent app-owned storage.

### Observable results and failure domains

A **miss** is a valid object GET with no visible value, returned as 404. Invalid paths can also
return 404, so a client needs to check its routing rather than interpret every 404 as an empty
cache. A previously present value can disappear through eviction. Admission can even evict something
and still reject the new upload. There is no retention or successful-admission promise.

**Rejected requests and known I/O failures** are operating results, not broken invariants. Malformed
input and size limits produce 400/411/413/431, a same-key receiving upload conflicts with 409,
upload pressure returns 507 and read pressure returns 503. Known storage failures can return 500/507
or close the connection. None implies a successfully stored or delivered value.

**Corruption** is checked before HTTP 200: Kuna verifies the envelope and hashes the body. Detected
damage returns an error. The current runtime doesn't automatically retire corrupt values, so a GET
may fail repeatedly until replacement, eviction or restart. Eager restart recovery discards
recognized corrupt values. A later read or transmission failure can still truncate a response after
200. Clients must require a complete body and validate their own artifact envelope.

During **replacement**, the writer reserves the whole new value plus its storage envelope. Pinned
readers finish the version they opened. New readers see the replacement only after publication
application, unless it has since been evicted or replaced again. Before accepted publication, an
**interrupted PUT** leaves the old complete value or a miss, with private cleanup still charged.
Accepted publication is noncancellable and must settle.

A **lost PUT reply** is different: publication may already have succeeded. That's uncertainty at the
client, not evidence of failure at the server. Repeating PUT can replace a value. It isn't an
exactly-once operation.

An **unknown physical outcome** is uncertainty inside the server. A lost or unapplied outcome
retains its credit, fence, pins and storage obligations as applicable until recovery or proven
settlement. Neither a timeout nor a disappeared request authorizes release or a failed-operation
retry.

After **restart**, recovery checks store ownership and retained bytes, removes recognized private
files and may discard recognized excess values. Unknown files or I/O errors stop startup. This is
recovery of a disposable cache, not a power-loss durability promise.

The logical byte budget includes full reservations, envelopes, pinned old versions and garbage.
Entry slots are a separate bound. Neither is a physical disk quota or RSS limit. Bounded owner work
is not bounded OS latency. One stuck syscall occupies its worker and retains its resources. Other
keys can progress with spare workers and capacity. If all workers stall, no deadline can cancel
their physical work.

Assertions and fatal invariant errors protect internal ownership, arithmetic and transition
contradictions after validation. They must remain effective in release builds where essential. The
current executable's invariant-failure domain is the entire server process. Unexpected Core/state
errors and owner panics abort without unwinding file-bearing owner locals. Worker panics unwind only
inside the executor to report Unknown and retire the worker. The owner then aborts rather than
inventing failed I/O or continuing with uncertain metadata. Queued, executing and returned jobs keep
the store leased until retirement or process termination. Ordinary I/O errors remain handled
outcomes. Recoverable driver failure stops admission and drains known work before joining returning
workers. Restart always goes through store recovery.

### What still needs proof

The standalone API and installed service qualify with a small reproducible byte-storage consumer,
without waiting for an application producer. Server/service qualification establishes capacity,
access, complete bytes and lifecycle behavior. Each application separately establishes
applicability, useful reuse and fallback for its own profile. Artifact API qualification cannot
claim build support by preserving compatibility alone. See the
[test boundary map](TESTING.md#test-boundaries) and
[release requirements](#installed-service-qualification).

### Useful at capacity

A cache that only works while empty isn't the goal. These are V1 requirements, with unfinished
pieces identified in the [implementation status](#implementation-and-qualification-status).

**Useful work gets a turn.** Eligible reads, already-reserved uploads, settlement and cleanup must
receive bounded owner turns. A conflict on one key must not itself serialize every key. Progress
still requires the necessary workers and other execution resources to be available.

**Admission can make room without taking over.** An attempt must be able to reclaim several eligible
values through bounded turns and bounded total work. Competing admissions cannot steal its claimed
capacity. It may still reject or expire after evictions. This is neither a rollback transaction nor
a promise to find every possible packing.

**Pressure is explainable.** Admission must distinguish byte capacity, entry/identity capacity,
reader pins, cleanup obligations, same-key conflicts and execution capacity. It reports the binding
cause without exposing keys or payloads. Logical charges aren't physical disk usage, and owned pools
aren't RSS. Filesystem, allocator, stack, dependency, proxy, kernel and page-cache costs need
separate accounting.

**A full data path leaves room for an operator.** While the owner can run, protected operator work
must have reserved admission, response storage and turn time independent of data slots and disk
credits. A blocked diagnostic consumer must not block the owner. If the owner is wedged, an external
probe can report that fact, not make it run.

**Cleanup catches up when the environment recovers.** Once new arrivals and injected faults stop,
all obligations must eventually settle under fair scheduling, returning I/O, delivered/applied
outcomes, retiring readers and eventually successful cleanup. Permanent I/O or unlink failure keeps
its ownership and charges. Elapsed time isn't evidence of reclamation.

Safety must hold even when progress assumptions fail. Qualification must also show useful reuse and
admission on representative churn, not only compliance with resource equations. Engine's key-local
fences isolate namespace conflicts through physical outcome application. They do not reserve workers
or global storage capacity for unrelated work.

## Implementation and qualification status

Engine alone applies metadata and settlement. Serving supports loopback TCP or protected Unix
sockets. Implementation is not installed-service or useful-capacity qualification.

| Area              | Implemented                                                                                                 | Remaining qualification                                                                              |
| ----------------- | ----------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| Storage lifecycle | Private uploads, complete publication, verified reads, pinned replacement and bounded multi-victim eviction | Installed/client route and capacity beyond the tested envelope                                       |
| Disk execution    | Bounded workers and returns, pending HTTP phases, off-owner close, passive cleanup and returning-I/O drain  | Installed shutdown/lifecycle and operating resource budgets. Blocked syscalls remain noncancellable. |
| Protected access  | nginx TLS and reader/writer/operator roles, private data/operator sockets and bounded operator admission    | Installed assembly, proxy authentication/load budget and release-profile evidence                    |

The mechanisms below distinguish current behavior, adopted obligations and replaceable candidates.
[TESTING](TESTING.md) explains what each observation establishes. [README](../README.md) covers
running the current server.

## Upload publication

Writing a request body straight into the object's filename makes incomplete bytes available under
the same name as a complete result. If the writer disappears, the next GET can inherit the damage.
Storing bytes is easy. Knowing when they are safe to serve needs another step.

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

The boxes are storage states, not worker queues. Arrows show storage settlement order. The upper
path requires a complete body and successful publication. The lower path cancels before publication
starts. After that boundary, the publication owner must settle the physical outcome instead of
cancelling the upload.

### Publication lifecycle

A PUT brings a client key and declared length. Kuna computes a separate SHA-256 digest for the
stored body. Publication proceeds in three steps:

1. **Validate and reserve.** Check the path, framing and length before admission. Then reserve an
   upload record, a new entry and the full body charge, including its 48-byte envelope. No file
   exists at this point. Reserving first stops concurrent uploads from spending the same capacity.
2. **Create and write privately.** Engine prepares setup before the executor creates the
   generation-named private file. Setup returns any created descriptor, even after a partial
   placeholder-envelope failure. Between operations, the request owns the private descriptor and
   digest state. Each body job takes those resources and a fixed buffer until application returns
   them. Engine applies the actual successful prefix, including bytes written before a later error.
   `written_bytes` counts acknowledged progress, not bytes merely received from the socket.
3. **Seal, publish and apply.** Once the declared length is written, finish the digest and seal the
   entry. Publication writes the final envelope and renames the private file over the object's
   filename. Apply that physical result to Core before another read-open, publication or eviction
   proceeds. Only then report success. A later request must not see a new filename with old
   bookkeeping.

The upload's immutable intent is its validated key and declared length, followed by the sealed body
digest. Engine owns the mutable coordination records and the only mutable Core. Executors receive
copied entry identities and value facts, not metadata authority. The job and then its completion own
the descriptor through I/O and application. An operation credit lasts from preparation through
rollback or application, not merely until execution returns. Body jobs also hold a transfer buffer.
Publication needs no transfer buffer, but holds the namespace fence through application. The worker
closes publication's descriptor before returning its completion. Metadata application and HTTP
success therefore follow physical closure without another owner round trip.

Engine's [lifecycle](../crates/kuna-engine/src/lifecycle.rs) and
[private writes](../crates/kuna-engine/src/write.rs) own coordination. The
[file adapter](../crates/kuna-server/src/files.rs) executes I/O without deciding visibility or
releasing charges.

While the private entry exists, a second writer for its key gets 409. The previous complete value
stays readable until publication unless admission pressure has already evicted it. An interrupted
replacement can therefore leave the old value or a miss. It cannot leave a partial upload for GET.

### Cancellation and cleanup

Cancelling a receiving or ready upload releases its reservation and moves the full charge to
garbage. Its upload slot can be reused. Its private file and any issued I/O still have owners and
still need settlement. The request's lifetime isn't the lifetime of everything it started.

A late chunk carries the old upload generation and offset, so it cannot advance the replacement
request. A bounded collector retries private unlink without depending on the connection. Failed
unlink retains the entry and charge. Successful cleanup, including confirmed absence, permits
reaping. A closed descriptor alone is not evidence that the file is gone.

Publication preparation claims the fence, but rejected submission can still return the unissued job
for rollback. Accepted submission makes the upload noncancellable. `cancel_upload` then refuses
cancellation, even if the client has left.

For example, hold a replacement's rename completion before application. The filename may already
refer to the new value, while Core still names the old one. The production worker closes the private
descriptor before delivering that completion. Engine retains the credit, key-local fence and full
reservation, blocking read-open, eviction and new admission for that key. Eligible work on other
keys can proceed with spare resources. An already-open reader can still read the old file.

Applying known success makes the new value visible and transfers its charge to stored bytes. The old
value stays charged while pinned. Applying observed failure instead moves the replacement's full
charge to garbage. Cleanup becomes eligible only after pending work settles and descriptors close.
Failed unlink keeps the charge for retry. Only application of successful unlink, including confirmed
absence, permits reaping.

A lost completion or unknown rename outcome takes neither application path. Keep the credit, fence
and storage obligation until recovery or a proven settlement path resolves it. A missing HTTP reply
can leave the client uncertain even after the server has applied success. Neither kind of unknown
outcome is a failed publication to retry blindly. A timeout cannot undo filesystem work. The
[held-result and native checks](TESTING.md#test-boundaries) exercise these distinctions alongside
the [integrated worker histories](../crates/kuna-server/src/server/native_tests/workers.rs).

## Reads, replacement and eviction

A read pins a live entry and opens its file before a conflicting transition can proceed. If a
replacement is renamed over that filename, the descriptor still refers to the old file. New readers
open the replacement. The original reader finishes the version it opened.

Both versions can occupy storage at once. Consider replacing a 1 KiB value A with a 2 KiB value B
while a GET holds A. Each has a 48-byte envelope. Assuming enough capacity and no other operations,
the accounts look like this:

### Replacement with an active reader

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

### GET verification

Before sending HTTP 200, Kuna checks the envelope length and digest against metadata, then reads and
hashes the body. It seeks back to stream the same file in a second pass. That costs another read and
a hash pass. It also avoids retaining an object-sized verification buffer.

This assumes no external writers in the storage directory. Verification cannot prevent a new
hardware read error during the second pass. A transmission failure closes the connection, and the
client's artifact validation provides another check on what arrived.

Removing verification before 200 changes the integrity contract. It needs an explicit decision,
measurements and independent qualification. It isn't just a faster implementation of the same read.

### Admission and eviction

**Current implementation.**

Lookup scans the entry array. Before selecting an eviction victim, admission rejects a
body-plus-envelope charge larger than the total configured logical byte budget. Eviction cannot make
that upload fit even in an empty store, so it must not discard useful values. This check is not a
general side-effect-free rejection promise: other pressure attempts may evict before failing.

Engine owns the initial admission decision. A new request waits behind an existing pressure owner so
it cannot spend reclaimed capacity. Otherwise Engine tries the full reservation. Only byte or entry
pressure can lead to reclamation. Before Engine claims the pressure owner, Core checks the key,
object bound, empty-store fit and currently available upload/request identities. Callers that do not
allow eviction can still request a reservation directly.

A single-victim retry can reject a larger artifact even when several eligible values would make
room. Engine instead owns one resumable pressure admission. The intent retains the key, full body
length, a nonwrapping admission identity and remaining scan budget. It allocates no additional pool.
Already-reserved uploads, reads and settlement remain eligible.

Eviction starts with the oldest live publication. Rotating through reusable slots could put a newly
published value directly in the path of eviction while older values remained. Core instead links the
live entries in publication order. Publication appends and retirement unlinks in constant work using
links in the existing entry pool. Replacement counts as a new publication. Reads do not change the
order, and recovery rebuilds it in recovery traversal order rather than persisting age on disk.

Each pressure admission starts at the head and walks the same order across connection turns. A turn
examines at most 16 live entries and selects at most one unlink. Pinned and namespace-fenced entries
consume a visit and are skipped for this attempt. Retirement between turns advances the cursor if it
removes the next entry, so a reused slot cannot redirect the scan. An attempt stops at the end of
the order or after `entries_max` visits. The owner applies the selected unlink before another turn
and reserves the full upload as soon as it fits. Private-file creation and body work begin only
after that reservation. Operation pressure consumes no scan budget. While a byte deficit remains, a
constant-work budget check avoids repeating Core's linear admission scans. Entry and identity checks
still have their existing pool-scan costs when enough bytes are available.

An admission keeps the request's original ten-second deadline. Cancellation rolls back an unissued
victim and releases its intent. An issued unlink instead retains its credit, key-local fence and
pressure owner until its result is applied, even after cancellation. A physical unlink alone does
not make capacity available. Known failure ends the attempt without spending another victim and
retains that value's charge. An unknown outcome retains every pending obligation until recovery or
proven settlement.

This is not a rollback transaction or a promise to find every packing. Pins, unavailable identities,
namespace conflicts, scan exhaustion and the request deadline can still reject an upload after
successful evictions.

Serializing new admissions is the smaller capacity owner than multiple pending claims with separate
arbitration. The cost is global admission backpressure while a pressure attempt owns reclamation. A
stuck unlink can delay new admissions even when other workers are available. Reads, existing uploads
and settlement do not share that gate. Parallel pressure owners would need evidence that this
tradeoff limits useful service, plus explicit capacity claims and bounds of their own.

The [sustained capacity trial](testing/measurements.md#sustained-trial-result) checks that the scan
retains recent values under both byte and entry pressure. Its result does not extend to larger
caches.

**Proposed mechanisms.**

Publication order does not promise LRU or hot-set retention. A startup-sized capped-bucket index is
a candidate response to linear lookup cost, not a requirement to invent a container. It would need
exact full-key comparisons, explicit collision rejection, a claimed pending record before
destructive eviction, accounted recovery overflow and measured costs. Compare retention using actual
object sizes, pins, replacement and build outcomes. Select one mechanism against the capacity
requirements; do not add a policy framework merely to retain experiments.

## Coordination and resource ownership

Core decides visibility and logical charges using entry, upload and reader pools allocated at
startup. Its transitions don't allocate, call the OS, read a clock or generate randomness. The
adapter supplies external facts, and one owner applies transitions in order.

That owner makes physical outcomes and metadata updates easier to order, but also concentrates
metadata work. If it saturates a CPU while disk and network sit idle, the design needs another look.
A work bound limits cost per operation. It doesn't establish sufficient throughput.

### Confidence disciplines in Rust

Rust can prevent two owners from moving the same file. It cannot prove unlink succeeded, a
completion was applied or a reader got the right version. Kuna draws on
[TigerStyle](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md)
and TigerBeetle's
[simulation design](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
for bounded work, explicit invariants and independent fault histories, not its storage architecture.

Engine's jobs, completions, pinned reads and obligation-bearing result wrappers carry targeted
`#[must_use]` warnings. They catch accidental direct discard, including after successful unwrap or
`?`, but are not linear types or proof of eventual settlement. Bindings, explicit drop and
unannotated wrappers can bypass them. Dropping an owner cannot apply metadata or release its Engine
credit, fence or pin. The operation's caller contract and independent settlement observations remain
authoritative.

Resource arithmetic and conversions are checked. Release overflow checks stay enabled, generations
never wrap, and fixed-width external identities/byte quantities convert to indices with checks.
Saturating diagnostics cannot invalidate an ordering or snapshot-identity claim.

Owned steady-state storage is preallocated. Scans, queues, captures and retries have explicit bounds
and continuations. An allocation exception names its owner, maximum and purpose. This is not a claim
that dependencies, the allocator or the OS never allocate.

Essential cheap guards remain active at the operation owning the fact, including in release builds.
Whole-state ownership audits belong in tests, not every serving turn. Invalid input, exhaustion,
stale notifications and known I/O failures remain handled operating conditions. Internal ownership
contradictions follow the [process-fatal policy](#observable-results-and-failure-domains).

#### Invariant enforcement boundaries

The current enforcement is local to the transition that owns the fact. A handled rejection leaves
ownership intact. An internal contradiction follows the process-fatal policy, not a capacity error.

| Boundary                            | Current production enforcement                                                                                                                                                                                                      | Independent evidence and limit                                                                                                                                                          |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Charge transfer                     | Core validates upload/entry phase and identity before publication, cancellation or reap. Release overflow checks catch arithmetic failure. Engine excludes pending entry work before cleanup.                                       | The model derives reservation, live, retired and garbage charges independently. Balanced totals do not prove the right owner, and Core cannot prove unlink.                             |
| Slot reuse                          | Private generation-bearing identities are revalidated. Exhausted generations retire rather than wrap. `Core::end_read` also asserts the active reader still names its entry incarnation.                                            | Stale/reuse units and histories compare the replacement's value and progress, not just rejection counts.                                                                                |
| Operation phase and resource return | Noncloneable jobs/completions carry resources. `finished` validates identity, phase, kind and progress. Rollback/application validate Preparing or the exact awaiting outcome before restoring buffers and releasing the operation. | Held-result histories check exact owners. Types do not prevent an internal caller from releasing a credit early.                                                                        |
| Namespace fences                    | Pending open, publication, eviction and private-close records retain their entry. Same-key preparation checks those records. Rollback or applied known outcomes release them.                                                       | Model expectations distinguish physical namespace from applied visibility. Literal values and native descriptors check what was actually opened.                                        |
| Reader pins                         | Read payloads retain the reader identity. Close preparation excludes pending read/close work. `apply_close` validates the completion, ends the pin, then releases its credit.                                                       | Native close histories observe the descriptor closed while the pin and retired charge still remain. A delivered HTTP body proves neither.                                               |
| Physical cleanup                    | Cleanup preparation validates garbage identity and no pending entry work. Only applied successful unlink/confirmed absence calls `reaped`. Server close debt prevents cleanup before descriptor retirement.                         | Failed-unlink and passive-cleanup tests observe real files. Known failure returns the credit but retains the charge. Unknown outcomes retain both applicable obligations and exclusion. |
| Fatal containment                   | The owner aborts on contradictory state or Unknown without unwinding file-bearing locals. Worker panic is contained only to report Unknown and retire that worker. Jobs/results retain the store lease.                             | Isolated fatal-process, lock-retention and drain tests establish these paths. A caught panic in a unit test does not establish process containment.                                     |

Private `prepare_operation` asserts that the selected slot is Free and its generation is not
exhausted before claiming it. `release_operation` asserts the exact generation and a Preparing or
AwaitingApplication phase before release. Write/read rollback and application restore their buffers
through one guarded return owner, which asserts that the saved destination is empty. These
constant-work guards stay active in optimized builds. They protect existing caller preconditions,
not a demonstrated defect in those callers.

The guards catch a caller violating that contract before it silently overwrites another owner. They
cannot establish that a valid-phase release was semantically timely. Independent pin, fence, value
and settlement observations still own that proof. Ordinary validation and known I/O failures remain
results. Whole-pool serving audits are not required.

[Test boundaries](TESTING.md#test-boundaries) and the
[simulation contract](testing/simulation.md#simulation-contract) define independent expectations,
fault assumptions and healthy settlement after faults stop. Balanced totals alone cannot establish
the right value or owner. Kuna uses safe Rust with the
[allocator-measurement exception](../STYLE.md#unsafe-code). Style owns code-expression rules.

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

Serving and simulation share Engine jobs, completions and settlement for uploads, reads and
eviction. The HTTP driver owns bounded continuations, not another coordinator. Production always
uses the native disk executor, including descriptor closure. Test-controlled execution queues the
same Started/Completed events through production completion routing without metadata or request
authority.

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

All disk work shares one job/completion envelope and credit phase machine. Operation-specific
payloads own files, buffers, hash state and physical outcomes. Upload preparation returns concrete
setup, publication or cleanup jobs. A setup job exposes only creation, a publication job owns its
sealed private file, and cleanup carries only the entry identity without a file type. Executors no
longer select among three methods on an all-purpose upload payload or assert its kind at execution.
Publication returns a distinct payload whose descriptor may be closed before delivery, so the
unissued publication job never needs an optional file. Setup still returns any partly initialized
file on known failure.

These payloads and their concrete application/rollback methods cost additional API names and enum
arms at the heterogeneous executor queue. They do not add a credit pool, allocation or phase
machine. Copied coordination records retain their discriminant for namespace fencing, settlement and
inspection. Types constrain the operation available to a job, not the truth of a receipt or I/O
outcome. Generation, phase, exact-outcome and progress checks remain in the shared Engine lifecycle.
Known partial/error outcomes return resources with actual progress. Rejected submission returns the
unissued job for retry or rollback. Engine applies each outcome once, including work whose request
is obsolete. Copied receipts identify work without carrying its resources or settlement authority.
Core remains independent of filesystem and runtime types, with thread-specific requirements at the
worker boundary.

These cross-crate Rust interfaces are private implementation contracts, not a supported SDK. The
external interfaces are HTTP, configuration, diagnostics and installation behavior. Tests must work
without wider visibility or mutable pool exposure.

### Namespace fences

Engine fences each key using its existing pending open, publication or eviction operation. There is
no separate fence table. One metadata owner still applies global byte and slot accounting. Namespace
work on other keys can proceed when its execution resources and global capacity are available.
Same-key work stays ordered from preparation through physical-result application.

A GET encountering a key-local namespace conflict waits in its existing server connection slot
before claiming a read pin or operation credit. Worker completion and the bounded poll turn retry
preparation without another client request. This also handles concurrent sccache startup probes of
the same key. The original absolute request deadline still applies, and disconnect retires an
unprepared waiter without releasing another request's work. Operation, buffer or reader exhaustion
still produces read-unavailable responses. Waiting does not relax Engine's fences or prove physical
settlement from elapsed time.

For example, prepare a replacement for key A, then hold its successful rename result. The filename
already names new A, while Core still names old A. A new read-open or publication for A returns
Busy, and eviction skips A. With a spare credit and sufficient capacity, B can admit an upload,
prepare its publication, rename B and apply its result before A's result is applied. Existing A
descriptors still name old A. Applying A's success updates visibility and charges before its
conflict owner disappears. Neither B's progress nor a balanced byte total can establish which A each
descriptor names.

A pending namespace operation retains a generation-checked entry whose immutable key supplies the
conflict identity. Its existing work record is the bounded conflict owner. There are at most
operations_max active conflicts, with `0 < operations_max <= 16`. Startup operation storage remains
`operations_max * size_of::<Operation>()`. Fencing adds no allocation, key copy or separately sized
pool. Conflict checks scan at most operations_max records. Eviction advances Core's existing cursor
one slot at a time, inspecting at most `min(scan_max, entries_max)` slots and checking each
candidate against those records. A fenced victim consumes scan budget but no new credit. Selection
cannot claim the same key twice. If no eligible victim is found, an encountered fenced candidate
returns Busy. With no candidate, including when all values are pinned, it returns None.

Scanning existing operation records avoids a second key map's capacity and release obligations. The
fence must span metadata application, not just physical rename, or a new open could combine the new
filename with old metadata:

```text
acquire ─→ namespace I/O ─→ result ready ─→ apply to Core ─→ release
   │                                                            │
   └──────────────────────── fence held ────────────────────────┘
```

_Figure 2. A known outcome reaches metadata application and release. An unknown or lost outcome
keeps the fence held._

Private chunks and already-open readers don't need that fence. They can progress while it is held if
resources allow. Only same-key namespace work and new upload admission wait. An ambiguous or lost
outcome retains its operation, entry, fence and credit, and cannot be retried as an observed
failure. It does not fence unrelated keys or make occupied execution resources available.

Engine claims publication's fence during preparation. Rejected submission returns the job, and
rollback releases its unissued fence. Acceptance moves the upload to noncancellable Publishing.
Read-open claims the same fence when it pins metadata and releases it only when the adapter applies
the open result, including failure. Eviction claims it at victim selection and releases it after
successful metadata application or observed unlink failure. Unknown outcomes keep the fence held.
Cancelling an issued open retains its pin and fence until open-result application. Application
releases the open credit/fence but returns the pin and any descriptor for close preparation. If a
descriptor was opened, only close application releases its pin. Failed eviction unlink retains the
visible value and charge. Successful but unapplied unlink retains its charge and fence.

### Operation credits and buffers

Taking a job out of the queue doesn't return its operation credit. The job still exists, and its
completion may later wait for the coordinator. For Q credits, every operation must remain in the
account:

```text
available + retired + preparing + queued + executing + awaiting_application = Q
```

Buffers have a separate bound because not every operation needs one. Queue occupancy alone misses
both running jobs and unapplied completions. The current profile uses these counts, which still need
capacity qualification:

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
a completion returns neither. Setup success carries the initialized descriptor. Known failure
retains any descriptor created before initialization failed. Application cancels failed setup and
retains its full cleanup charge. Failed unlink retains that charge for retry, while successful
unlink releases it only at application.

An entry cannot be reaped while any write for it remains pending, including an unapplied or missing
outcome. Before releasing its charge, the adapter must close the returned descriptor and observe
unlink.

Verification moves the descriptor, hash state and one fixed buffer into each bounded job. Engine
permits streaming only after the complete body matches the pinned digest, including an empty body.
Streaming uses the same descriptor, then copies the returned chunk into connection-owned output at
application. Partial reads retain actual progress even on error. EOF or failure after HTTP 200
closes the stream rather than completing it successfully. An error response can retain a failed
read's file and pin until connection close.

Cancelling pending read work suppresses delivery, not settlement. `apply_read` always returns its
descriptor and pin without closing on the owner. Serving and modeled execution retire idle reads
through `prepare_close` and `apply_close`. A close job drops the descriptor on a worker. Only
application of that close releases the pin, including a retired version replaced while closure was
pending. An unissued open has no descriptor, so rollback releases its pin immediately. Close
preparation also releases a descriptor-free failed read's pin without claiming a credit or issuing
physical work. Private close jobs retain their entry and same-key fence until application,
preventing cleanup or reuse before closure. Read closure needs no namespace fence because its pin
already retains the version. Operation/buffer pressure produces bounded rejection or deferred work,
not an invariant failure.

### HTTP continuations and passive maintenance

A connection waiting on disk owns an operation identity, cancellation identity and diagnostic
progress, not a borrowed worker buffer. Operation-specific pending-request variants tie cancellation
ownership to the diagnostic phase. Publication keeps its progress and any rollback authority in the
driver's pending record. Inspection resolves publication progress by operation identity, and
completion uses that same progress for the response. The driver retains at most one continuation per
Engine credit. Completion routing finds that identity among the fixed connection slots. A
disconnected or reused slot cannot receive an old result. The owner still applies that result and
retires returned resources. Upload setup, writes, verification, streaming and admission after
eviction all resume through explicit phases. A short socket write retains the connection output copy
unchanged.

An unissued queue rejection keeps the exact Preparing job in its bounded continuation for another
nonblocking offer. If the request disconnects while publication is still unissued, the driver rolls
that job back and cancels its Ready upload. Only accepted publication is noncancellable. Operation
or buffer pressure defers accepted work. A read that cannot claim its initial pin/credit
returns 503. Pressure admission resumes on the next connection turn after each unlink result is
applied, rather than selecting another victim recursively while draining completions. An unissued
pressure victim rolls back on disconnect. An issued victim retains its pressure owner until
settlement. Descriptor-close debt gets first opportunity at returned credits. While an unprepared
private close exists, admission, publication and private cleanup defer so they cannot release its
physical charge. At most 32 retired descriptor owners can wait. No request or completion allocates
another retirement record.

Maintenance scans at most 16 entry slots per opportunity, twice per poll-loop turn. A sweep has
`ceil(entries_max / 16)` opportunities and retains its cursor between them. Poll does not pay the
100-ms idle delay between chunks of an active sweep. After a full sweep it waits up to 100 ms before
starting another, so failed unlinks cannot create an unbounded retry loop. With available credits, a
lone garbage entry receives a submission opportunity within that idle interval plus one finite
sweep, independently of HTTP arrivals. Physical removal also requires returning I/O and successful
unlink or confirmed absence. Credit pressure may defer a candidate to the next sweep. This is a
work/scheduling bound, not a hard filesystem latency guarantee. The native executable lane observes
passive removal at 256 and 16,384 entries with no inspection requests during the wait.

### Native executor protocol

The native executor in `crates/kuna-server/src/executor.rs` implements the production submission and
return protocol. Its concrete job/completion variants execute Engine operations and the file
adapter. Setup, publication and cleanup each have a distinct variant carrying the corresponding
Engine payload. Completion routing applies that concrete outcome without recovering its execution
kind from a shared upload payload. There is no second metadata owner, boxed per-job callback or
public executor SDK.

Standard-library `sync_channel` supplies bounded owned transport and disconnection without a custom
queue. Kuna still owns return reservations, notification order, wakeup and settlement. A shared
receiver holds its mutex only for dequeue, never I/O, so a free worker can take queued work even if
another worker is stuck.

Startup takes an already validated Engine with no pending work, readers or uploads. It checks
`0 < queue_max <= operations_max`, `0 < workers_max <= operations_max`, and a requested per-worker
stack between 64 KiB and 8 MiB. The initial profile requests Q=8 credits, T=8 transfer buffers, a
queue of 8, four workers and 2 MiB per worker stack. Queue storage is
`queue_max * size_of::<Issued>()`, and return storage is `2 * Q * size_of::<Event>()`, plus channel
bookkeeping, shared references, up to 16 join handles and thread/runtime storage. These pools are
allocated at startup. Standard-library allocations can abort on OOM. The worker-handle vector uses
fallible reservation before any thread starts. OS stack rounding, guard pages and runtime costs are
additional, not an RSS claim or an exact physical stack quota.

The owner offers jobs with `try_send`, never a capacity-blocking send. Acceptance reserves two
return records before enqueue: one Started and one Completed or Unknown. The executor rejects a full
input queue or insufficient return capacity with the exact unissued job. Engine can retry or roll it
back. Receiving a return record releases transport capacity only. It does not release the Engine
credit, buffer, pin, fence or storage charge. At most `2 * Q` return reservations exist, including
records not produced yet. Workers use `try_send` on the return channel. A full return channel
despite this reservation is a fatal protocol contradiction, not ordinary backpressure.

Workers share one receiver mutex and hold it only for dequeue. Each worker enqueues Started before
executing and enqueues its owned result afterward. The owner applies those notifications in order,
but the filesystem effect can happen before either notification is applied. Queued/Executing
inspection describes owner-applied facts, not instantaneous worker activity. Publication preparation
already holds its key-local fence, and Engine's exclusive submit borrow prevents another metadata
transition before accepted publication becomes noncancellable. No start-acknowledgment round trip is
required before physical execution.

A nonblocking Unix socket pair supplies pollable wake hints. A full wake socket means hints have
coalesced, not that an outcome was lost. The owner drains hints before its final return-queue check
before polling, checks returns again after a wake, and uses a finite poll timeout for missing hints.
Clearing a hint after the final queue check requires another queue check. A broken wake stops
admission, but known outcomes can still be drained and applied. Neither readable wake bytes nor
elapsed time establishes completion.

| Boundary                   | Returned fact and remaining owner                                                                                                    |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Submission rejected        | Same unissued job. No filesystem effect. Engine retains Preparing until retry/rollback.                                              |
| Accepted/dequeued          | Started precedes the terminal record. Engine credit and key-local ownership remain held.                                             |
| Known partial/error result | Completed returns resources and actual progress. The owner applies the ordinary Engine outcome.                                      |
| Known result held          | Returned descriptors retain an `Arc<Files>` store lease. Notification alone settles nothing.                                         |
| Worker panic               | Unwinding is contained only to report Unknown and retire the worker. Admission stops. No failed-I/O completion or retry is invented. |
| Owner/return disconnect    | Worker-owned returns close on the worker when delivery fails. Every undelivered operation remains unresolved in Engine.              |
| Input closed               | Already accepted jobs drain while calls return. Only drained returns and finished threads permit joining.                            |

Each queued job and returned completion retains the locked Files owner. Returned field order closes
descriptors before releasing its store lease. A caller extracting a completion also takes that lease
and must retain it until descriptors close or move to another owner retaining the store. Executor
Drop closes input without joining workers. Channel destruction can still drop payloads on the
destroying thread, so this is not an off-owner-close guarantee. Dropping join handles detaches
threads, not their filesystem owners. Those owners keep the lock until retirement. Drop is not a
successful drain, settlement or recovery operation.

### Worker shutdown

A local standard-library `DropGuard` beside the worker loop sends its exit wake before the worker's
queues are dropped. It replaces a one-purpose destructor type while preserving cleanup order. If
unwinding escapes the job boundary, the guard first marks worker failure. A caught job panic instead
reports Unknown and retires normally from the loop. Neither exit path settles Engine obligations,
and the guard does not run on process abort.

On a recoverable poll/listener failure, the driver stops accepting sockets, cancels request owners,
drains and applies known outcomes, closes returned descriptors, schedules garbage cleanup and then
stops input and joins finished workers. This assumes issued filesystem calls return, unlink failures
stop and cleanup receives fair scheduling. No elapsed deadline is a successful drain. A stalled call
or permanent unlink failure leaves the process draining with its store locked. Signals still end the
process rather than initiating this drain. Safe Rust and `join` cannot cancel a stuck syscall.

Reserved returns prevent a full submission queue from deadlocking drain. Ordinary descriptor closure
stays on workers and precedes pin release. The store lock remains held until every filesystem owner
retires or the process ends. A kill request or owner unwind alone does not prove retirement. Fatal
owner paths abort instead of unwinding file-bearing locals onto the metadata thread.

### Keys and operation identities

`Key::Object(ObjectKey)` holds exactly 64 validated lowercase hex bytes. `Key::Probe` is a separate
case. A stored-byte `Digest` holds a 32-byte SHA-256 value. Neither certifies that an artifact is
applicable or correct.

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

## Storage ownership and recovery

Kuna opens an explicitly supplied local directory with an ownership marker and exclusive lock. First
use needs a successful enumeration proving the directory empty. Later opens reject symlink
following, including a symlink in the final directory component. A filename resembling an upload
doesn't make an unknown file Kuna's to delete.

### Owned files

A complete object's filename is its validated lowercase hexadecimal key. The probe uses `probe` and
the ownership marker uses `.kuna`. Private files use `.upload-{slot}-{generation}`, with a canonical
u32 slot and nonzero u64 generation. Neither component has leading zeros.

Each object begins with a 48-byte envelope: eight magic/version bytes (`KUNA0001`), a little-endian
body length and a 32-byte body digest. `ObjectKey` prevents unchecked names from reaching storage. A
name such as `.upload-notes` doesn't match the private-file grammar and gives no authority to remove
it.

### Startup recovery

**Current implementation:** recovery verifies retained bodies eagerly.

Recovery inspects at most `2 * entries_max + uploads_max + 3` directory records. It removes
recognized private files, verifies complete ones and rebuilds metadata through Core's
admission/publication transitions. A bad envelope or digest turns the value into a miss. Recognized
values beyond capacity can be discarded. Unknown names, enumeration errors and I/O errors stop
startup.

[`rustix::fs::Dir`](https://docs.rs/rustix/latest/rustix/fs/struct.Dir.html) reports enumeration
errors as results, so a failed read cannot look like the end of the directory. Startup recovery may
allocate within the record bound.

**Proposed mechanism:** bounded structural recovery could validate ownership, names, file type,
envelopes and lengths, rebuild all charges, and defer body hashes until GET. Verification before 200
would remain. This changes readiness to safe service with validation on access, not a completed
scrub. Unread corrupt bodies may consume capacity until read or eviction.

This proposal depends on generation-specific corruption retirement, which is not current runtime
behavior. Proven-corrupt A must become unservable without deleting B if B replaced it during
verification; its charge remains until physical owners settle. A transient I/O failure is not proof
of corrupt bytes. Recovery must account for every recognized file it retains, including index
capacity or collision overflow; discard recognized excess under the cache-loss policy or refuse
startup. Unknown ownership never authorizes deletion. Retain eager recovery unless the alternative
meets these requirements and shows a worthwhile readiness benefit.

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

## HTTP protocol and resource limits

Kuna preserves sccache 0.18.0's request profile, not general WebDAV. Its object route stores opaque
bytes and is also the selected first artifact-trial transport described in the
[client contract](#artifact-and-client-contract). [httparse](https://docs.rs/httparse/) parses the
HTTP syntax. Kuna then validates paths, framing and admission. Object paths have the form
`/rust-ci/v1/a/b/c/KEY`, repeating the first three lowercase-hex key digits as fanout. The startup
probe is `/rust-ci/v1/.sccache_check`.

Paths must match their exact ASCII spelling. Kuna doesn't decode aliases into filesystem names, and
rejects traversal and encoded aliases. GET and PUT address objects. PROPFIND requires exactly one
`Depth: 0` and reports collection type and `getlastmodified`. Recognized collections already exist,
so MKCOL returns 405 without creating directories. Every response closes its connection.

Request heads require strict CRLF framing. Any supplied Content-Length must be numeric and unique.
Duplicate lengths, transfer encoding, nonidentity content encoding, expectations and unsupported
discovery depth are rejected. A parsed request still has no permission to open files or claim
capacity until validation and admission allow it.

### Response encoding

[`server/response.rs`](../crates/kuna-server/src/server/response.rs) owns response declarations and
bounded head encoding. It supplies CRLF after each line and the final blank line for both buffered
and streamed responses. Indentation in the
[collection XML](../crates/kuna-server/src/server/response/collection.xml) is part of the body and
counts toward Content-Length. Collection and inspection bodies remain borrowed until encoded into
the connection buffer. Running out of output space is an error, never partial success.

### Startup options

The server accepts:

```text
kuna STORAGE_DIRECTORY (PORT | --unix-socket ABSOLUTE_PATH) [DISK_BYTES_MAX]
     [--disk-bytes-max N] [--entries-max N] [--core-pool-bytes-max N]
     [--operator-socket ABSOLUTE_PATH]
```

Startup validates the arguments before allocating pools, recovering storage or binding a listener:

- Named options may follow the directory and data endpoint in any order.
- `--operator-socket` requires Unix data mode and a distinct absolute socket path.
- Repeated options and mixing named with positional byte limits are errors.
- Counts must be nonzero u32 values with representable allocation layouts.
- Storage must fit at least one 48-byte envelope. The Core-pool ceiling must be positive.

These limits take effect at startup. Lowering them can discard recognized excess values or exceed
the recovery-record bound. Shrinking a store is not a lossless migration.

### Current request and capacity limits

| Resource                                 |                                                Current limit |
| ---------------------------------------- | -----------------------------------------------------------: |
| Data connections / uploads / reads       |                                                 16 / 16 / 16 |
| Protected operator connections           |                                                            2 |
| Operator absolute lifetime               |                                                     1,000 ms |
| Operator input / output per connection   |                                         8,192 / 17,408 bytes |
| Entries                                  |                                 `--entries-max`, default 256 |
| Head bytes / fields per connection       |                                                  8,192 / 128 |
| Transfer buffer per connection           |                                                 65,536 bytes |
| Object body                              |                                             67,108,864 bytes |
| Collection request body                  |                                                  1,024 bytes |
| Absolute request lifetime                |                     10,000 ms, not renewed by trickled input |
| Logical object bytes                     | `--disk-bytes-max` or legacy positional value, default 1 GiB |
| Core pool payloads                       |                      `--core-pool-bytes-max`, default 64 MiB |
| Disk workers / submission queue capacity |                                                        4 / 8 |
| Inspection entries / transfers per page  |                                      At most 16 of each kind |

[Eight shared operation credits](#operation-credits-and-buffers) bound preparing, queued, executing
and unapplied work together. The queue capacity is not eight additional jobs alongside the four
workers.

Exhausted pools, conflicts, oversized input, disconnects and disk-full are operating conditions.
They produce an observable failure or follow the documented cache-loss policy. Unexpected metadata
or state failures propagate to the driver and stop serving. They must not be disguised as ordinary
capacity responses.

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

### Current memory accounting

The worker-driven server keeps three Core pools and two buffers per connection. Engine additionally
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
- **Loop progress:** each connection turn transfers at most 64 KiB. Pending work returns control to
  polling. A held result retains its credit and resources until application.
- **Pressure admission:** Engine retains one inline intent with its key, body length, admission
  identity, scan budget, pending-operation identity and cancellation flag. It adds no heap pool.
- **Driver storage:** at most 16 pending continuations and 32 descriptor-retirement records are
  inline in Server. The latter cover the 16 connection owners plus at most 16 operation returns.
  Submission and return transport, four requested 2-MiB stacks and runtime costs are additional. The
  pinned standard library lazily allocates one cached channel-wait context per worker. The
  executable allocation check allows up to four calls and 256 requested bytes for those contexts,
  not per-operation allocation.

### Worker memory qualification model

Count every simultaneous owner, including the implemented worker and operator paths. Add to the pool
payloads above:

```text
M_owned = M_heap_pools + inline driver/connection records
        + submission/return transport + operator buffers + W * configured_stack_bytes
```

Count embedded fields once and include any future index/policy storage. Sixteen 64-KiB connection
outputs cost 1 MiB, eight operation buffers another 512 KiB, and the operator lane 50 KiB of
buffers. Four requested 2-MiB worker stacks, channel/runtime overhead and OS stack rounding are
additional. An applied read can release its operation buffer while unsent output remains
connection-owned. Removing that copy would require another owner until socket completion or close.

These owned-storage equations are not RSS bounds. Host size, cache size, entry count and worker,
credit and buffer counts still need workload qualification, not just representable allocations.

The proposed v0.1 profile uses two x86-64 CPUs, 2 GiB RAM, local ext4 SSD storage, 256 entry slots
and 1 GiB of logical storage, with the existing 64-MiB Core-pool ceiling and fixed worker budgets.
nginx 1.26.3 supplies TLS and cost-12 bcrypt authentication over private data/operator Unix sockets.
Four simultaneous consumer operations are the selected service load, not a reduction of the server's
sixteen connection slots. Provision at least 1 GiB of free physical space and 1,000 free inodes
beyond the populated cache. All writers remain trusted across the whole cache.

The [sustained trial](testing/measurements.md#sustained-trial-result) met these bounds on the tested
VM. They are not measured host minimums or installed-route qualification. The former
32-GiB/65,536-entry candidate is not selected.

The Rust allocation meter totals allocation calls and requested bytes over time, including library
and runtime startup and recovery. It doesn't measure live heap, allocator bookkeeping, libc, stacks,
kernel buffers or filesystem cache. Observe those separately with process CPU, RSS and high-water
memory. A larger entry limit isn't evidence that the server scales to it.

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

### Inspection schema

The versions describe distinct parts of the response:

- Aggregate and Engine operation/credit records use version 4. Core's nested schema remains
  version 1.
- `namespace_owners` has 16 entries corresponding to operation slots. Each non-null publication,
  read-open, eviction or private-close owner identifies an operation, not a reader or entry slot.
  Other work and unused slots are null. Keys remain redacted.
- Operation records include a nullable reader identity and lifecycle kind. Read jobs retain their
  originating read/request identities after cancellation. Eviction and cleanup have no request,
  upload or reader identity. Body writes have a null lifecycle kind.
- Retired operation records are separate from available credits. Body writes, verification and
  streaming each hold a fixed transfer buffer.
- Pool identities retain the spelling `{slot, generation}`. Operation identities remain separate
  from request and pool identities.
- Available credits exclude work that is preparing, queued, executing or awaiting application.
- `pressure_admission` reports the single admission identity, body length, remaining victim-scan
  slots, pending unlink and cancellation flag. Null means no pressure owner. It reports no key or
  payload, and is separate from physical operation credits.

These records describe applied state, not executor scheduling at the instant of the request. HTTP
captures can observe pending jobs while workers run or hold results. Close jobs use kind `close`.
`file_io_queue_depth` counts owner-applied queued operations, not an instantaneous receiver length.
An incompatible schema change requires a new version and consumer handling.

### Paging and observation costs

Use `?slot=N` to advance the entry page. Each page is a separate observation. If event positions
differ, discard the combined view. Event position orders work within the process. It isn't a durable
log. Admission counters likewise count attempts, including a failed attempt followed by eviction and
retry, not unique offered requests. An upload whose charge exceeds the total byte budget records one
`Capacity` rejection and no retry. Skipping futile eviction also avoids a second rejected attempt.
Its HTTP response is 507. The separate object-size limit returns 413.

Capture takes immutable Core access and caller-owned fixed buffers. Exhausting a buffer cannot
produce partial success. Tests compare authoritative state before and after capture to check that it
remains unchanged. Observation still costs CPU and scheduler time. The optional protected operator
listener owns separate connection and buffer capacity. Legacy captures on the data listener still
consume data slots. Measure observation cost separately from cache traffic.

### Captures and replay bookmarks

A capture records what was observed. A replay bookmark records what is needed to rerun a history:
compiler/source, configuration, initial state, seed, scheduler version and event prefix. A seed
alone won't reproduce a history across source changes. Restoring an execution would also require
RNG, filesystem, pending-I/O and scheduler state.

Production HTTP offers no fault injection, mutation control or rollback. Human and agent tools
remain outside the runtime.

### Driving, observing and judging

Drivers supply work and legal external outcomes through production Engine. Inspection reports
immutable applied state. Independent expectations judge values, generations, charges and lifetimes.
Native observers establish actual bytes, descriptors and process retirement. Sharing configuration
or transport is fine, sharing production answers is not. [Testing](TESTING.md#test-boundaries)
assigns these boundaries.

[Development](DEVELOPMENT.md#contributor-tooling) describes the external tooling and the obligations
that a replacement must preserve.

### Simulation coverage

Simulation runs production Engine/Core transitions against a simpler, independent model of values
and resources. The oracle must expose ownership defects even when production assertions don't fire.
The [simulation contract](testing/simulation.md#simulation-contract) defines the independent
observations and fixed-history requirements. The [test boundary map](TESTING.md#test-boundaries)
connects contracts to their observations.

Modeled execution lets tests hold physical outcomes before metadata application, but cannot supply
kernel behavior or qualify real worker scheduling and delivery. If native defects repeatedly escape
it, revisit the model's boundary instead of adding seeds indefinitely.

## Protected cache and operator access

Protected remote access uses one unprivileged Kuna process behind
[nginx](https://nginx.org/en/docs/), with owned local ext4 storage on SSD. The selected platform is
Debian 13 Linux x86-64. nginx handles TLS and Basic authentication, with separate reader/writer and
operator listeners. The profile is `config/protected.nginx.conf`; access qualification remains a
separate requirement from source implementation or installed-service support.

Trust every writer. Write access applies to the whole cache, so a writer can replace another
writer's entry or supply an intact but inapplicable artifact, including an incorrect compiler
result. A body checksum cannot detect that mistake.

```text
                                                                Kuna
                                                      ┌───────────────────────┐
client ──TLS/auth──→ nginx ──protected unix socket──→ │     cache routes      │
                                                      ├───────────────────────┤
operator ── separate protected access ──────────────→ │ inspection/readiness  │
                                                      └───────────────────────┘
```

_Figure 3. Selected access paths. Separate authenticated TLS and backend Unix listeners carry
inspection without borrowing data connection slots or operation credits. Both backend lanes use the
same metadata owner. nginx still shares its process and CPU between both TLS listeners._

nginx supplies
[hashed Basic credentials](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html) and
[Unix upstreams with per-I/O timeouts](https://nginx.org/en/docs/http/ngx_http_proxy_module.html).
It is a separate executable, not a Rust dependency or authentication framework in Kuna. The
[transport choices](#proxy-transport-choices) explain the selected connection and timeout policy.

### Proxy and operator routes

Read-only credentials allow GET and PROPFIND but deny PUT and MKCOL. A method-selected password file
contains only trusted writers for other methods, so a reader's mutation receives 401. Writer MKCOL
still receives Kuna's 405: authorization does not add directory creation. There is no anonymous
fallback. TLS protects credentials and payloads. Authorization, Proxy-Authorization and
Accept-Encoding are removed before forwarding. Credentials stay out of source, argv, logs,
diagnostics and captures. Unserved or encoded targets are refused before authentication and never
reach Kuna.

The protected profile uses distinct private data and operator Unix sockets, with no backend TCP
listener. The operator socket admits only inspection GETs/pages. Its separate admission cannot be
obtained by reserving slots after parsing on a shared listener, where incomplete data headers could
already exhaust classification capacity. Operator requests have their own header/response state,
which cannot hold upload reservations, pinned readers or pending disk jobs. They share protocol
parsing, response encoding and socket helpers with data requests, not resource-bearing phases.
Omitting the operator socket keeps legacy single-listener behavior without independent operator
capacity.

Store ownership, private modes, trusted socket parents and group-restricted 0660 sockets prevent
local bypass. End users must not join the proxy group. Kuna never replaces existing socket entries
or automatically removes stale endpoints. The
[setup guide](protected-access.md#prepare-storage-and-sockets) specifies the enforced checks and
provisioning layout. Loopback mode retains its trusted-local-account contract.

The public proxy allows cache routes explicitly and denies malformed or encoded aliases, inspection
and readiness. Operators get a separate protected boundary. sccache 0.18.0 skips its write probe
with `SCCACHE_WEBDAV_RW_MODE=READ_ONLY`, so read-only clients need no probe-write exception. See its
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup code](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).

### Proxy transport choices

The [configuration guide](protected-access.md) owns account files, certificates, socket
provisioning, startup and credential rotation. The selected nginx profile runs unprivileged in the
foreground, without a master/worker supervisor or hot reload.

A bounded Linux comparison selected nginx over Caddy 2.11.7 and Ferron 2.8.1. nginx's two-second
upstream read timeout closed stalled TCP and Unix response bodies. The other tested configurations
left Unix bodies open until the independent five-second observation cutoff, not a proxy timeout.
Caddy's
[transport implementation](https://github.com/caddyserver/caddy/blob/v2.11.7/modules/caddyhttp/reverseproxy/httptransport.go#L361-L370)
wraps TCP connections, not Unix streams, for upstream read/write timeouts. This finding applies to
the tested versions and configurations.

Requests/responses stream over HTTP/1.1 without whole-body proxy buffers, upstream keepalive or
retries. Transfer-Encoding is explicitly rejected because nginx can otherwise de-chunk an already
received body and synthesize Content-Length. Length framing remains Kuna's contract.

Downstream connections close explicitly, including authentication refusals. Short idle reuse caused
released sccache to fail a parent PROPFIND before artifact PUT. Closure removes that reuse window at
the cost of a TLS handshake per request, not by retrying or extending waits.

The profile sets one second to connect, two seconds between upstream reads/writes, two seconds for
client headers, ten seconds between client body reads and twelve seconds between downstream writes.
These are transport/inactivity waits, not whole-operation bounds or settlement proof. Header storage
uses a 1-KiB initial buffer and two 4-KiB large buffers. Normal access/request logging is disabled
and nginx diagnostics are critical-only to avoid retaining URLs or credentials.

### Readiness

A live process isn't necessarily ready. Listeners open only after argument validation, store
recovery and worker startup. Before that, connection failure or timeout means unavailable, not
healthy. Once serving, `readiness` classifies applied facts with this precedence:

| Value       | Observable meaning                                                                       |
| ----------- | ---------------------------------------------------------------------------------------- |
| `draining`  | Data admission has stopped. The owner is settling work or joining workers.               |
| `degraded`  | Descriptor-close debt is waiting for execution capacity. Pins and charges remain owed.   |
| `saturated` | All data slots, operation credits or transfer buffers are occupied.                      |
| `ready`     | Recovery finished, data admission is open and none of those resource conditions applies. |

`ready` is admission eligibility, not a promise that every artifact, key or syscall will succeed.
Individual namespace fences, reader pins and garbage entries remain visible at their existing
Engine/Core owners. `io_failure_count` and `last_io_failure` are historical observations, not a
current health probe. No duration threshold guesses whether an in-flight syscall is stuck. A known
unknown physical outcome follows the existing fatal policy, never a successful ready response.

[Operator admission](../crates/kuna-server/src/server/operator.rs) owns two slots, each with an
8-KiB input and 17-KiB output, totalling 50 KiB of heap buffers plus inline records and kernel
costs. Each poll turn grants one accept and one nonblocking operation per occupied operator slot
before ordinary bounded data work. Parsing/capture use existing header/page bounds, no Engine
credit, file-close job or mutable worker observation. Drain continues servicing inspection while
settling work and joining workers. Peer failure closes only its slot without request logging.
Terminal drain logging follows drain so a blocked sink cannot strand runnable drain inspection.

An operator request has a one-second absolute lifetime from backend acceptance, checked on each
turn. Trickled headers and blocked output do not renew it. Expiry releases only the operator socket
and buffers, never physical data obligations. If both operator slots are occupied, newcomers are
closed rather than borrowing data capacity or growing a queue in userspace. The kernel backlog is
not an additional admitted request pool.

Progress assumes a scheduled, runnable metadata owner. OS starvation, blocked startup logging,
process failure, a wedged owner and nginx's shared authentication/CPU capacity can prevent service.
The [native checks](TESTING.md#test-boundaries) and
[protected checks](testing/service-qualification.md#transport-and-roles) use finite fixture
allowances, not production latency or cancellation guarantees. External probes need a whole-request
deadline that reports timeout or unavailability when the owner or proxy cannot respond.

The [operator guide](protected-access.md#diagnose-pressure) shows bounded authenticated captures and
how to distinguish pin pressure, cleanup debt and execution exhaustion. HTTP 200 means a complete
inspection, not necessarily readiness. The version-4 `readiness`, `data_admission_open`,
`close_debt` and `operator` fields supplement existing ownership records. There is no separate
`/_ready` endpoint or diagnostic schema.

## Client reuse and outage limits

### Three evidence responsibilities

**Correctness** asks whether the exact installed route upholds publication, ownership, resource,
access and progress guarantees under its fault assumptions. Those are release requirements. A
simulator alone can't qualify the assembled service.

**Workflow feasibility** asks whether actual runners get useful reuse without exceeding the
whole-build outage allowance. A correct backend can still be a poor fit for a client that keeps
waiting on it.

**Comparison** asks whether Kuna produces better outcomes than an acceptable incumbent under matched
constraints. That matters when recommending it, not when deciding whether the engineering is worth
doing. Effect sizes, workloads and cost tradeoffs belong in a named experiment. A tie limits the
preference claim without reversing the project direction. The whole-build allowance below is a
separate operating commitment, not a threshold to relax until a comparison passes.

### Workflow feasibility decision

sccache profile and capacity qualification is paused pending a credible upstream approach to
aggregate whole-build backend-failure cost. Independent server, artifact-client and protected-access
work can continue. The five-second whole-build allowance, no-companion policy and selected sccache
0.18.0 profile pin are unchanged. This pause does not gate an artifact-only support profile.

A Linux/ext4 Myran pilot with Rust 1.96.1 and sccache 0.18.0 achieved 108 of 108 eligible compiler
hits per variant at matching worker paths, but showed no full-CI speedup at 256 entries and 1 GiB.
Independent worker-local output controls backed that result. This source-bound loopback finding
establishes neither larger useful capacity, arbitrary-path reuse nor an installed route.

The
[per-lookup timeout finding](testing/client-qualification.md#why-per-lookup-timeouts-are-insufficient)
also exceeded the whole-build allowance on successive clean builds. More capacity cannot fix renewed
backend-failure waits. Reopening requires a credible aggregate bound that preserves healthy reuse,
recovery and unknown PUT outcomes, followed by workflow and released-client qualification.

### Worker-local artifact references

Compare cached artifacts with each worker's own uncached reference, not byte equality across
workers. sccache hashes the working directory and relevant Cargo path inputs, so identical source at
different roots need not reuse keys. Kuna does not rewrite them. The
[client reference](testing/client-qualification.md#worker-root-reuse) owns the pinned workload,
artifact controls and cross-root limits.

### Client companion boundary

A normal build uses sccache directly, with no Kuna companion. Python fixtures and `xtask` are
external development tools. A required relay would change deployment and failure responsibilities
and needs an explicit product decision. Fault relays remain fixtures, not supported build routes.

### Whole-build outage allowance

For a release claiming sccache support, the selected outage allowance is still five seconds of
additional whole-build cost against each trial's matched uncached reference. Count startup, cache
attempts, retries, local compilation and client retirement. A renewable per-request timeout can't
establish that bound. Server and proxy deadlines do not bound repeated client waits or attempts to
reach an unavailable backend.

Direct sccache has not met this allowance. Relay-assisted experiments don't resolve the gap.
Supported client configuration or upstream behavior still needs qualification. Changing the target
requires an explicit operating-policy decision and requalification of the affected behavior.

### Timeouts and server settlement

A disconnect or client deadline doesn't cancel server publication, release its charges or prove that
a PUT failed. When a publication reply is lost, the outcome remains unknown to the client, even if
an independent observer confirms the complete stored value. Server settlement obligations don't
change.

Cleanup can finish only if issued OS calls return. A timeout cannot retire a permanently blocked
syscall.

### Installed-service qualification

Useful capacity, proxy settings and the installed two-host route all still need qualification.
Measurements may justify different settings, with explicit reasons, while preserving publication,
ownership and access rules. Those rules must survive installation, readiness, restart, upgrade and
safe removal. Cache-data retention needs an explicit policy too.

An experimental Linux x86-64 0.1.0 release needs correctness, protected-access and
resource-lifecycle evidence for its claimed profile. That includes worker failure and shutdown and
the assembled installed API/operator journey. The standalone profile uses the existing bounded
object route and a reproducible consumer with independently specified bytes, no sibling product and
a five-second absolute budget per optional GET or PUT, with no retries. Miss, rejection, incomplete
body, invalid value or unavailability returns control to the consumer. An uncertain optional PUT
must not invalidate an already available result. Authoritative inputs stay outside the cache.
Application identity, applicability, avoided work and bounded fallback remain separate integration
qualification. Standalone qualification need not qualify sccache, but preserving the compatibility
route alone cannot justify a build-support claim. A production release follows use of the
experimental release. Comparisons inform that work, but beating every other cache is not a release
condition.
