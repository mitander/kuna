# Testing

Choose checks from the table below. Run commands from the repository root after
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

Separate the [three evidence responsibilities](DESIGN.md#three-evidence-responsibilities).
Correctness and operating qualification are mandatory for a supported release. Actual-runner reuse
and whole-build outage behavior establish workflow feasibility. Comparative preference is a
separately selected experiment, not a release gate. A completed experiment can yield an unfavorable
comparison. Neither result waives correctness, access, lifecycle or the whole-build outage policy.
Profile and capacity qualification is currently [paused](DESIGN.md#workflow-feasibility-decision)
until a credible upstream aggregate-cost path justifies reopening it. Existing qualification
commands are procedures, not evidence that this condition has been met.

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

## Inspect test coverage

Coverage is an optional Linux diagnostic, not a required push/PR check. Prepare its tools
explicitly, then run the existing tests with measurement enabled:

```sh
cargo xtask setup coverage
cargo xtask coverage
```

Ordinary `setup` doesn't install LLVM tools, cargo-llvm-cov or coverage.py. Coverage setup installs
only those tools into the pinned compiler and `.dev-tools`. macOS profiling is not supported.

Open the printed Rust and Python HTML paths under `.build/coverage/run-*`. Each invocation keeps a
new report directory. To choose its location, supply a new or empty directory:

```sh
cargo xtask coverage --output .build/coverage-report
```

The runner uses the pinned cargo-llvm-cov and coverage.py from coverage setup, plus the pinned
compiler's LLVM tools. It runs offline, opens only test-owned loopback sockets and doesn't run
released clients or benchmarks. Instrumented builds live in `.build/coverage-target`, regardless of
an ordinary `CARGO_TARGET_DIR`. The command neither overwrites `.build/binary-path` nor supplies an
executable for qualification. It holds a lock against another coverage run and rejects source
changes during collection. Ordinary `ci` and `native` remain required checks on uninstrumented
inputs.

### Read the reports

There is one HTML report per language:

- **Rust runtime** (`rust/html/index.html`): Core, Engine and serving, exercised by workspace units,
  simulation, ignored native adapter tests and Python executable tests. The report excludes xtask,
  simulation/replay sources and dedicated test files. Their execution of runtime code still counts.
- **Python tooling** (`python/html/index.html`): statement and branch coverage from every
  `tests/test_*.py` suite, including offline evidence observers and executable/proxy tests. Python
  subprocesses aren't separately traced, so code exercised only in a child can still appear
  unexecuted.

Rust reports include line and region execution, not nightly-only branch or doctest coverage. Totals
still include inline test bodies and shared runtime/command dispatch files. Test-only adapter faults
are excluded. Python reports exclude `test_*.py` bodies but include unexecuted maintained tooling
modules. The runner retains Python JSON and parser-counter exports for its collection checks, not
additional presentation formats. There is no combined percentage or minimum score.

`summary.json` records status, phase commands/logs/timings, source-manifest digest and the
instrumented binary digest. `source-sha256.txt` binds the report to its inputs. Missing expected
data or reports, a failed test or changed source makes the command fail. A report shows where code
executed, not whether its assertions detect a bug. Investigate uncovered high-risk paths rather than
raising a score with tests that assert nothing.

### Check coverage from killed servers

The executable tests keep their existing termination and crash behavior. LLVM continuously maps
profile counters to a file, so collection doesn't require a graceful exit or a production profiling
endpoint. Linux uses runtime counter relocation. This setting applies only to instrumented builds.

Before reporting success, two controls use the existing process fixture to upload and read literal
bytes, then terminate the real server with SIGTERM or SIGKILL. The runner independently merges each
PID's profile and requires executed lines in the production HTTP parser. An existing profile full of
zero counters is not success. Each test family's profiles must also contain executed unit,
simulation, native-test or protocol functions as appropriate, so an empty test filter can't pass
through allocator activity alone. `collection.json`, the individual probe exports and per-family
profiles retain these observations. Changes to the compiler or profiling tools must preserve these
controls. They validate profile collection, not storage durability.

When changing collection or setup, exercise `ci`, `native` and Linux `coverage` against the finished
inputs.

## Challenge accounting and ownership tests

Mutation testing is an opt-in check, separate from ordinary CI. Install the pinned tool once,
preview its selected mutations, then run them:

```sh
cargo xtask setup mutants
cargo xtask mutants --list
cargo xtask mutants
```

Setup builds cargo-mutants with its published lockfile into `.dev-tools`, using the pinned compiler.
The check runs offline in a disposable source copy, not the editing checkout. It uses release units
from Core/Engine and the server's simulation observers. Ignored native tests and Python/client
workloads are not part of this check.

[.cargo/mutants.toml](../.cargo/mutants.toml) intentionally selects only cancellation charge
transfer, last-reader release, retired-credit rejection and namespace-fence release. Review `--list`
when changing that selection. The command doesn't accept arbitrary scope or in-place overrides.

Read `.build/mutants.out/missed.txt` and the tool's `outcomes.json` and per-mutation logs.
Cargo-mutants keeps the previous output as `mutants.out.old`, replacing any older copy. A surviving
mutation is a lead to investigate, not automatically a bug or permission to exclude it. Strengthen
the owning assertions when observable incorrect behavior survives. Passing establishes only that the
selected generated mistakes were detected, not exhaustive correctness. Uncompilable mutations are
inconclusive, and timeouts need separate inspection. Inspect representative caught failures too: a
production assertion detecting corruption and an independent oracle observing wrong ownership or
values provide different evidence.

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

Rust owns accounting and settlement checks. Native Rust is the test boundary for filesystem,
descriptor and partial-I/O behavior. When real workers are implemented, their failure and shutdown
checks must also run at this boundary. Those worker tests are not current coverage. See
[implementation and qualification status](DESIGN.md#implementation-and-qualification-status).

Python observes released clients, executable/deployment boundaries, retained artifacts and
measurements. Prefer the smallest test owner that can establish the guarantee. A property library is
useful when it improves history generation or failure reduction.

Retain raw qualification observations once and derive summaries from them. Expected answers must be
specified independently, without calling production helpers to obtain them.

<a id="guarantee-map"></a>

## Coverage by guarantee

### Capacity and identity checks

Tests vary entry, upload and byte limits independently at capacities 1, 2 and 4. They exercise byte
boundaries, generation retirement and request-identity exhaustion. A failed Core admission must not
leave partially claimed records. Identity tests check distinct Rust types and stale rejection after
entry, upload and reader reuse. Inspection checks page/transfer bounds and leaves the complete Core
state unchanged.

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
- Held rename completions block conflicting read-open, eviction and admission until application. Old
  reader descriptors remain pinned through replacement. Lost outcomes retain ownership rather than
  taking the observed-failure path.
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
- Hold open/unlink results before application and challenge replacement, eviction and admission.
  Already-open reads can proceed while namespace work is fenced. Replacement keeps old pins charged.
- Preserve partial read progress before error/EOF. Reject failed complete verification before
  streaming. Duplicate or late receipts cannot alter reused owners.
- Reconstruct eviction crash windows from the physical namespace. Lost outcomes retain their
  namespace fence and charge instead of becoming failed-unlink retries.
- Negative controls conserve reported totals while releasing an unapplied buffer/credit or fence.
  Independent observations must reject those forged records.

Native read/eviction histories use the real adapter and observe descriptor identity, closure,
retired charges, successful and failed unlink, backpressure and healthy progress. The existing
executable pressure, corruption, restart and post-header EOF cases remain required. None of these
checks establishes real worker-thread scheduling or shutdown.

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

### Capture a checkpoint

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

Each checkpoint has a specific observation:

- `reservation_released`: reservation is zero, while 58 bytes remain charged as garbage.
- `slot_reused`: the same upload slot now has a different generation.
- `stale_rejected`: old progress was rejected and the replacement's written position remains zero.
- `complete`: reservation is zero, stored bytes are 68 and one stale notification was rejected.

<a id="reproduce-the-same-history"></a>

### Replay identity and arguments

The random scheduler also stops at a requested event prefix. Asking for N+1 reruns the history from
the beginning and executes one event beyond N. A bookmark binds source SHA-256, compiler, target,
configuration, the two-value initial store, scheduler version, seed and prefix. Version 4 uses
source-owned SplitMix64 with an FNV semantic signature. It includes owned upload lifecycle jobs and
the shared namespace fence, which changes which scheduled operations can proceed. Refactors must
preserve operation choice order, coverage bits and RNG draw order.

Before seeded execution, both the CLI and seeded tests flush a `simulation-reproduction` JSON record
to stderr. It includes source SHA-256, an executable file digest, compiler, target, build profile,
optimization level, encoded Rust flags, debug-assertion setting, model/operation limits, initial
state, scheduler version, seed and requested event prefix. The record survives a later assertion
panic without changing scheduler choices or the final stdout capture format. A file-read or output
failure prevents execution.

Run from an owned, stationary artifact. Do not rebuild, overwrite or replace its executable file
from process launch through replay. `executable_file_sha256` hashes the file at `current_exe()` and
is cached per process. The record names this caller obligation as
`executable_file_assumption: "unchanged_since_launch"`. It does not establish the loaded-image
identity if the pathname was replaced, including on macOS. The executable test uses its own copy,
checks the digest before launch and after exit, and never modifies that copy during execution.

A returned simulation error also produces a failed stdout capture and nonzero exit. A panic can
prevent that final capture. Save both stdout and stderr, not just the seed, and retain the matching
source and executable. Invalid arguments or output failure can prevent a complete record. For a
longer history:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

The defaults are `--seed 1 --events 1000 --debug-stage complete`. Flags can appear in any order.
Repeated or unknown flags, missing values and event counts above one million are rejected. A capture
is a record for replay from the beginning. It contains neither enough state to restore the simulator
nor a way to roll back a live process.

To locate a failure, rerun the recorded source, executable and seed with shorter `--events`
prefixes. Narrow the passing/failing boundary, then inspect adjacent prefixes and preserve the
important history as a fixed regression at its owning boundary. A general history shrinker needs a
demonstrated case that prefix replay cannot resolve. Do not silently change the scheduler or
regenerate an expected snapshot to make a failure disappear.

<a id="keep-the-expected-snapshot-independent"></a>

### Expected cancellation snapshot

`crates/kuna-server/src/snapshots/cancel_reuse.json` records the reviewed expected result for this
history. There is no automatic update command. Change the snapshot when expected behavior changes,
not when private layout changes or the implementation fails to match it.

<a id="test-production-coordination-in-the-simulator"></a>

## Simulation contract

The simulator must call production Engine coordination and settlement as well as Core. Its own work
is scheduling, RNG, modeled execution and the complete namespace. It must not reproduce Engine's
operation lifecycle, credit accounting or namespace fences in another coordinator.

The [operation histories](#coverage-by-guarantee) use owned Engine jobs and completions, not
synchronous compatibility mutation methods. The random driver's semantic version oracle remains
independent of the fixed read histories' modeled bytes and digest fixtures.

Keep the proof layers distinct:

- **Semantic expectations:** the seeded model specifies values, progress, pins and charges from its
  own history. Fixed read histories use independently specified literal bytes and digest vectors.
  `audit_core_records` additionally checks consistency among production records. That audit is not
  an independent semantic oracle.
- **Controlled production execution:** modeled descriptors and syscall outcomes drive real Engine
  preparation, submission, execution and application. This exercises the production owner without
  reproducing its coordinator, but does not establish filesystem behavior.
- **Fixed held-result histories:** upload and read cases explicitly expect Preparing, Queued,
  Executing and AwaitingApplication owners. They retain results before application and challenge
  early credit, buffer, pin or fence release. The fixed cancellation history also preserves its
  reviewed Core semantic snapshot.
- **Native observations:** real files, bytes, inodes and descriptor lifetimes test the adapter's
  physical obligations under controlled syscall outcomes. The ordinary executable has separate wire,
  restart and storage tests.
- **Real workers:** concurrent scheduling, completion delivery, fatal failure, store-lock retention
  and shutdown remain unimplemented and unqualified.

Receiving a completion is not enough to make its resources available. The layers above test that
rule at different boundaries, not with interchangeable evidence.

In [seeded.rs](../crates/kuna-server/src/simulation/seeded.rs), `History::check` requires the
execution resource kind implied by each `Model.pending` record: no owner for an absent record, one
private file for idle intent, one write job for pending writes or one publication job for pending
publication. `Model::check_credits` derives expected queued writes and publications from that same
semantic pending intent, not the execution inventory. Writes hold a transfer buffer. Publications do
not. Cancellation retains the resource kind implied by still-pending I/O.

Owner-local negative controls reject missing, extra and misclassified publication owners, including
a queued publication where the model expects an idle private file. A publication/private-file swap
must fail even when aggregate counts and private bytes match. Separate forged credit captures keep
totals balanced while releasing or adding a publication credit, or assigning it a transfer buffer.
These checks establish after-event ownership under the seeded scheduler's atomic rename/application
boundary. The fixed held-result histories remain necessary.

<a id="check-values-and-resource-owners"></a>

### Values and resource owners

The independent oracle contract requires complete values, versioned pins, namespace state and
expected owners, charges and pending operations, not production pools or eviction choices. The
seeded checks derive the following from the oracle's own state after every event:

- One upload owner for each private entry and at most one live value for each key.
- The exact resource kind per pending upload and the corresponding credit and buffer owners.
- Matching model pins and Core readers, including generation and stable entry identity.
- Complete reservation/live/retired/garbage charges and the resource inequality.
- The values lookup and pinned reads are expected to return.

These checks must not depend on production counters or assertions. Production assertions still catch
impossible internal relationships, but the oracle must find a defect even if none fires. Negative
controls must challenge its observations, not just provoke a panic. Preserve important fixed
schedules and semantic snapshots of values, owners, charges and pending work. Pool layout is not a
snapshot contract.

<a id="exercise-failure-overlap-and-healthy-progress"></a>

### Failure, overlap and healthy progress

The scheduler issues writes separately from delivering completions. It can split or duplicate a
completion, cancel pending work, deliver stale outcomes after reuse, fail writes or renames, hold
readers through replacement or eviction, and restart from the modeled complete namespace.

Histories start with two specified complete values, so reads and eviction don't depend on a new
upload succeeding. Two hot keys, long-held readers and a four-entry pool create overlap and metadata
pressure. Separate byte properties exercise reservation pressure. Fault-heavy intervals alternate
with healthy ones.

The fixed run repeats 32 seeds of 1,000 events exactly. All 13 operation classes and these six
overlaps must execute:

- Cancellation with pending I/O.
- Stale completion after reuse.
- Failed publication.
- Replacement with a pinned reader.
- Metadata exhaustion.
- Failed write after a partial write.

Keep this fixed set in routine CI. Longer campaigns are opt-in or separately budgeted. When release
guards or overflow behavior change, also exercise a short declared seed set with the optimized
executable, for example seeds 0, 7 and 19 at 1,000 events using `cargo xtask explore`. Preserve each
run's stdout and stderr. Coverage and targeted mutation remain diagnostics without percentage gates.

Every semantic counter must be nonzero across the fixed seeds. Healthy-window publications also have
a separate counter. Publishing in a fault-only interval must not advance it. The seeded test checks
that distinction with a fault-only interval that really publishes. This counter stays internal,
outside replay JSON. The [observer negative controls](#negative-controls-for-the-observers) check
wrong values and unowned pins.

<a id="keep-the-progress-assumptions-explicit"></a>

### Progress assumptions

Progress depends on I/O completing, cleanup retries continuing, readers releasing and enabled
operations being selected. Permanent faults or pins can prevent admission. A bounded history is
neither an exhaustive state search nor a promise that every request finishes. Native tests still
have to observe rename, reader lifetimes and cleanup on real storage.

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

[Experiments](testing/measurements.md#run-an-experiment) have separate explicit commands. There is
no implicit `all` selection. `qualify --output DIR` replaces `fast`; `tests/linux.sh` and the old
lane aliases are retired. Use xtask for assembled runs. Individual scenario modules can still run
directly in a prepared fixture, without forwarding scripts.

<a id="read-the-run-summary"></a>

### Run summaries

Open `summary.json` first. It records ordered suite selection, source-manifest/binary digests, phase
results, verification status, elapsed times and log paths. Progress is also printed to stdout, while
replay captures stay separate from stderr.

Each suite keeps its existing formats under a child directory such as `client/`, `reuse/` or
`history/`. Direct client completions are `client/direct/repeat-N/client-completed.json`. Reuse
completion is `reuse/reuse/completed.json`.

Success requires every selected workload and its retained-evidence check to pass. A killed runner
may leave a summary marked `running`. The directory retains the tested executable, identities and
derived `verification.json`. The verifier checks observations independently rather than trusting
that report. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are optional unverified caller labels. Offline
`tests/test_linux.py` exercises orchestration with fake commands.

<a id="tooling-ownership"></a>
<a id="where-the-qualification-tools-live"></a>

### Tooling responsibilities

The standard-library package `tests/kuna_tooling/` holds the maintained tools. `run.py` prepares
runs, selects suites, isolates output roots and reports phases. `ripgrep_profile.py` owns client
profile preparation, including source revisions, lockfile checks, tool pins and fixture paths.
History selects its revision/churn sequence, while the profile prepares and validates each selected
revision using an explicit source root, not the coordinator's current directory. Execution receives
its prepared source root and environment explicitly. Common coordination does not infer a workload's
checkout layout or compiler version. `cli.py` parses developer commands. xtask forwards to
`tests/tooling.py`. Shell setup scripts provision pinned tools and dependencies, not scenarios.

`server.py` supplies the reusable loopback process fixture outside executable tests.
`client_command.py` owns transient client command sessions, process-window sampling and group
retirement on failure. `sccache.py` owns the concrete client environment, socket-based process
identity, write settlement and daemon retirement. Neither imports workload scenarios. This keeps
command cancellation separate from stopping the longer-lived client daemon, without requiring a
workload coordinator to obtain those mechanisms. `client_fixture.py` composes those owners with
loopback resources and command records. Callers choose the backend destination and client socket
before startup. Both reuse workers receive the same backend destination during construction, rather
than changing a fixture and its proxy separately. Session configuration stays fixed while each build
or probe receives its own compiler-environment copy. History passes its selected Rust flags per
build, so a variant cannot change the next operation's baseline. `ripgrep.py` owns Cargo builds and
independent search-output controls. `compiler_probe.py` owns the tiny Rust probe and can run without
ripgrep or client conformance. Client conformance, reuse, history and lookup compose only the
workloads they use. Scenarios own fault ordering rather than embedding it in a workload.
`lookup_proxy.py` belongs only to the lookup investigation. It reuses trace transport and redacted
request observations, but owns stall arming, release and handler retirement. The shared proxy has no
lookup-stall policy. Native checks collect `test_trace_proxy.py` and `test_lookup_proxy.py`
separately. `measurement.py` owns shared resource, store and compiler-output observations, JSON
writing and measurement identities without importing workload scenarios. History and benchmark
modules own their experiments. `history_inputs.py` describes the revision/churn sequence for both
execution and independent acceptance, without producer logic or expected outcomes.

`evidence_files.py` owns bounded stationary reads. `evidence_identity.py` binds source, executable,
measurement and replay identities. Capability-specific acceptance lives in `client_evidence.py`,
`reuse_evidence.py`, `history_evidence.py` and `benchmark_evidence.py`, without importing producers.
`verify_evidence.py` composes these checks and independently specifies the assembled phase
inventory. The matching `test_*_evidence.py` files exercise each acceptance owner using separate
synthetic fixtures. Each capability supplies explicit record-writer functions over the shared
source/identity test fixture. `test_evidence.py` calls those writers directly to assemble selection
and neighboring-suite isolation cases, without capability fixture inheritance.
`test_files_evidence.py` checks the reader without workload fixtures. `ci` collects these offline
tests explicitly, while coverage's existing `test_*.py` discovery includes them too. `source.py`
owns the shared source inventory.

Dispatch must not supply expected responses or success criteria. Scenarios select their measurements
and workloads. Retain each raw observation once and derive summaries from it. The
[history layout](testing/measurements.md#retention-records-and-limits) keeps build results separate
from store observations and shared reference workloads.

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

## Qualification limits

Keep the limits relevant to a result attached to that result:

- **Deployment:** TLS, method authorization, Unix-socket/storage permissions, protected
  inspection/readiness and the assembled installed journey still need testing. See the
  [implementation status](DESIGN.md#implementation-and-qualification-status) and
  [selected access boundary](DESIGN.md#selected-remote-access-boundary).
- **Runtime:** owned upload/read/eviction and namespace-fence coverage does not qualify real worker
  delivery, fatal failure, store-lock retention or shutdown. Seeded after-event ownership checks do
  not cover the held-result phases exercised by fixed histories.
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
