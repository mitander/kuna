# Design

<a id="visibility-and-physical-ownership"></a>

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

Follow a value through [publication](#upload-and-publication),
[reading and replacement](#reads-replacement-and-eviction), then
[coordination](#metadata-and-disk-work) and [recovery](#storage-and-recovery). The
[client boundary](#artifact-and-client-contract) explains what the bytes mean to Kuna. The
[implementation status](#implementation-and-qualification-status) separates working paths from
unfinished design.

<a id="decision-status"></a>

## Direction and tradeoffs

V1 keeps Rust, ordinary local files and one metadata owner. Core's deterministic transitions and
Engine's production coordinator run under simulation, with independent expectations for values and
resource lifetimes. The sccache route stays available as an experimental client, without making the
storage engine depend on compiler formats.

Complete publication, full replacement reservations, pinned-reader accounting and verification
before HTTP 200 are implemented under the assumptions below. Production disk work uses bounded
workers with pending HTTP continuations. A protected installed service is not implemented. Source
and native observations do not qualify an installed assembly.

Some mechanisms are deliberately still candidates: CLOCK, a capped-bucket index, resumable
reclamation and recovery without eagerly hashing every body. Host size, useful capacity, entry
counts and worker/buffer budgets need workload evidence too. Better builds, lower cost or simpler
operation than another cache remain claims to measure, not consequences of using Rust.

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

The client knows the exact inputs and recipe that make work reusable. It owns the artifact's schema,
provenance, current permissions, derivation and refresh policy. It also decides how long to spend on
the cache before falling back. Kuna validates the key, framing and body bounds, publishes complete
bytes, and accounts for the resources needed to store and serve them.

A valid checksum can protect the wrong result perfectly. The client still has to check that an
artifact belongs to the requested inputs and is permitted for this use. Original source evidence,
current instructions, graph/index semantics and authoritative annotations stay outside Kuna. A warm
hit grants no new permission to disclose source material.

Clients must remain correct if every cached value disappears. Kuna is not the sole home for a
source, durable record or annotation.

### First artifact-client transport and isolation

The first artifact-client trial will use the existing `/rust-ci/v1/a/b/c/KEY` object route, with
fanout matching the first three key characters. No artifact client is qualified yet. The path is a
compatibility spelling, not a compiler-format parser. An artifact client needs only GET with no body
and PUT with one numeric Content-Length, under the existing
[framing and resource limits](#protocol-and-resource-budget). A complete GET has status 200 and the
declared body length. PUT success is 201 after publication application. Every connection closes. Do
not infer HEAD, DELETE, conditional writes, list operations or general WebDAV compatibility. The
sccache probe and collection methods remain compatibility behavior, not artifact requirements.

A stable neutral route is the alternative. It adds parser, compatibility and qualification work
without changing storage ownership. Defer it until a real client demonstrates a requirement the
existing route cannot meet. No new engine, namespace or client SDK is selected for this trial.

Use a dedicated loopback instance and owned store for each client trial. Mixed-client shared-store
interference is excluded from the first support profile, not qualified isolation. Shared entry and
byte pools permit eviction and resource interference even when keys never collide. Clients should
hash an unambiguous, versioned, domain-separated identity into the required key spelling to avoid
accidental overlap. That convention supplies no authorization, provenance or per-client quota. All
local processes that can reach the listener must be trusted. The planned
[protected service](#transport-and-access) still trusts every writer across its cache.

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

Consider a tool that derives an expensive skim from a source document. The proposed Minnas
integration is one example, not an implemented client or a storage-engine dependency. Another real
producer can exercise the same boundary. Kuna doesn't need to know what a skim is.

```text
exact source identity + versioned recipe/settings → domain-separated key → GET Kuna
  200 + complete body → client validates versioned artifact envelope and applicability
    applicable + currently permitted → use derived artifact, retain original evidence references
  miss/rejected/inapplicable/unavailable → derive from authoritative source or report client failure
    valid derived artifact → optional bounded PUT, independent of returning the usable result
```

For example, a source-local skim's client envelope must identify its schema, exact source version,
recipe and relevant model/settings, plus the derived bytes and their evidence references. It is
inside Kuna's opaque body and distinct from Kuna's 48-byte storage envelope. A question-dependent
artifact also needs the query, scope and relevant corpus identity. The producer must define the
canonical identity encoding and validate it against current source and permissions on every hit.
Several model outputs may be valid for one recipe. The client owns selection and refresh, not a
claim of deterministic generation.

```text
cache returns intact bytes for an old recipe → client rejects applicability → derive current result
optional PUT completes, reply is lost → keep the already-derived result, mark publication unknown
later GET may find a complete value or miss → validate again, do not repeat a charged derivation
  merely to resolve the lost PUT reply
```

The client must bound the entire optional-cache path, including lookup, retries and publication, not
just renew a deadline for each request. It must define what happens when derivation itself fails or
source evidence is unavailable. Kuna does not call a provider, recover missing evidence, interpret
instructions or decide graph/index/annotation validity. Before recommending the separate service,
compare isolated Kuna with both no cache and competent app-owned storage. The
[client qualification requirements](TESTING.md#qualify-a-selected-artifact-client) define the
comparison and its evidence.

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

<a id="handoff-decisions-and-owners"></a>

### What still needs proof

The second client's producer owns the exact identity encoding, versioned envelope, applicability,
fallback and evidence references. Its workload needs to demonstrate useful validated reuse and
failure behavior. No particular application is a prerequisite for the storage engine.

Kuna's runtime and service maintainers own useful-capacity measurements, worker execution and
protected installation under the resource/access commitments below. Candidate capacity numbers
aren't supported settings. The sccache integration maintainer separately owns released-client,
aggregate whole-build outage and installed-route evidence. Its paused profile decision is unchanged.

The [support matrix](../README.md#current-support-and-limitations) distinguishes compatibility from
qualification. An artifact-only release need not wait for sccache feasibility, but must qualify its
own real client/profile and the applicable backend/service guarantees. A release claiming sccache
support must also meet the unchanged released-client, five-second whole-build outage and installed
build-route requirements. The [guarantee map](TESTING.md#artifact-contract-evidence) assigns proof
owners without introducing another test framework.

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

The current server runs bounded disk workers and binds loopback only. Engine alone applies metadata
and settlement. Implementation and qualification are separate: native thread/poll-loop observations
are not installed-service or useful-capacity qualification.

| Area               | Running today                                                                                 | Still to establish                                                          |
| ------------------ | --------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| Uploads            | Engine coordinates setup, body writes, publication and passive cleanup through workers.       | Released-client and installed qualification of the integrated source.       |
| Reads and eviction | Owned open, verification, streaming, closure and eviction retain pins and key-local ordering. | Kernel-induced failures and installed lifecycle qualification.              |
| Disk workers       | Bounded submission/returns, pending HTTP phases, off-owner close and returning-I/O drain.     | Sustained capacity, permanently stalled syscalls and installed shutdown.    |
| Protected service  | Loopback server, no authentication or installer.                                              | TLS/proxy permissions, protected operator access and the installed journey. |

The mechanisms below distinguish current behavior, adopted obligations and replaceable candidates.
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

The boxes are storage states, not worker queues. Arrows show storage settlement order. The upper
path requires a complete body and successful publication. The lower path cancels before publication
starts. After that boundary, the publication owner must settle the physical outcome instead of
cancelling the upload.

<a id="from-private-file-to-public-name"></a>

<a id="write-privately-then-publish-a-complete-result"></a>

### Publication lifecycle

A PUT brings a client key and a declared length. Although the key resembles a content hash, it
identifies client-chosen reusable work, not necessarily the stored bytes. Two complete uploads under
the same key can differ. Kuna records a separate SHA-256 body digest to check storage integrity.
That digest cannot tell whether the artifact belongs to the key.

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

Follow [`server.rs`](../crates/kuna-server/src/server.rs)'s `begin_upload`, `write_upload_chunk` and
`publish_upload` into Engine's [upload lifecycle](../crates/kuna-engine/src/lifecycle.rs) and
[private-write payload](../crates/kuna-engine/src/write.rs). The
[file adapter](../crates/kuna-server/src/files.rs) writes envelopes, renames and unlinks. It does
not decide visibility or release charges.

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

Controlled Engine histories can instead retain publication's descriptor in its completion. The
caller closes any returned descriptor after application and before requesting cleanup. These
histories observe physical execution, metadata application and descriptor closure separately.

A lost completion or unknown rename outcome takes neither application path. Keep the credit, fence
and storage obligation until recovery or a proven settlement path resolves it. A missing HTTP reply
can leave the client uncertain even after the server has applied success. Neither kind of unknown
outcome is a failed publication to retry blindly. A timeout cannot undo filesystem work. The
[held-result and native checks](TESTING.md#owned-upload-operations) exercise these distinctions
alongside the [integrated worker histories](TESTING.md#integrated-worker-driver).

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
client's artifact validation provides another check on what arrived.

Removing verification before 200 changes the integrity contract. It needs an explicit decision,
measurements and independent qualification. It isn't just a faster implementation of the same read.

<a id="admit-an-upload-under-storage-pressure"></a>

### Admission and eviction

**Current implementation.**

Lookup scans the entry array. Before selecting an eviction victim, admission rejects a
body-plus-envelope charge larger than the total configured logical byte budget. Eviction cannot make
that upload fit even in an empty store, so it must not discard useful values. Core owns this budget
calculation. The executable regression checks the 104-byte budget against a 105-byte charge,
retained bodies, unchanged ownership and private files.

A single-victim retry can reject a larger artifact even when several eligible values would make
room. Engine instead owns one resumable pressure admission. Before claiming it, Core checks the key,
object bound, empty-store fit and currently available upload/request identities. The intent retains
the key, full body length, a nonwrapping admission identity and remaining scan budget. It allocates
no additional pool. Other new admissions wait behind it so they cannot spend reclaimed capacity.
Already-reserved uploads, reads and settlement remain eligible.

Eviction rotates through Core's existing cursor to find an unpinned, unfenced live value. Each
connection turn examines at most 16 victim-scan slots and selects at most one unlink. A skipped slot
consumes budget too. Across all turns, one attempt examines at most entries_max slots. The owner
applies the selected unlink before another admission turn, and reserves the full upload as soon as
it fits. Private-file creation and body work begin only after that reservation. Operation pressure
consumes no scan budget. While a byte deficit remains, a constant-work budget check avoids repeating
Core's linear admission scans. Entry/identity checks still have their existing pool-scan costs when
enough bytes are available.

An admission keeps the request's original ten-second deadline. Cancellation rolls back an unissued
victim and releases its intent. An issued unlink instead retains its credit, key-local fence and
pressure owner until its result is applied, even after cancellation. A physical unlink alone does
not make capacity available. Known failure ends the attempt without spending another victim and
retains that value's charge. An unknown outcome retains every pending obligation until recovery or
proven settlement.

This is not a rollback transaction or a promise to find every packing. Pins, unavailable identities,
namespace conflicts, scan exhaustion and the request deadline can still reject an upload after
successful evictions. The pre-eviction check is not a general side-effect-free rejection promise.

Serializing new admissions is the smaller capacity owner than multiple pending claims with separate
arbitration. The cost is global admission backpressure while a pressure attempt owns reclamation. A
stuck unlink can delay new admissions even when other workers are available. Reads, existing uploads
and settlement do not share that gate. Parallel pressure owners would need evidence that this
tradeoff limits useful service, plus explicit capacity claims and bounds of their own.

A bounded scan is not necessarily a cheap scan. Measure useful admissions and retention at the
intended entry count, as well as work per request. Fast rejection isn't the goal. Sustained capacity
and the larger operating profile remain unqualified.

**Proposed mechanisms.**

CLOCK is an initial retention candidate, not an adopted eviction requirement. A startup-sized
capped-bucket index is a candidate response to linear lookup cost, not a requirement to invent a
container. It would need exact full-key comparisons, explicit collision rejection, a claimed pending
record before destructive eviction, accounted recovery overflow and measured costs. Compare
retention using actual object sizes, pins, replacement and build outcomes. Select one mechanism
against the capacity requirements; do not add a policy framework merely to retain experiments.

<a id="metadata-and-disk-work"></a>

<a id="coordinate-disk-work-through-one-metadata-owner"></a>

## Coordination and resource ownership

Core decides visibility and logical charges using entry, upload and reader pools allocated at
startup. Its transitions don't allocate, call the OS, read a clock or generate randomness. The
adapter supplies external facts, and one owner applies transitions in order.

That owner makes physical outcomes and metadata updates easier to order, but also concentrates
metadata work. If it saturates a CPU while disk and network sit idle, the design needs another look.
A work bound limits cost per operation. It doesn't establish sufficient throughput.

### Confidence disciplines in Rust

Rust can prevent two owners from moving the same file. It can't prove an unlink succeeded, that a
completion was applied, or that a reader got the right version. Kuna's bounded-work and simulation
disciplines draw on
[TigerStyle](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md)
and TigerBeetle's
[simulation design](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
to test those obligations. These are design commitments, with implementation limits called out where
they matter.

A lifecycle change starts with its invariant, fault assumptions and an independent observation that
could expose a violation. Balanced accounting alone can't detect the wrong value or owner. Modeled
effects must exercise production coordination against independently expected bytes, generations,
pins and charges, using both targeted histories and varied inputs. A healthy suffix checks whether
work settles after faults stop. Permanent faults still have to preserve safety.

Resource arithmetic and conversions are checked explicitly. Release overflow checks stay enabled,
generations never wrap, and external identities and byte quantities use fixed widths with checked
conversions to Rust slice indices. Saturating diagnostics cannot silently invalidate an ordering or
snapshot-identity claim.

Owned steady-state storage is preallocated. Scans, queues, captures and retries each have a bound,
with explicit continuations for longer work. An allocation exception needs a named owner, maximum
and purpose. Measured allocation and failure paths matter more than claiming the whole process, its
dependencies and the OS never allocate.

Jobs and completions carry owned resources across the executor boundary. A copied receipt doesn't
carry settlement authority. Dropped jobs, lost completions and implicit descriptor destruction still
need accounted outcomes. On an internal contradiction, serving stops instead of returning a miss or
success. A deadline, panic or disappeared request cannot resolve an unknown physical outcome.
Recovery or proven settlement must do that. Malformed input, pressure, disconnects, stale
notifications and filesystem errors remain ordinary handled results, not assertion failures.

Essential cheap guards stay active in release builds at the operation that owns the fact. For
example, the private-write executor asserts that a syscall cannot report more bytes than offered.
Setup asserts that success includes a descriptor. Engine checks the completion identity, phase and
outcome before application. These checks do not turn invalid HTTP, exhausted credits or known I/O
failure into assertion failures. Whole-state ownership and charge audits remain test work, not a
per-request serving requirement. The native lane separately exercises the release-configuration
fatal-process policy with surviving worker ownership.

The fault model precedes its generator. Define partial progress, delayed outcomes and legal
completion orders; distinguish environmental failure from an executor violating its own contract.
Challenge the checker with wrong-byte, wrong-generation, early-release and lost-completion negative
controls. Native worker/filesystem and installed-client observations remain necessary. More seeds
cannot repair a model that excludes the failing behavior.

Kuna uses safe Rust, with the small allocator-measurement exception described in
[STYLE](../STYLE.md#unsafe-code). Concrete state, bounded records and direct transitions make the
ownership visible. Maintained dependencies handle parsing, hashing and OS interfaces. The influence
is in the disciplines, not TigerBeetle's storage architecture. Kuna has no assertion-density or
function-length quotas and no zero-dependency rule. Direct I/O and consensus aren't selected. Local
code-expression rules remain in STYLE.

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

Production disk execution uses the native executor below. Serving and controlled simulation use the
same Engine jobs, completions and settlement for uploads, reads and eviction. The HTTP driver owns
bounded continuations, not a second coordinator. Descriptor closure also uses Engine credits. The
driver always has a disk executor. Test-only controlled execution queues the same Started/Completed
events as native workers, without Engine or request authority. Both use the driver's pending phases
and completion routing. Production has no absent-executor or inline-application mode. Production
routing, disconnect, closure and fatal-process histories run in the native lane.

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

Engine fences each key using its existing pending open, publication or eviction operation. There is
no separate fence table. One metadata owner still applies global byte and slot accounting. Namespace
work on other keys can proceed when its execution resources and global capacity are available.
Same-key work stays ordered from preparation through physical-result application.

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

A separate key map would duplicate the retained entry identity and add capacity, insertion and
release obligations. At this operation bound, scanning the existing records is the smaller owner.
This is not a new lookup index or eviction policy.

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
resources allow. Only same-key namespace work and new upload admission wait. An ambiguous or lost
outcome retains its operation, entry, fence and credit, and cannot be retried as an observed
failure. It does not fence unrelated keys or make occupied execution resources available.

Engine claims publication's fence during preparation. Rejected submission returns the job, and
rollback releases its unissued fence. Acceptance moves the upload to noncancellable Publishing.
Read-open claims the same fence when it pins metadata and releases it only when the adapter applies
the open result, including failure. Eviction claims it at victim selection and releases it after
successful metadata application or observed unlink failure. Unknown outcomes keep the fence held.
Read-open and eviction each own an operation credit that also identifies their key-local fence.
Cancelling an issued open retains its pin and fence until the open result is applied. Production
then releases the open credit and fence, but retains the pin and any returned descriptor for a
separate close job. Only application of physical closure releases that pin. Controlled Engine
histories using `apply_read` instead close cancelled resources inline during open-result
application. Rejected submission returns the job for rollback without issuing I/O. Failed unlink
retains the visible value and charge, while an unapplied successful unlink keeps its charge and
fence.

<a id="credits-and-buffers"></a>

<a id="budget-in-flight-operations-and-buffers"></a>

### Operation credits and buffers

The disk workers share a bounded queue. Its receiver mutex protects dequeue only, never I/O or a
Core transition. Separate round-robin queues could leave work behind a stuck worker while another
worker has nothing to do.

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

Cancelling pending read work suppresses delivery, not settlement. Production uses
`apply_read_retained` to recover its descriptor and pin without closing on the owner. A close job
then drops the descriptor on a worker. Only application of that close releases the pin, including a
retired version replaced while closure was pending. Idle reads take the same close route. Private
close jobs retain their entry and same-key fence until application, preventing cleanup or reuse
before closure. Read closure needs no namespace fence because its pin already retains the version.
Operation/buffer pressure produces bounded rejection or deferred work, not an invariant failure.

### HTTP continuations and passive maintenance

A connection waiting on disk owns an operation identity, cancellation identity and diagnostic
progress, not a borrowed worker buffer. The driver retains at most one continuation per Engine
credit. Completion routing finds that identity among the fixed connection slots. A disconnected or
reused slot cannot receive an old result. The owner still applies that result and retires returned
resources. Upload setup, writes, verification, streaming and admission after eviction all resume
through explicit phases. A short socket write retains the connection output copy unchanged.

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
adapter. There is no second metadata owner, boxed per-job callback or public executor SDK.

The selected implementation uses the standard library's fixed-buffer `sync_channel`, rather than
implementing another queue or adopting a queue dependency. The former synchronous callback needed no
queue, wakeup or thread lifecycle, but could not return to polling during filesystem work. The
bounded standard-library channel supplies owned message transport and disconnection. Kuna still owns
return reservations, start/result ordering, wakeup and settlement. A different channel would need
evidence that it removes one of those responsibilities or solves a measured problem.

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

<a id="drain-and-join-the-selected-workers"></a>

### Worker shutdown

On a recoverable poll/listener failure, the driver stops accepting sockets, cancels request owners,
drains and applies known outcomes, closes returned descriptors, schedules garbage cleanup and then
stops input and joins finished workers. This assumes issued filesystem calls return, unlink failures
stop and cleanup receives fair scheduling. No elapsed deadline is a successful drain. A stalled call
or permanent unlink failure leaves the process draining with its store locked. Signals still end the
process rather than initiating this drain. Safe Rust and `join` cannot cancel a stuck syscall.

Every accepted job needs reserved return capacity so an occupied submission queue cannot deadlock
the owner that must drain outcomes. Queue occupancy alone cannot establish this. Descriptor close
also belongs in the executor ownership analysis: cancellation or an error-path `File` drop must not
silently put blocking store work back on the owner. Closing precedes releasing the corresponding
pin. Keep the store lock until every worker filesystem owner retires or the whole process ends;
owner unwind or a supervisor's kill request alone does not prove retirement. The return-queue and
worker-failure protocol above and the driver's process-fatal policy preserve this lock obligation.
`File` destruction runs on workers during ordinary serving. Fatal owner paths abort instead of
unwinding file-bearing resources onto the metadata thread.

<a id="vocabulary"></a>

<a id="keys-identities-and-copies"></a>

<a id="distinguish-keys-handles-and-operations"></a>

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

[Eight shared operation credits](#credits-and-buffers) bound preparing, queued, executing and
unapplied work together. The queue capacity is not eight additional jobs alongside the four workers.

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

<a id="account-for-the-selected-worker-memory-costs"></a>

<a id="selected-worker-memory-costs"></a>

### Worker memory qualification model

**Design commitment:** count every simultaneous owner. **Qualification target:** the first worker
candidate retains the current bounded connection output copy and adds queues and worker stacks. With
C data connections, T operation buffers, Q credits and W workers, count:

```text
M_owned = Core pools + index/policy records
        + C * (connection records + header_bytes + output_bytes)
        + T * (buffer-slot records + transfer_bytes) + Q * operation records
        + submission/return storage + operator storage + W * configured_stack_bytes
```

Count embedded fields once. T/Q count preparing, queued, issued and completion-pending owners.
Sixteen 64 KiB connection outputs cost 1 MiB; eight operation buffers cost another 512 KiB.
Returning a read completion can free its operation buffer while unsent bytes remain in the
connection copy. Removing that copy is a separate proposal requiring explicit ownership until socket
completion or close. Host RAM, cache size, entry count and W/Q/T remain qualification targets, not
universal minimums or optimal constants. Operator admission has its own bounded budget. Worker
stacks and runtime overhead still need measurement.

One starting profile to qualify is a 2-vCPU, 2-GiB host with 32 GiB of logical cache on local ext4
SSD and 65,536 entry slots. These are candidate settings, not measured minimums, optimal values or
supported capacity. Select or revise them from actual runner reuse, object sizes and churn before
judging full-cache service.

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

- Aggregate and Engine operation/credit records use version 4. Core's nested schema remains
  version 1.
- `namespace_owners` replaces the single nullable `namespace` owner. Its 16 entries correspond to
  operation slots. Each non-null publication, read-open, eviction or private-close owner identifies
  an operation, not a reader or entry slot. Other work and unused slots are null. Keys remain
  redacted.
- Operation records include a nullable reader identity and lifecycle kind. Read jobs retain their
  originating read/request identities after cancellation. Eviction and cleanup have no request,
  upload or reader identity. Body writes have a null lifecycle kind.
- Retired operation records are separate from available credits. Body writes, verification and
  streaming each hold a fixed transfer buffer.
- Pool identities retain the spelling `{slot, generation}`. Operation identities remain separate
  from request and pool identities.
- Available credits exclude work that is preparing, queued, executing or awaiting application.
- The additive `pressure_admission` field reports the single admission identity, body length,
  remaining victim-scan slots, pending unlink and cancellation flag. Null means no pressure owner.
  It reports no key or payload, and is separate from physical operation credits.

These records describe applied state, not executor scheduling at the instant of the request. HTTP
captures can observe pending jobs while workers run or hold results. Close jobs use kind `close`.
`file_io_queue_depth` counts owner-applied queued operations, not an instantaneous receiver length.
An incompatible schema change requires a new version and consumer handling.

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
remains unchanged. Observation still costs CPU and scheduler time. The optional protected operator
listener owns separate connection and buffer capacity. Legacy captures on the data listener still
consume data slots. Measure observation cost separately from cache traffic.

<a id="distinguish-a-capture-from-a-replay-bookmark"></a>

### Captures and replay bookmarks

A capture records what was observed. A replay bookmark records what is needed to rerun a history:
compiler/source, configuration, initial state, seed, scheduler version and event prefix. A seed
alone won't reproduce a history across source changes. Restoring an execution would also require
RNG, filesystem, pending-I/O and scheduler state.

Production HTTP offers no fault injection, mutation control or rollback. Human and agent tools
remain outside the runtime.

### Driving, observing and judging

The test driver, observer and judge have different jobs. Production Engine coordinates legitimate
operations. Modeled execution supplies legal outcomes and virtual time. A native driver owns its
child process, store, sockets and deadlines. Neither driver gets arbitrary mutable Core access.

Inspection reports bounded immutable applied state. Native observations check actual bytes,
descriptors and process/listener/store retirement. A driver's success receipt alone isn't proof that
its resources retired.

Independent expectations judge whether values, generations, charges and lifetimes are correct. They
can share transport records or configuration, not the producer's acceptance predicate, serializer
assumptions or eviction choices. Otherwise a producer and checker can agree on the same mistake.

<a id="tooling-replacement-policy"></a>

[Development](DEVELOPMENT.md#contributor-tooling) describes the external tooling and the obligations
that a replacement must preserve.

<a id="check-the-simulator-at-its-real-boundary"></a>

### Simulation coverage

Simulation runs production Engine/Core transitions against a simpler, independent model of values
and resources. The oracle must expose ownership defects even when production assertions don't fire.
The [simulation contract](testing/simulation.md#simulation-contract) defines the independent
observations and fixed-history requirements. Its
[coverage inventory](TESTING.md#coverage-by-guarantee) lists the operation and fault histories.

Modeled execution lets tests hold physical outcomes before metadata application, but cannot supply
kernel behavior or qualify real worker scheduling and delivery. If native defects repeatedly escape
it, revisit the model's boundary instead of adding seeds indefinitely.

<a id="transport-and-access"></a>

<a id="protect-cache-and-operator-access"></a>

## Protected cache and operator access

<a id="selected-remote-access-boundary"></a>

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
It is a separate executable, not a Rust dependency or authentication framework in Kuna. A bounded
Linux comparison selected it over Caddy 2.11.7 and Ferron 2.8.1: its two-second upstream read
timeout closed stalled TCP and Unix response bodies, while the other tested configurations did not
close stalled Unix bodies before the independent five-second observation cutoff.

<a id="protect-the-proxy-and-operator-routes"></a>

### Proxy and operator routes

Read-only credentials allow GET and PROPFIND but deny PUT and MKCOL. A method-selected password file
contains only trusted writers for other methods, so a reader's mutation receives 401. Writer MKCOL
still receives Kuna's 405: authorization does not add directory creation. There is no anonymous
fallback. TLS protects credentials and payloads. Authorization, Proxy-Authorization and
Accept-Encoding are removed before forwarding. Credentials stay out of source, argv, logs,
diagnostics and captures. Unserved or encoded targets are refused before authentication and never
reach Kuna.

The protected profile starts Kuna with
`STORAGE_DIRECTORY --unix-socket DATA_PATH --operator-socket OPERATOR_PATH`, never an additional TCP
listener. Both socket paths must be absolute and distinct. The optional operator socket serves only
inspection GETs and bounded pages. It cannot admit cache operations. Omitting the option keeps the
legacy single-listener behavior, without independent operator admission. Storage must belong to the
effective user and deny all group/other access. Its opened descriptor is checked before a marker is
written. The socket parent must be a service-owned real directory, deny other access and group
write, and have trusted ancestors and ACLs. The socket is created without replacing an existing
entry, must inherit the provisioned directory group, and is set to 0660 before serving. A setgid
runtime directory lets the dedicated proxy group connect while the store remains private to Kuna. No
end user belongs to that group. Existing or stale endpoints are never automatically unlinked: first
prove the old process is retired, then remove only its endpoint. Loopback mode keeps its existing
trusted-local-account contract.

The public proxy allows cache routes explicitly and denies malformed or encoded aliases, inspection
and readiness. Operators get a separate protected boundary. sccache 0.18.0 skips its write probe
with `SCCACHE_WEBDAV_RW_MODE=READ_ONLY`, so read-only clients need no probe-write exception. See its
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md) and
[startup code](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L318).

### Configure the protected profile

The qualification input is Debian 13's nginx 1.26.3 security package. Record the exact package and
binary digest, and requalify affected behavior after updates. The profile runs one foreground,
unprivileged nginx process, without a master/worker supervisor or hot reload. Both TLS listeners
share that process. Distinct credentials are not independent CPU/admission capacity under load.

Provision a private nginx instance directory and a certificate/key valid for the selected hostname.
No certificate issuer, service installation or system trust change is implicit. Copy the template to
that directory as `nginx.conf`, replacing its literal placeholders. Do not replace nginx's
`$request_uri` or other runtime variables.

| Placeholder                                              | Meaning                                                                            |
| -------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| `CERTIFICATE`, `PRIVATE_KEY`                             | Absolute PEM certificate chain and private-key paths                               |
| `CACHE_BIND`, `CACHE_PORT`                               | Explicit cache listener address and port                                           |
| `OPERATOR_BIND`, `OPERATOR_PORT`                         | Separate operator address and port, normally loopback or private management access |
| `UPSTREAM_SOCKET`                                        | Absolute path to Kuna's protected data Unix socket                                 |
| `OPERATOR_SOCKET`                                        | Distinct absolute path to Kuna's protected operator Unix socket                    |
| `CACHE_ACCOUNTS`, `WRITER_ACCOUNTS`, `OPERATOR_ACCOUNTS` | Absolute paths to private hashed password files                                    |

For example, create password files inside the private instance directory using Apache `htpasswd`.
These commands prompt for passwords, never putting them in argv. Bcrypt cost 12 is the selected
profile input, not a demonstrated authentication throughput budget. Use unique high-entropy
passwords within bcrypt's 72-byte limit.

```sh
umask 077
htpasswd -cB -C 12 writers.htpasswd writer
cp writers.htpasswd cache.htpasswd
htpasswd -B -C 12 cache.htpasswd reader
htpasswd -cB -C 12 operators.htpasswd operator
```

The proxy identity owns these files and its TLS key. A typical provisioned layout has a 0700 store
owned by Kuna, a 2750 runtime directory owned by Kuna with the dedicated proxy group, and a 0700
nginx instance directory owned by the proxy identity. Ancestors must not let an outsider replace
these directories. ACLs must not grant additional bypass access. Provisioning and actual
cross-identity refusal are tested in an isolated environment, not inferred from mode-bit output.

Validate with `nginx -p /absolute/instance/ -c nginx.conf -t`, then run the same command without
`-t`. Keep it in the foreground. Start with loopback bindings. Exposing a public listener,
installing a service or granting local identities is a separate operator action. For credential
rotation, stop and reap this owned proxy, regenerate the affected files while preserving the writer
entry in both cache files, validate and restart. This interrupts clients. It neither rolls back
already-issued writes nor makes an ambiguous PUT safe to retry.

The profile streams HTTP/1.1 bodies, disables response/request buffering and upstream keepalive, and
disables retries for every method. It explicitly rejects Transfer-Encoding: nginx can otherwise
de-chunk an already-received short body and synthesize Content-Length even with buffering disabled.
Only length-framed uploads belong to Kuna's contract. The exact 64-MiB limit is exercised against an
independent upstream byte counter, including header-time refusal before any upstream connection.

Downstream HTTP keepalive is disabled too. nginx explicitly closes each cache/operator response,
including authentication refusals. With short idle reuse enabled, released sccache produced
`SendRequest: connection closed before message completed` during the parent PROPFIND, before issuing
the artifact PUT. Explicit closure removes that reuse window at the cost of a TLS handshake per
request. It does not add retries or extend any request wait.

Selected waits are one second to connect, two seconds between upstream reads/writes, two seconds for
client headers, ten seconds between client body reads and twelve seconds between downstream writes.
They are inactivity/transport waits, not whole-operation bounds or physical settlement proof. Header
storage is bounded by a 1-KiB initial buffer and two 4-KiB large-header buffers. Normal
request/access logging is disabled and nginx diagnostics are limited to critical failures rather
than retaining request URLs or credentials.

Operators can request `GET /_inspect` and `GET /_inspect?slot=N` through the separate TLS listener.
No cache routes or production fault controls are exposed there. Keep observation latency separate
from workload measurements. Read the additive `readiness`, `data_admission_open`, `close_debt` and
`operator` fields in the existing version-4 capture. HTTP 200 means a complete inspection, not
necessarily readiness. There is no `/_ready` exception or second diagnostic schema. Installed
service qualification is separate from source and loopback observations.

<a id="distinguish-readiness-from-process-existence"></a>

### Earlier Caddy transport experiment

The loopback candidate in `tests/kuna_tooling/caddy.Caddyfile` uses Caddy 2.11.7. It is an
experiment configuration, not an installer or a qualified remote-access profile. It keeps separate
reader/writer and operator listeners bound to loopback, authenticates before routing, checks the
original URI against the cache-route allowlist and removes Authorization before forwarding. The
backend remains reachable directly on loopback in this experiment. TLS and Unix-socket/storage
permissions still need assembled access qualification.

The candidate streams length-framed requests and responses without whole-body proxy buffers. It uses
HTTP/1.1 upstream, disables upstream compression and keepalive, strips Accept-Encoding, and sets
zero proxy retries for every method. A lost PUT reply must remain ambiguous even when its complete
value is already visible. Repeating it could replace a newer writer's value. Downstream keepalive
can serve more than one request, but each gets a fresh upstream connection because Kuna closes
responses. Chunked uploads are not converted into a new length-framed storage contract. They can
expose either the backend's 400 framing refusal or a proxy 502 when upstream transfer fails. Neither
outcome establishes publication. The tests independently check unchanged old bytes.

The initial transport settings are a one-second dial timeout, two-second upstream header/read/write
waits, ten-second downstream body-read and twelve-second response-write waits, an 8192-byte proxy
header limit and a 64-MiB body limit. These are experiment settings, not whole-operation guarantees.
Read/write waits can be renewed by progress. They neither reclaim Kuna's physical obligations nor
bound a build's repeated cache attempts.

Caddy 2.11.7 enforces upstream `read_timeout` and `write_timeout` only for TCP connections. Its
[HTTP transport](https://github.com/caddyserver/caddy/blob/v2.11.7/modules/caddyhttp/reverseproxy/httptransport.go#L361-L370)
wraps `*net.TCPConn`, not Unix streams. A matched TLS experiment with a stalled response body closed
the TCP upstream after two seconds but left the Unix upstream open until the observer's five-second
cutoff. These settings must not be described as Unix-socket inactivity bounds. The Unix/TLS access
candidate remains unqualified until this transport difference is resolved. The protected access
regressions retain the stalled-body closure requirement rather than accepting the observer's cutoff
as a proxy timeout.

The native experiment independently observes complete file bytes, interrupted-upload cleanup,
truncated delivery, absent versus stalled upstreams, role/route refusal, stripped credentials and
one upstream attempt after a lost reply. Its default-flush versus `flush_interval=-1` comparison
observes downstream-close propagation at the upstream socket for this pinned version. Both settings
close the tested upstream response. Keep the default: negative flushing has no demonstrated benefit
for this finite-artifact route. This is not proof of cancellation of a blocked filesystem call. Test
credentials are fresh and loopback-only, with bcrypt cost 4 to keep transport checks cheap. Their
cost is explicitly not deployment authentication/resource qualification.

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

`server/operator.rs` owns two slots with 8-KiB inputs and 17-KiB outputs, a total of 50 KiB of heap
buffers plus inline records and kernel socket costs. Each poll turn gives this lane one accept and
one nonblocking socket operation per occupied slot before data socket work. Parsing and capture are
bounded by the existing header and 16-record page limits. It uses no Engine credit, file descriptor
closure job or mutable worker observation. Data still receives its ordinary bounded turn. Drain
continues servicing this lane while awaiting settlement and worker joins. Ordinary operator peer
failures close only that slot, without request logging. Terminal drain logging occurs after drain,
so a blocked log sink cannot strand otherwise runnable drain inspection.

An operator request has a one-second absolute lifetime from backend acceptance, checked on each
turn. Trickled headers and blocked output do not renew it. Expiry releases only the operator socket
and buffers, never physical data obligations. If both operator slots are occupied, newcomers are
closed rather than borrowing data capacity or growing a queue in userspace. The kernel backlog is
not an additional admitted request pool. Dedicated upstream routing is necessary: reserving slots
after parsing a shared listener would still let incomplete data headers consume classification
capacity.

Progress assumes the metadata owner is scheduled and its bounded turns can execute. No hard
wall-clock service guarantee covers OS starvation, blocked logging during startup, process failure
or a permanently blocked owner. nginx's shared authentication/CPU capacity is a separate limit. The
native lane checks control completion within one second and the selected protected saturation
fixture within two seconds, including TLS and bcrypt cost 12. Those qualification bounds are not
cancellation guarantees or authentication-flood qualification. An external whole-request deadline
must report timeout or unavailability if the owner or proxy cannot respond.

#### Diagnose through protected inspection

Use a private credential file, a trusted CA and a whole-request deadline, for example:

```sh
curl --silent --show-error --fail --connect-timeout 1 --max-time 3 \
  --cacert /private/ca.pem --netrc-file /private/operator.netrc \
  https://127.0.0.1:9443/_inspect
```

The netrc file supplies the operator principal and password and must deny group/other access. A
nonzero exit is unavailable or refused, not a healthy empty capture. Keep the listener address and
CA appropriate for the provisioned service. Check the capture version, process and event positions
before combining pages. Each `?slot=N` request is a separate observation.

Start with `readiness`, then distinguish the resources rather than treating every 507 as disk full:

- **Pin pressure:** entry pages show retired entries with nonzero `reader_count`, and `core.readers`
  identifies their pins. Namespace/close operation owners can explain why a pin remains. Let readers
  finish or investigate slow consumers. A client disconnect alone does not prove physical closure.
- **Cleanup debt:** garbage entries remain charged in `stored_bytes`. A `cleanup` operation shows
  issued reclamation. An I/O failure and persistent garbage without useful progress warrants
  checking storage permissions, device space and filesystem health. Do not delete files behind a
  live owner.
- **Unavailable execution capacity:** `engine.available` is zero, with credits retained in
  preparing, queued, executing or unapplied work. Held returns can look like execution until their
  notifications reach the owner. Inspect ownership across captures, not instantaneous worker
  activity. Stop adding pressure and investigate the storage path. Increasing connections does not
  create credits.

Pages can establish the presence of a cause, not its absence across unobserved slots. A fence or pin
is not itself a failure. If the bounded probe times out, the truthful diagnosis is unavailable, not
proof of disk failure or permission to restart or remove storage.

<a id="provisional-operating-contract"></a>

<a id="the-first-operating-profile"></a>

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

<a id="workflow-feasibility-decision"></a>

### Workflow feasibility decision

sccache profile and capacity qualification is paused pending a credible upstream approach to
aggregate whole-build backend-failure cost. Independent server, artifact-client and protected-access
work can continue. The five-second whole-build allowance, no-companion policy and selected sccache
0.18.0 profile pin are unchanged. This pause does not gate an artifact-only support profile.

The matching-path Myran pilot reused 108 of 108 eligible compilations per variant, with exploratory
compilation-only savings of 42–45%. Full CI showed no speedup at 256 entries and 1 GiB. That pilot
established neither a useful larger capacity nor outage feasibility. The upstream timeout experiment
then added 8.35 seconds and 7.99 seconds on successive clean builds in the same daemon, already
exceeding the whole-build allowance before startup and final retirement costs. Increasing capacity
cannot fix repeated backend-failure waits. Neither 512 entries at 1 GiB nor a larger envelope is
qualified. See the [pilot's scope](testing/measurements.md#matching-path-myran-pilot) and the
[upstream timeout observations](testing/client-qualification.md#investigate-configurable-upstream-timeouts).

Reopen profile and capacity work only for a credible upstream path that bounds aggregate failure
cost while preserving healthy reuse, later recovery and unknown PUT outcomes. That path must still
pass workflow feasibility and released-client qualification. A proposed mechanism, a faster healthy
build or a single bounded lookup is not enough.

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

For a release claiming sccache support, the selected outage allowance is still five seconds of
additional whole-build cost against each trial's matched uncached reference. Count startup, cache
attempts, retries, local compilation and client retirement. A renewable per-request timeout can't
establish that bound. Neither server nor Caddy deadlines bound repeated client waits or attempts to
reach an unavailable backend.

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
resource-lifecycle evidence for its claimed profile. That includes worker failure and shutdown and
the assembled installed client/operator journey. An artifact-only profile must qualify its selected
real producer's identity, applicability and whole-operation fallback policy. It need not qualify
sccache, but preserving the compatibility route alone cannot justify a build-support claim. A
production release follows use of the experimental release. Comparisons inform that work, but
beating every other cache is not a release condition.
