# Testing

The simulator can check who owns a file after cancellation. It can't establish what the filesystem
actually did. A native test can observe that file, but it can't show whether a real build saved work
or waited too long on a broken backend. Kuna tests those boundaries separately.

Use the table below to choose checks. Run commands from the repository root after
[setup](DEVELOPMENT.md#setup).

<a id="ordinary-completion-and-targeted-lanes"></a>

## Required checks for a change

| Change                                                               | Required checks                                                                                                                                                    |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Ordinary code or documentation                                       | `cargo xtask ci`                                                                                                                                                   |
| Mutation selection or command                                        | `ci` and `cargo xtask mutants`                                                                                                                                     |
| File/socket work or cross-cutting runtime behavior                   | `cargo xtask ci` and `cargo xtask native`                                                                                                                          |
| Client procedures, benchmark workloads or exact-artifact behavior    | `ci`, `native` and the applicable Linux qualification or experiment run                                                                                            |
| Retained-evidence verifier, its offline tests and documentation only | `ci` and the changed verifier against matching completed results. See [verifier-only changes](testing/evidence.md#verifier-only-changes).                          |
| Recovery, publication, access control or hostile-input handling      | The applicable checks above, plus independent read-only review                                                                                                     |
| An existing binary or installed package                              | [Test that artifact](#exact-artifact-checks) without rebuilding it. Run the applicable Linux checks and use an authorized disposable environment for installation. |

A required check or review that hasn't completed leaves the work incomplete. During development, use
a focused check that can expose the defect, then finish with the required checks above. Check that a
test filter actually ran tests.

Release support needs more than green development checks: the claimed client/service profile must
meet its correctness, access, lifecycle and workflow requirements. A comparative benchmark is a
separate question, not a release gate. [Design](DESIGN.md#three-evidence-responsibilities) explains
the distinction.

sccache profile and capacity qualification is [paused](DESIGN.md#workflow-feasibility-decision)
until a credible upstream path can bound aggregate whole-build outage cost. Artifact-only profiles
can qualify independently without weakening build-support requirements. The commands below remain
maintained procedures, not evidence that the pause has been resolved.

## Runs, suites and CI lanes

The Linux tooling uses three distinct terms:

- A **suite** is a named workload selected by `qualify` or `experiment`, such as `client`, `reuse`,
  `history` or `bench`.
- A **run** is one invocation that prepares tools and an executable, performs common checks and
  replay, executes the selected suites and verifies their saved results.
- A **CI lane** is a hosted Linux job that executes a run and an explicit evidence-verification
  command. The client/reuse lane contains one run with two suites.

A passing run means all selected work completed. It is not a claim about unselected suites or a
comparative performance win. [Retained evidence](testing/evidence.md) explains what saved-file
verification can establish separately from the observed command or CI outcome.

<a id="running-checks"></a>
<a id="run-the-development-checks"></a>
<a id="setup-and-commands"></a>

## Development commands

[Development](DEVELOPMENT.md) owns setup, the deterministic gate, focused commands and the native
command. This page owns check selection, test boundaries, hosted CI and result interpretation.

<a id="inspect-test-coverage"></a>
<a id="read-the-reports"></a>
<a id="check-coverage-from-killed-servers"></a>
<a id="challenge-accounting-and-ownership-tests"></a>

## Optional diagnostics

[Coverage and mutation testing](testing/diagnostics.md) help investigate gaps in the tests. The
reference covers tool setup, report interpretation, killed-process collection controls and the
selected ownership mutations. They aren't part of the ordinary gate. Changes to their tooling still
need the checks in the table above, and neither diagnostic replaces `ci` or `native`.

<a id="request-and-interpret-hosted-ci"></a>

## Hosted CI

The [Checks workflow](../.github/workflows/check.yml) runs on pushes and pull requests. A local
commit doesn't start it. Every Checks workflow run checks `ci` and `native` on Ubuntu and macOS,
with a release-executable replay between them. On failure, each ordinary-check job retains the last
1 MiB of each available combined check log, replay stderr and replay JSON for seven days as
`check-failure-OS-ATTEMPT`. The replay reproduction record is written before seeded execution,
including before an assertion panic. An early setup failure may leave only workflow logs. Preserve
the full workflow log when a retained tail is insufficient.

The separate [Optional coverage workflow](../.github/workflows/coverage.yml) runs only through
manual **Run workflow** dispatch. It runs Linux coverage without requesting qualification or
becoming a prerequisite for ordinary checks. Reports and failure logs are retained for seven days as
`coverage-linux-ATTEMPT`. Download the artifact and open `rust/html/index.html` or
`python/html/index.html`. No external coverage service or upload credential is required.

<a id="select-the-long-linux-lanes"></a>

### Request Linux qualification

Full Linux qualification is opt-in. Request it by starting the tip commit's subject with the
reserved `qualify:` prefix:

```text
engine: clarify worker names
qualify: change engine write ordering
```

The first subject selects ordinary checks. The second adds all three Linux qualification lanes.
`qualify:` is an explicit exception to component-oriented subjects, not a release or breaking-change
declaration. Selection is case-sensitive and reads only the tip subject. Commit bodies and earlier
commits in the push don't count. For a tag, it reads the tagged commit's subject.

<a id="understand-selection-and-execution"></a>

### Selection and checked source

Pull-request selection reads the PR head commit, not GitHub's synthetic merge subject. Execution
still uses GitHub's normal PR merge checkout, so the result covers the proposed combined source.
Manual **Run workflow** dispatch requests full qualification for its selected ref without another
commit or special subject.

After both ordinary-check jobs pass, requested qualification starts three independent Ubuntu jobs:
client/reuse, history and benchmark. They run in parallel, each from a fresh checkout. Each uses the
maintained `qualify` or `experiment` command and explicitly verifies its retained evidence. Every
lane prepares and checks its own retained executable. Neither a cached pass nor another job's binary
substitutes for that work.

<a id="interpret-required-checks-and-artifacts"></a>

### Required checks and artifacts

`Required checks` fails when ordinary checks or selection fail, or when requested qualification is
missing or unsuccessful. It has no coverage dependency. It accepts a qualification skip when none
was requested. An ordinary green run therefore says nothing about the longer lanes.

When a change requires Linux evidence, run the required checks against the source you will merge.
Complete them before merging or claiming qualification. Later source changes need another request.
An authorized local commit may come first. Branch rules can require `Required checks`, but that
check alone doesn't force opt-in. The workflow neither installs branch rules nor waives these
requirements.

Requested Linux jobs retain results and failure logs for seven days under
`linux-qualification-SUITE-ATTEMPT`. A failure before results exist still has workflow logs. A new
run on the same ref cancels superseded pipelines. Opt-in selects whether the full lanes run, not
smaller versions of their workloads. The retired backend-comparison campaign is not selected. Future
comparisons need their own explicit workload, budget and invocation rather than joining the required
release gate. Current hosted lanes are source-built loopback checks, not installed-service
qualification. Request the applicable client or installed proof explicitly when the change table or
release profile requires it; do not infer it from ordinary green CI.

<a id="what-the-tests-observe"></a>
<a id="choose-the-right-test-boundary"></a>
<a id="choose-the-smallest-proof-owner"></a>

## Test boundaries

A GET can return the right bytes and still leak its descriptor or release storage too early. A test
must observe the resource that could fail, not just the response. Put units beside implementation,
simulation integration in its runner and E2E checks at the OS/client boundary. Tests must not
require wider visibility or a separate integration-test SDK.

The main observation points are:

- Inline `unit_` tests check parsing, arithmetic, capacity/generation edges, literal encodings and
  buffer limits.
- [simulation.rs](../crates/kuna-server/src/simulation.rs) owns shared simulation contracts.
  [seeded.rs](../crates/kuna-server/src/simulation/seeded.rs) schedules production Engine/Core
  transitions against its independent value/resource oracle.
  [debug.rs](../crates/kuna-server/src/simulation/debug.rs) owns the fixed cancellation walkthrough.
  [operations.rs](../crates/kuna-server/src/simulation/operations.rs) drives modeled Engine jobs,
  with fixed operation regressions in its test module.
- [native_tests.rs](../crates/kuna-server/src/server/native_tests.rs) uses ignored `native_` tests
  to observe real files and resources with controlled syscall outcomes.
- [test_server.py](../tests/test_server.py) observes the executable, sockets, wire responses and
  owned storage.
- [client.py](../tests/kuna_tooling/client.py) checks released-client builds, cache use, fallback
  and independent output.
- [benchmark.py](../tests/kuna_tooling/benchmark.py) measures outcomes and costs for matched
  workloads.

Rust owns accounting and settlement checks. Native Rust observes filesystem, descriptor, partial-I/O
and actual-thread behavior. Adapter phase tests use a controlled physical scheduler in the executor
module. Submission only queues work. Fixtures place requests in the fixed connection array and pump
Started/Completed events through production `progress_jobs`, including ordinary error closure and
late-result routing. A fixed history checks queued credits and no physical setup before pumping,
then request/upload-slot reuse, literal values and complete settlement. Direct Engine histories can
still stop between physical execution, notification and application to observe partial progress. The
integrated worker histories use the production poll loop and real threads, not a second coordinator.
See the [worker driver](#integrated-worker-driver) and
[implementation status](DESIGN.md#implementation-and-qualification-status).

Python observes released clients, executable/deployment boundaries, retained artifacts and
measurements. Prefer the smallest test owner that can establish the guarantee. A property library is
useful when it improves history generation or failure reduction.

Retain raw qualification observations once and derive summaries from them. Expected answers must be
specified independently, without calling production helpers to obtain them.

<a id="guarantee-map"></a>

## Coverage by guarantee

### Artifact contract evidence

The [client contract](DESIGN.md#artifact-and-client-contract) gives the server and producer
different promises to keep. The following map connects each promise to its implementation, an
independent observation and a control that should fail. Client and installed-service requirements
remain outstanding where named below. This isn't a record of lanes that already passed.

**Keys and applicability.** `protocol.rs` validates key spelling, not artifact meaning. A real
producer must compare its result with an independently derived reference for the exact source/recipe
inputs. Intact bytes for the wrong source, recipe, scope or envelope version must be rejected.
Protocol and native byte tests establish transport. Client support needs the producer's
applicability trials too.

**Complete publication and replacement.** Engine's upload lifecycle, Core visibility and the file
adapter's rename share this responsibility. Tests observe private/final files, literal old/new
bodies and pinned descriptors/inodes while publication is held before application. Interrupted
bodies can't become hits. Wrong-value and early-fence-release controls must fail even with balanced
totals. Simulation and `native` exercise this today. The claimed installed route must repeat it.

**Stored-byte integrity.** Engine verification and the file adapter are checked by mutating
separately prepared envelopes and bodies, requiring errors before 200 and incomplete delivery on
post-header truncation. Same-length wrong bytes must fail. Existing native/executable corruption and
EOF cases cover that boundary. Client and installed trials must also reject an intact but
inapplicable artifact and validate complete delivery.

**Resource bounds.** Core admission and Engine settlement are checked against independently derived
charges and observed files, pins, credits and buffers under pressure. A wrong owner or early
available credit/buffer must fail even when totals balance. Units, held-result simulation and native
tests cover the logical accounts. Installed profiles must observe physical disk headroom and process
memory separately, not infer them from those counters.

**Cancellation and unknown outcomes.** Engine's jobs, completions and namespace fence retain the
obligations. Fixed histories and native tests hold rename/unlink outcomes before application,
following descriptors and charges through cancellation, failed cleanup and healthy retry. A lost
outcome cannot become failed I/O or available capacity. The descriptor observer must reject false
closure. Integrated fatal-process checks complement those histories. Installed store-lock retention
still needs proof.

**Cache loss and restart.** File recovery tests kill servers and compare surviving complete values,
while checking that unknown data is untouched. A bad retained digest cannot survive as a hit, and an
unknown name cannot authorize deletion. Executable recovery/locking tests cover the server.
Selected-client and installed restart/loss trials must also fail a client that depends on its cached
copy being retained. None establishes power-loss durability.

**Outage cost.** The client's whole-operation policy and service assembly need healthy, absent,
stalled and recovered trials against independent no-cache output/cost controls. Renewed per-request
deadlines, watchdog-assisted completion and lost PUT replies classified as failure cannot establish
bounded fallback. sccache keeps its released-client and five-second whole-build gate. Artifact
profiles need their own declared whole-operation allowance and installed producer journey. Generic
GET/PUT tests can't establish either.

#### Qualify a selected artifact client

These are acceptance obligations for a future real-client trial, not an implemented artifact suite.
The client producer supplies its profile and independent reference workload. Extend the existing
native/executable and client observation owners rather than adding a parallel coordinator or test
framework.

1. Name the exact source and canonical recipe identity, envelope schema, trust/scope rules and
   replacement/refresh policy. Before running the trial, declare an absolute whole-operation time
   budget and cost allowance. Use the selected existing route and a dedicated loopback
   instance/store. Record source, executable and client identities.
2. Compare three alternatives: no cache, the smallest competent app-owned cache, and isolated Kuna.
   Use the same input/recipe identities and matched logical storage budgets for the caching arms.
   Include cold derivation, population and validated warm reuse. Observe correct useful output
   independently, not just a 200 or a hit counter. Change source and recipe independently, then
   offer intact but inapplicable envelopes as negative controls.
3. Exercise miss, pressure/rejection, eviction/cache loss, corruption, restart, absent/stalled
   cache, interrupted GET/PUT and lost PUT reply. Require complete delivery, current permissions and
   bounded optional-cache cost. Keep a derived result usable when its optional publication is
   uncertain.
4. Qualify the actual installed client/operator route before claiming installed support, including
   the backend resource, access, readiness and lifecycle requirements. Attach missing observations
   to the profile rather than treating compatibility or this contract as a pass.

The [support matrix](../README.md#current-support-and-limitations) stays experimental until that
profile has evidence. A contract challenge reviews ownership, client authority and both ordinary and
failure traces. It does not substitute for any native or installed observation above.

### Capacity and identity checks

Tests vary entry, upload and byte limits independently at capacities 1, 2 and 4. They exercise byte
boundaries, generation retirement and request-identity exhaustion. A failed Core admission must not
leave partially claimed records. Identity tests check distinct Rust types and stale rejection after
entry, upload and reader reuse. Inspection checks page/transfer bounds and leaves the complete Core
state unchanged.

### Pressure admission

Core's `unit_reclamation_` and Engine's `unit_pressure_`/`unit_cancelled_and_unknown_pressure_`
tests run in `ci`. They check independent literal charges for multi-victim admission, one-slot scan
budgets, credit exhaustion without budget consumption, all-pinned rejection, cancelled/unapplied
unlink, unknown outcomes, rejected submission and admission-generation exhaustion. Stale
cancellation must leave a newer pressure owner unchanged. Inspection units check the redacted
pressure record and nonmutation.

`server/native_tests/workers/admission.rs` runs in `native` through the actual poll loop and
workers. Its fixed history holds a victim both before unlink and after physical removal but before
return delivery. A read and already-reserved upload must complete while a newcomer cannot spend the
held capacity. Both successful multi-victim admission and request cancellation must eventually
return all credits and buffers with independently specified files and charges. Separate histories
reject an unissued victim without removing any value and preserve values through failed unlink
followed by healthy retry.

The executable test fills a 524,672-byte store with eight independently specified 65,584-byte
charges, then requires a 196,656-byte upload to succeed after three evictions. It observes literal
bytes, surviving values, physical file sizes, charges and the absence of private files. These are
bounded correctness/progress histories, not sustained-throughput or tail-latency qualification at a
larger entry count. They do not establish cancellation of blocked syscalls.

### Owned upload operations

A private write carries several resources through more than one phase. The checks follow those
owners rather than relying on queue length:

- Engine gives credits and buffers separate bounds. Simulation follows jobs and completions through
  submission rejection, rollback, execution and application.
- A later error must not erase actual partial progress. Cancellation and obsolete requests must not
  advance a replacement upload.
- A negative control keeps reported totals balanced while incorrectly making an unapplied completion
  available. The independent owner check must still reject it.
- Native cases use real private files for partial failure and delayed completion after slot reuse.
  These are physical observations in an optimized Rust test binary, not real worker delivery.
- Setup/publication/cleanup jobs share credits but do not take transfer buffers. Fixed histories
  independently derive these owners and reject an unapplied completion counted as available.
- Held rename completions block same-key read-open, eviction and admission until application. Other
  eligible keys can progress. Old reader descriptors remain pinned through replacement. Lost
  outcomes retain ownership rather than taking the observed-failure path.
- Held successful private unlink keeps its logical charge until application. Failed unlink retains
  the charge for a later healthy retry.

The fixed `sim_lifecycle_fences_physical_namespace_until_application_and_preserves_pins` and
`sim_read_open_eviction_and_lost_publication_own_the_same_namespace_fence` histories in
[operations.rs](../crates/kuna-server/src/simulation/operations.rs) stop between physical result,
notification and application. They supply expected phase owners and charges explicitly. The seeded
scheduler instead makes rename and application atomic. More seeds cannot replace these held-result
histories. Its after-event resource-kind and credit checks are described in the
[simulation contract](#simulation-contract).

In [native_tests.rs](../crates/kuna-server/src/server/native_tests.rs),
`native_publication_errors_preserve_old_value_and_charge_until_cleanup_retry` observes literal
final-envelope prefixes, unchanged old bytes and inode, descriptor closure, full retained charges,
failed unlink, healthy retry and subsequent reuse.
`native_rename_completion_retains_namespace_and_descriptors_until_application` holds both known
rename outcomes before and after notification. It observes real file bytes and inodes, the retained
descriptor, credit, fence and reservation, then descriptor return at application and closure by the
caller. Success preserves the old reader. Failure retains garbage through failed cleanup until
retry. These native observations complement modeled expectations. Neither qualifies worker threads,
power loss or kernel-induced faults in the ordinary executable.

### Owned reads and eviction

Fixed histories in `crates/kuna-server/src/simulation/reads.rs` use production Engine operations
with independent literal bytes, digest vectors and ownership expectations. They execute bounded
verification and streaming with actual modeled bytes:

- Cancel read-open, verification and streaming in Preparing, Queued, Executing and
  AwaitingApplication. Pins, credits, buffers and fences remain until rollback or application.
- Reject submission without losing the job. Exercise credit/buffer exhaustion, generation
  retirement, short application buffers and healthy retry.
- Hold open/unlink results before application and challenge same-key replacement, eviction and
  admission. Unrelated namespace work and already-open reads can proceed with spare resources.
  Replacement keeps old pins charged.
- Preserve partial read progress before error/EOF. Reject failed complete verification before
  streaming. Duplicate or late receipts cannot alter reused owners.
- Reconstruct eviction crash windows from the physical namespace. Lost outcomes retain their
  namespace fence and charge instead of becoming failed-unlink retries.
- Negative controls conserve reported totals while releasing an unapplied buffer/credit or fence.
  Independent observations must reject those forged records.

The fixed [namespace histories](../crates/kuna-server/src/simulation/namespace.rs) exercise
simultaneous key-local conflicts, cancelled open versus publication, competing victim selection,
one-slot scan budgets, rejected submission, cancelled preparation, entry/upload/request generation
reuse and stale receipts. Expected conflict owners are supplied by the schedule, not reconstructed
from Engine's reported counters. A wrong-owner negative control preserves the conflict count but
must fail. The 16-credit case fills every conflict owner without another pool. Lost rename/unlink
outcomes retain only their affected conflicts and charges while a third key can progress.

Native read/eviction histories use the real adapter and observe descriptor identity, closure,
retired charges, successful and failed unlink, backpressure and healthy progress.
[namespace.rs](../crates/kuna-server/src/server/native_tests/namespace.rs) supplies an unrelated-key
cycle through admission, private writes, held rename, verified/streamed literal bytes, descriptor
closure and eviction. The native open, held rename success/failure and unlink success/failure
histories execute this cycle both before result notification and while awaiting application for the
held key. Each cycle checks exact operation conflict owners, pins and independently derived charges.
Repeating it reuses unrelated slots without releasing the held owner. Cancellation of the held open
must close its descriptor before releasing its pin, then allow same-key publication. The existing
executable pressure, corruption, restart and post-header EOF cases remain required. None of these
checks establishes real worker-thread scheduling or shutdown.

### Native executor protocol

`crates/kuna-server/src/executor/native_tests.rs` exercises the concrete production executor with
real threads, owned files and a pollable Unix socket pair. These ignored `native_executor_` tests
run in the existing optimized native lane, not in the deterministic gate. A pure settings table runs
in the fast route. Production HTTP serving uses this protocol. Integrated scheduling has separate
observations below.

The fixed thread schedules observe:

- Partial startup failure at each spawn position, with every started worker joined before return.
  The failure is injected at the spawn boundary, not a claim of kernel resource-exhaustion coverage.
- A held dequeue and one-slot input queue, returning the exact rejected job for Engine rollback.
  Both accepted jobs can finish with no owner-side return draining, while Engine credits stay held.
- Actual partial body bytes followed by failure, cancellation/upload-generation reuse and held
  completion. A fixed healthy suffix applies two cleanup jobs, publishes a fresh literal value,
  verifies and streams it, closes its pin and evicts it through the same executor. Omitting cleanup
  must fail the independent settlement observer even when all credits are available.
- Suppressed wake hints and an actually saturated wake socket. Queue delivery still controls
  application. A broken write-side wake stops admission without changing a known physical success
  into failed or unknown I/O. The fixtures use finite native waits, not deadlines as settlement
  proof.
- A panic after real rename. The new filename and old Core metadata are independently observed.
  Unknown retains the executing credit, fence and charges. Duplicate receipts and a stale receipt
  after reuse cannot release another operation.
- Last-worker disconnection with another accepted job queued. Missing terminal records retain their
  return reservations and Engine obligations. Only stopped-owner recovery permits a healthy new
  executor, not a fabricated failed-operation result or retry.
- Owner endpoint loss while one worker is held and another returns a descriptor. Independent store
  locking observations require the issued job and then the returned completion to keep the lock. The
  test retains join handles to observe thread retirement before disposing its store.

Core/Engine phases describe owner-applied notifications. Started precedes Completed/Unknown in each
job's return stream, but the physical effect need not wait for the owner to apply Started. Tests
hold both notifications while observing physical files and retained queued credits. They do not
introduce mutable Core access on workers or another coordinator.

These standalone histories qualify submission/return transport and concrete file jobs, not the HTTP
scheduler. Existing held publication failures and native adapter regressions remain required.
Installed service/store-lock behavior still needs its assembled-route qualification.

### Integrated worker driver

`server/native_tests/workers.rs` drives the actual listener, poll loop and disk threads with
fixture-owned sockets and stores. Worker-only hooks hold physical execution or return delivery. The
ignored `native_worker_` tests run in the optimized native lane.

The decisive history holds A's setup with its credit and 148-byte reservation retained. With spare
workers, B publishes and returns literal `healthy` bytes through HTTP. Disconnecting A cancels its
request, not setup. Releasing the worker must eventually return all eight credits and buffers,
remove A's private file, release its full charge and permit a fresh upload/read. No HTTP traffic
accelerates that settlement interval. A second history reuses both A's socket slot and upload slot
while A remains held. Late application must leave the replacement's descriptor, five acknowledged
bytes, generation and 68-byte reservation unchanged. A one-slot executor queue separately rejects
publication before acceptance. Disconnect then rolls back and cleans that upload without replacing
the independently observed old value.

Other fixed histories cover partial private writes followed by error, failed private unlink,
restored I/O and passive retry. An independent checker observes literal charges, pins, files,
credits, buffers and pending owners. Suppressing the next cleanup sweep must fail it even after
credits return. Healthy B still completes while cleanup debt remains. A held read-close observes the
original descriptor open before physical closure and closed afterward, while its pin and credit
remain retained in both phases. Same-key replacement preserves the independently specified old
charge until close application releases the pin.

A drain history holds issued work while another thread runs the production drain. It must not report
completion or release the store lock before the worker returns. After release, independent
file/charge observations require cleanup, all credits and buffers, and joined workers.

`server/native_tests/workers/operator.rs` fills all 16 data slots, then independently exhausts all
eight credits while four workers hold physically completed setups. Operator inspection must complete
within the native one-second observation allowance without changing Core state or releasing any
credit. File absence before setup and four real private files after execution distinguish logical
state from physical results. Clearing pressure must settle temporary obligations and permit a fresh
PUT/GET with literal physical bytes. Other cases check read-only operator routing, absolute expiry
of stalled peers and healthy data progress. The namespace-pressure and drain histories also request
operator captures while their owners are held. Drain must report `draining` with data admission
closed, rather than claim readiness or cancellation of issued work.

`server/operator/native_tests.rs` reduces a real Unix socket's send buffer and observes both unsent
response bytes and absent kernel writability before expiry. The production poll loop must still
serve a data request, then retire the blocked operator output at its absolute deadline. The peer
independently observes a truncated response and EOF, not a successful full capture. A separate
poll-loop history continues trickling header bytes across idle turns and requires closure without
renewing the acceptance deadline. These observations supplement the simpler unread-consumer and idle
incomplete-header cases.

The release test binary also launches isolated child processes for owner panic with a surviving
filesystem owner and worker panic after real publication. Both must terminate with SIGABRT before an
owner-unwind marker runs. Only after process retirement may the parent reopen the child's store
lock. These are test-binary injections, not fault controls in the ordinary executable. They do not
establish power loss, arbitrary kernel close errors or cancellation of blocked syscalls.

`tests/test_server.py` checks passive cleanup at 256 and 16,384 entries. It waits for private-file
removal through the filesystem alone, with no inspection requests during the two-second fixture
allowance, then checks released charges and healthy HTTP admission. The allowance is a regression
check under returning local I/O, not a production latency promise. DESIGN states the finite sweep
and idle scheduling bound. Native response-transition cases preserve nonzero acknowledged upload,
verification and streamed-read progress, retained identities/descriptors, repeated response encoding
and ownership after failed encoding.

### HTTP and diagnostic encoding

Protocol tables check probe, prefix and fanout paths, rejected heads, and count and length bounds.
Application captures check literal JSON schemas, identity spelling, redaction and the fixed HTTP
budget. Encoder tests try caller buffers below, exactly at and above the literal result size.

Response units cover the finite status/body inventory and buffered/streamed framing at output
capacity boundaries. Admission classification must distinguish an expected HTTP rejection from an
invariant failure, which must propagate unchanged.

### Publication and crash histories

Fixed histories hold readers through replacement, from zero-byte values through the object limit.
They compare the old pinned content with the new lookup and derive charges independently. Five
publication crash boundaries check restart against a separately modeled namespace. The cancellation
snapshot keeps the cleanup charge through slot reuse and late completion.

### Filesystem and descriptor ownership

Runtime tests follow files, descriptors, bodies and charges through replacement, killed-process
restart, interrupted upload, corruption and pressure. They also cover failed eviction unlink and EOF
after verified headers. Error responses must retain and release pins correctly too.

Startup tests protect unknown or unowned data, enforce the exclusive lock and use independent
envelope fixtures. Invalid settings must fail before recovery or binding. Retention and restart
checks exercise supported changes to entry and byte limits.

### Injected storage faults

Adapter tests inject enumeration failures before claim and during recovery, initial-envelope
failures after file creation, partial private-body writes followed by storage exhaustion, and
private-unlink failures. Thread-local `cfg(test)` guards keep each fault within its adapter test.
The observations are real files, retained charges, rejection and healthy retry. These are Rust
test-binary injections, not fault controls exposed by the ordinary server.

### WebDAV collection discovery

E2E checks parse XML independently and verify namespace, target, properties and status. Core
captures before and after PROPFIND or rejected MKCOL check that neither mutates metadata. Encoder
units check capacity without adding another XML schema or whitespace snapshot. Inspection tests
check bounds, redaction, nonmutation and allocation observations at the relevant boundary.

### Negative controls for the observers

Wrong bytes must fail even when their length is right. Swapping valid values between keys must fail
too. The model must reject a reader without a matching pin. Shared production and expectation code
could reproduce the same defect on both sides.
[STYLE](../STYLE.md#shared-facts-and-independent-expectations) explains the separation.

<a id="a-cancellation-history-you-can-stop"></a>

## Inspect an upload after cancellation

Start with a ten-byte upload whose first three bytes have been acknowledged. Engine issues a write
for the other seven, then the request is cancelled. Its reservation becomes zero. Its storage charge
does not: the ten-byte body and 48-byte envelope remain 58 bytes of garbage awaiting cleanup.

A twenty-byte upload then reuses the only upload slot. When the old seven-byte write completes, its
slot matches but its generation doesn't. Engine settles the physical outcome. `wrote` rejects the
old progress, leaving the replacement upload's written position at zero. Once the old operation has
settled and modeled cleanup succeeds, the history reaps that charge and publishes the new value.

```text
upload slot   cancel ─→ reuse with new generation ─→ reject old progress
old charge    58 bytes retained ────────────────→ settle I/O + cleanup ─→ reap
```

_Figure 1. The rows show separate resource lifetimes in the fixed modeled history, not elapsed time.
Publication of the replacement follows the old cleanup._

The sequence stays fixed so it is easy to inspect. The random scheduler explores other combinations.
Stop the fixed history between cancellation, reuse and late completion to see why a free upload slot
doesn't imply free storage.

<a id="replay-debug-control-and-snapshots"></a>
<a id="capture-a-checkpoint"></a>
<a id="reproduce-the-same-history"></a>
<a id="replay-identity-and-arguments"></a>
<a id="keep-the-expected-snapshot-independent"></a>
<a id="expected-cancellation-snapshot"></a>
<a id="test-production-coordination-in-the-simulator"></a>
<a id="simulation-contract"></a>
<a id="check-values-and-resource-owners"></a>
<a id="values-and-resource-owners"></a>
<a id="exercise-failure-overlap-and-healthy-progress"></a>
<a id="failure-overlap-and-healthy-progress"></a>
<a id="keep-the-progress-assumptions-explicit"></a>
<a id="progress-assumptions"></a>

### Replay and model reference

[Simulation and replay](testing/simulation.md) gives the checkpoint commands, identity records,
snapshot contract, model expectations and fixed fault histories. The simulator drives production
Engine coordination. Its independent oracle supplies expected values and owners, not a second
coordinator. Modeled effects don't replace native filesystem or real worker observations.

<a id="linux-client-and-benchmark-qualification"></a>

## Run Linux qualification

Use a fresh Linux x86-64 checkout you own. It needs:

- [rustup](https://rustup.rs/) and a C linker.
- [Python 3.10+](https://www.python.org/downloads/).
- [Node.js 22+](https://nodejs.org/) for the local Python type checker.
- Git, curl, tar, unzip and SHA-256 tools.

Choose a new or empty output directory and name the conformance suites:

```sh
cargo xtask qualify client reuse --output .build/linux-results
```

The runner provisions tools and runs `ci` and `native` once. It retains that executable for every
selected suite, replays the same history twice and prepares the pinned client fixture once. It then
runs each complete suite, verifies retained evidence and prints phase timings. It neither caches a
pass nor skips requested suites.

- `client` runs trace conformance and three direct repetitions.
- `reuse` runs two worker roots with independent artifact controls, then one direct-client run. This
  qualifies reuse, not whole-build outage cost.
- With no suites selected, the runner performs common checks and replay only. This qualifies neither
  a client nor an experiment.

[Experiments](testing/measurements.md#run-an-experiment) are selected separately. There is no
implicit `all`. Use xtask for assembled runs, or rerun an individual scenario directly in its
prepared fixture.

<a id="read-the-run-summary"></a>

### Run summaries

Open `summary.json` first. It shows the ordered suite selection, tested source/executable digests,
phase results, timings and log paths. Every selected workload and its evidence check must pass. A
killed runner may leave the summary marked `running`.

Suite records live beneath `client/`, `reuse/` or `history/`. The main completion records are:

```text
client/direct/repeat-N/client-completed.json
reuse/reuse/completed.json
```

The output directory also retains the tested executable, identities and `verification.json`. That
last file is a report, not an input the verifier trusts in place of raw observations. Progress goes
to stdout, with replay captures and stderr kept separately. Optional `KUNA_RUN_ID` and
`KUNA_SOURCE_ID` values are caller labels, not verified identities. Offline orchestration tests live
in `tests/test_linux.py`.

<a id="tooling-ownership"></a>
<a id="where-the-qualification-tools-live"></a>

### Tooling responsibilities

The tools live in `tests/kuna_tooling/`. Start with the boundary you're changing rather than the
whole package.

#### Prepare a run

[run.py](../tests/kuna_tooling/run.py) selects suites, isolates output and reports phases. Workload
profiles prepare pinned sources and tools, then pass an explicit source root and environment into
execution. The coordinator doesn't guess a workload's checkout layout or compiler version.

#### Follow the processes

[client_fixture.py](../tests/kuna_tooling/client_fixture.py) assembles a client session with owned
loopback resources. A compiler command and the longer-lived sccache daemon have separate owners.
Cancelling the command mustn't leave daemon retirement implicit.

The backend destination and client socket are chosen before startup. Session configuration stays
fixed. Each build gets its own compiler settings, so one history variant can't alter the next
build's baseline.

#### Choose work and inject faults

A scenario chooses its workload, measurements and fault order. A workload owns its independent
output controls. For example, the tiny compiler probe doesn't require a ripgrep build, and the
stalled-lookup investigation doesn't put stall policy into every proxy.

[measurement.py](../tests/kuna_tooling/measurement.py) records shared resource, store and output
observations. Keep each raw observation once and derive summaries from it. The
[history layout](testing/measurements.md#retention-records-and-limits) shows that separation.

#### Judge the result independently

[verify_evidence.py](../tests/kuna_tooling/verify_evidence.py) composes capability-specific checkers
that don't import the producers. Dispatch chooses what to run, not the expected answer or success
criteria.

Offline tests challenge those checkers with separate synthetic records, including wrong identities,
missing work and neighboring-suite data. The bounded file reader has its own tests without a
workload fixture. These checks run in `ci`, not only during a live client campaign.

## Testing references

These pages contain the detailed procedures and record interpretations. Older section links on this
page lead here so existing bookmarks still provide a route to the moved material.

<a id="released-client-modes"></a>
<a id="exercise-the-released-client"></a>
<a id="choose-trace-or-direct-mode"></a>
<a id="rerun-in-a-prepared-checkout"></a>
<a id="client-reuse-qualification"></a>
<a id="check-reuse-across-two-worker-roots"></a>
<a id="compare-each-worker-with-its-own-reference"></a>
<a id="do-not-infer-portable-keys-from-identical-sources"></a>
<a id="find-the-reuse-records"></a>
<a id="whole-build-outage-qualification-gap"></a>
<a id="understand-the-whole-build-outage-limit"></a>
<a id="know-what-the-client-timeouts-actually-bound"></a>
<a id="complete-the-missing-direct-client-trials"></a>

### Client qualification

[Released-client modes](testing/client-qualification.md#released-client-modes),
[worker-root reuse](testing/client-qualification.md#worker-root-reuse) and
[outstanding outage trials](testing/client-qualification.md#whole-build-outage-qualification)
describe the tested profile, output controls and unresolved fallback limit.

<a id="select-an-experiment"></a>
<a id="build-history-experiment"></a>
<a id="measure-retention-across-build-history"></a>
<a id="run-matched-build-sequences"></a>
<a id="interpret-the-retention-records"></a>
<a id="benchmark-workloads-and-outcomes"></a>
<a id="measure-http-workloads"></a>
<a id="workload-matrix"></a>
<a id="separate-successes-misses-and-rejections"></a>
<a id="backend-comparison"></a>
<a id="early-competitive-comparison"></a>
<a id="compare-cache-backends"></a>
<a id="prepare-matched-runs"></a>
<a id="understand-the-reference-backends"></a>
<a id="run-the-measured-workloads"></a>
<a id="keep-budgets-and-guarantees-attached-to-results"></a>
<a id="read-the-result-files"></a>
<a id="choose-criteria-before-judging-a-candidate"></a>
<a id="reading-measurements"></a>
<a id="interpret-timing-and-memory-measurements"></a>
<a id="read-the-timing-boundaries"></a>
<a id="interpret-sampled-process-metrics"></a>
<a id="separate-allocation-counts-and-page-cache-state"></a>
<a id="record-the-conditions-behind-a-measurement"></a>

### Measurements

[Build-history retention](testing/measurements.md#build-history-retention),
[HTTP workloads](testing/measurements.md#http-workloads),
[retired backend comparisons](testing/measurements.md#backend-comparisons) and
[measurement interpretation](testing/measurements.md#measurement-interpretation) explain workloads,
budgets, timing and the limits of each result.

<a id="verify-retained-evidence"></a>
<a id="check-saved-results"></a>
<a id="choose-which-suites-to-check"></a>
<a id="understand-what-a-pass-means"></a>
<a id="match-the-tested-source-inputs"></a>
<a id="know-what-the-saved-records-cannot-prove"></a>
<a id="read-limits-and-safety"></a>
<a id="verifier-only-completion"></a>
<a id="validate-a-verifier-only-change"></a>

### Retained evidence

[Verification](testing/evidence.md#check-saved-results),
[source identity](testing/evidence.md#source-identity-and-older-formats),
[read limits](testing/evidence.md#verifier-inputs-and-read-limits) and
[verifier-only changes](testing/evidence.md#verifier-only-changes) cover saved-file consistency
without treating it as proof of execution.

<a id="exact-artifact-checks"></a>

## Test an existing binary

With Python 3.10+ and a checkout of the test harness, run from the repository root. Test the
supplied executable without rebuilding it first:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record its SHA-256, source identity, compiler, OS and result. A Linux run keeps one Kuna executable
for native, client and benchmark checks. An installed artifact needs a separately authorized
disposable environment. Use the package being qualified, not a fresh build made during installation.

<a id="first-verified-reuse"></a>
<a id="time-the-first-verified-compiler-reuse"></a>

### First verified compiler reuse

The initial adoption target is a verified compiler reuse within five minutes on a prepared machine.
Start timing before server download/configuration and client wiring. Include population, then
require a clean rebuild hit with independently correct output. Record existing compiler/dependency
provisioning and authorization waits separately. A source-built loopback trial doesn't qualify this
installed journey.

<a id="unqualified-boundaries"></a>
<a id="understand-the-remaining-qualification-gaps"></a>

## Exercise protected TLS and Unix access

Changes to this access boundary require `ci`, `native` and all three checks below, in addition to
the independent review required by the change table.

The selected profile uses nginx 1.26.3 with `htpasswd` and OpenSSL 3. Provision and verify those
tools separately. The Linux reference executable comes from Debian's signed
`nginx 1.26.3-3+deb13u10` package. The profile and fixtures use bcrypt cost 12. Ordinary `ci` checks
profile rendering and credential-redaction controls offline. Neither `ci` nor `native` installs a
proxy or treats a skipped proxy test as qualification.

After the ordinary gates, run the opt-in transport and role tests with explicit tools:

```sh
export NGINX_BINARY=/absolute/path/to/verified/nginx
export HTPASSWD_BINARY=/absolute/path/to/verified/htpasswd
KUNA_ACCESS_RESULTS=.build/protected-access python3 tests/test_protected_access.py -v
```

The suite shares [transport cases](../tests/transport_cases.py) with the earlier Caddy experiment.
It observes TLS trust, reader/writer/operator routing, raw request targets, stripped credentials,
framing refusal, incomplete transfers, read/write inactivity, disconnects, no retries and rotation.
It also requests downstream reuse explicitly, then checks `Connection: close` and physical TLS peer
EOF on cache and operator responses, including authentication refusals. This protects the profile
against a released-client parent-PROPFIND connection-closure failure before artifact PUT. A Unix
upstream observer detects peer closure without draining a blocked upload. Owned storage checks
complete bytes and the old value after rejected replacements. Client failure alone never establishes
whether publication occurred.

The opt-in diagnosis exercise uses the existing Rust poll/worker fixture and the same nginx profile:

```sh
KUNA_OPERATOR_DIAGNOSIS_RESULTS=.build/operator-diagnosis \
  cargo test --locked --offline --release -p kuna-server protected_operator_diagnosis \
  -- --ignored --test-threads=1
```

Supply the same explicit `NGINX_BINARY` and `HTPASSWD_BINARY`. The ordinary `native` command
explicitly excludes this case. It is selected separately and fails if nginx is missing. It holds
independently known pin, cleanup and execution-capacity causes while `tests/operator_capture.py`
makes protected read-only observations. Captures A/B/C are saved only after the helper reaps its
proxy. The Rust fixture checks physical values/files, retained charges and healthy settlement
independently. Diagnose the captures using the
[operator procedure](DESIGN.md#diagnose-through-protected-inspection), before reading the fixture's
cause injection. Record the proposed action or truthful limitation. Label author-run interpretation
separately from independent diagnosis. Captures are evidence, not production fault controls or a new
schema.

For the released-client journey, first prepare the pinned ripgrep/sccache fixture through the
ordinary Linux `qualify client` procedure. Then run from that same prepared checkout:

```sh
repo=$PWD
export KUNA_SOURCE_MANIFEST=/absolute/path/to/qualification-results/source-sha256.txt
cd .build/client-fixture
export PYTHONPATH="$repo/tests"
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
python3 -m kuna_tooling.protected_client --output /absolute/path/to/new-protected-client-results
```

This keeps the existing compiler, roots, flags, independent uncached-output reference and 33-hit
warm build. It repeats writer population, reuse and backend restart through TLS/Unix, then checks a
read-only reader's warm hits and cold misses. Reader output must match uncached controls, with zero
cache writes and unchanged independently read stored bytes. The cold reader build requires 33 misses
and 33 local read-only write refusals, which sccache 0.18 reports as `cache_write_errors`. Its
backend rejects those writes before network I/O. Writer builds still require zero write errors.
Operator timing includes TLS and bcrypt authentication, not just metadata capture. The separate
saturation case fills all 16 backend slots through fixture-owned direct Unix partial uploads, then
requires protected inspection within two seconds at bcrypt cost 12. Direct pressure prevents nginx's
inactivity timers from releasing the load before the observation. It records that pressure source,
baseline/control timing, the redacted capture, unauthorized refusals and unchanged physical private
bytes. A healthy protected PUT/GET must work after pressure clears. This is backend saturation
through the real protected control route, not authentication-flood or installed-service
qualification.

### Check separate local identities

Same-user fixtures cannot establish local bypass protection. Use an explicitly authorized,
disposable Debian 13 Linux x86-64 guest with actual KVM acceleration and owned ext4 storage. Verify
host and guest architecture, the publisher's image identity, the guest SSH host key and every
transferred artifact digest. Do not forward an agent or share writable host directories.

Provision three distinct non-root test identities: `kuna`, `kunaproxy` and `kunaoutside`. Only
`kunaproxy` joins the dedicated `kuna-edge` socket group. The guest administrator creates the
root-owned `/etc/kuna-access-qualification` marker. It records the guest's purpose, not permission
to run this check on a live host. Transfer only the supplied executables, profile and standalone
observer below. No source checkout or private fixture imports are required.

Inside that guest, run:

```sh
sudo env KUNA_ISOLATED_ACCESS_TEST=1 python3 /opt/kuna-access/test_access_permissions.py \
  --kuna /opt/kuna-access/kuna \
  --nginx /opt/kuna-access/nginx \
  --htpasswd /opt/kuna-access/htpasswd \
  --profile /opt/kuna-access/protected.nginx.conf \
  --output /absolute/path/to/new-permission-results
```

The observer creates no users or services. It runs Kuna and nginx under separate identities, checks
real authenticated TLS/Unix publication and independently reads the complete envelope and body.
Unprivileged subprocesses must receive `EACCES` when the outsider connects to either socket or reads
storage, and when the proxy identity reads storage. All six negatives identify their target without
retaining a private path. The proxy's data and operator socket connections must both succeed. Kernel
descriptor tables must show no backend TCP listener and only the two loopback proxy listeners. The
result records actual process identities, socket ownership and input digests.

Retain the successful command exit, full logs and raw observations for each lane. Completion records
are written only after owned processes retire. Keep fixture credentials and private keys out of
retained artifacts. These checks do not install a service or resolve sccache's unchanged whole-build
outage requirement. The dedicated operator socket uses the same group/mode policy and must be
included in separate-identity bypass checks when qualifying that profile.

## Exercise the Caddy transport candidate

The opt-in Caddy experiment uses the existing process, released-client and trace observers. It
requires an explicitly supplied Caddy 2.11.7 executable. Ordinary `ci` and `native` neither download
Caddy nor infer a transport pass from a skipped test. Run the ordinary gates, then the actual proxy
regressions:

```sh
export CADDY_BINARY=/absolute/path/to/verified/caddy
KUNA_CADDY_RESULTS=.build/caddy-transport python3 tests/test_caddy_transport.py -v
```

Verify the release archive before extraction. The upstream 2.11.7 release reports SHA-256
`727b91701a392de6ebc5027509f548bf39979e5216340d0faed8fa5e69c84f8b` for
`caddy_2.11.7_linux_amd64.tar.gz` and
`cda3030e5d5b13eb9f0b6fb541037f633bddd958c070c5f561d7a5cccb581665` for
`caddy_2.11.7_mac_arm64.tar.gz`. Obtain them from the
[versioned upstream release](https://github.com/caddyserver/caddy/releases/tag/v2.11.7), not a
system service install. Release API/checksum agreement is not independent publisher signing.

Tests own loopback listeners, disposable stores, random credentials and every child/thread. They
exercise real Caddy framing, role/route refusal, stripping, keepalive, absent/stalled upstreams,
partial/truncated transfers, passive cleanup, lost publication replies and both flush settings.
Literal file bytes and a raw upstream observer check the proxy's claims independently. Raw
observations include configuration and executable hashes. A saved observation is not execution
proof: retain the successful command exit and full unittest log too. Failed runs may leave partial
observations. No client payload or credential belongs in retained diagnostics.

To exercise the pinned ripgrep/sccache journey through the same candidate, first run the ordinary
Linux `qualify client` procedure in a fresh owned checkout. It prepares `.build/client-fixture`.
Then, from that prepared fixture, use the existing conformance workload through Caddy:

```sh
# Run from the repository root after qualify client.
repo=$PWD
export KUNA_SOURCE_MANIFEST=/absolute/path/to/qualification-results/source-sha256.txt
cd .build/client-fixture
export PYTHONPATH="$repo/tests"
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
python3 -m kuna_tooling.caddy_client --output /absolute/path/to/new-caddy-client-results
```

The client keeps the existing compiler, roots/no-remapping, flags, uncached-output reference and
33-hit warm-build checks. It exercises population, warm reuse, backend restart and empty-cache
restart. The output contains the ordinary build observations and a completion record emitted only
after client/backend retirement. Retain the enclosing command outcome separately. Its ephemeral
bcrypt-cost-4 credentials test transport policy, not deployed authentication CPU cost. These are
HTTP loopback experiments, not TLS, Unix-socket permissions, installed lifecycle, useful-capacity or
whole-build outage qualification. sccache's unchanged aggregate five-second outage requirement
remains unresolved even when this proxy returns a fast error.

## Qualification limits

Keep the limits relevant to a result attached to that result:

- **Deployment:** The protected-access checks above cover TLS, role routing and local isolation for
  their tested profile. They do not qualify protected inspection/readiness under saturation or the
  assembled installed journey. See the
  [implementation status](DESIGN.md#implementation-and-qualification-status) and
  [selected access boundary](DESIGN.md#selected-remote-access-boundary).
- **Runtime:** actual-thread/poll-loop tests cover held unrelated-key progress, disconnect,
  off-owner closure, passive cleanup and release fatal-process behavior. They do not qualify an
  installed service, kernel-induced close failures or permanently stalled calls. Seeded after-event
  ownership checks do not cover the held-result phases exercised by fixed histories.
- **Artifact clients:** the selected transport/isolation boundary and proposed derived-artifact flow
  are not a qualified integration. Client identity, envelope applicability, fallback and
  useful-workload evidence remain with the selected producer. Artifact-only support still needs
  backend and installed-route qualification.
- **Client outages:** direct sccache has not met the unchanged five-second additional whole-build
  outage allowance. The [feasibility decision](DESIGN.md#workflow-feasibility-decision) records the
  pause and reopening condition. The
  [client reference](testing/client-qualification.md#whole-build-outage-qualification) lists the
  outstanding trials.
- **Fault delivery:** Rust adapter tests inject enumeration, initial-envelope, partial private-body
  write, final-envelope, rename and private-unlink faults. These injections don't establish
  kernel-induced failures in the ordinary executable. Failed eviction unlink and post-verification
  transmission EOF do have executable fixtures.
- **Workload and storage:** current evidence doesn't cover power loss, network filesystems, hostile
  local writers, general WebDAV clients, multihost/WAN effects or arbitrary fresh-worker reuse. The
  two-worker profile neither normalizes Rust cache keys nor establishes reuse at different
  compiler-visible paths.

Report what ran and what it establishes. Missing required evidence leaves the work incomplete.

## Bound an investigation

Before another research session, name the question, the decision it could change, the smallest
experiment that distinguishes the alternatives and its closing condition. Reuse existing observation
owners. Preserve unfavorable results and stop expanding a matrix after a decisive failure until its
implication is understood.

Library selection belongs to the implementation boundary that would consume it. Compare the smallest
maintained option with the existing solution for resource bounds, lifetime/failure semantics,
deterministic control and responsibilities removed. A broad package survey, a larger Rust percentage
or more passing seeds is not an outcome by itself.
