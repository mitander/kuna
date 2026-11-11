# Testing

The simulator checks values and owners after cancellation. Native tests observe real files,
descriptors and worker delivery. Client trials establish whether a build gets correct output and
useful reuse. None of those boundaries substitutes for the others.

Run commands from the repository root after [setup](DEVELOPMENT.md#setup).

- [Choose checks for a change](#required-checks-for-a-change) and
  [run local commands](DEVELOPMENT.md#edit-and-check).
- [Understand test boundaries](#test-boundaries) and [interpret coverage](#coverage-by-guarantee).
- [Request hosted qualification](#hosted-ci) or [run Linux qualification](#run-linux-qualification).
- [Test an existing binary or installed archive](testing/service-qualification.md#test-an-existing-binary)
  or
  [exercise protected access](testing/service-qualification.md#exercise-protected-tls-and-unix-access).

## Required checks for a change

| Change                                                          | Required checks                                                                                                                                                                                      |
| --------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ordinary code or documentation                                  | `cargo xtask ci`                                                                                                                                                                                     |
| Mutation selection or command                                   | `ci` and `cargo xtask mutants`                                                                                                                                                                       |
| File/socket work or cross-cutting runtime behavior              | `ci` and `cargo xtask native`                                                                                                                                                                        |
| Client recipe, journey, output collection or acceptance         | `ci`, `native` and the complete Linux client journey                                                                                                                                                 |
| Benchmark workload, measurement or acceptance                   | `ci`, `native` and the applicable complete Linux benchmark run                                                                                                                                       |
| Protected proxy, transport or roles                             | `ci`, `native`, independent review and the applicable [protected transport and writer/reader checks](testing/service-qualification.md#exercise-protected-tls-and-unix-access)                        |
| Shared fixture execution or cleanup                             | `ci`, `native` and the affected maintained client, benchmark or protected runs                                                                                                                       |
| Exact-artifact behavior                                         | `ci`, `native` and applicable finished-artifact Linux runs                                                                                                                                           |
| Qualification acceptance                                        | `ci`, `native`, applicable finished-source Linux runs and independent read-only oracle/evidence/input-boundary review. See [acceptance changes](testing/evidence.md#change-acceptance).              |
| Recovery, publication, access control or hostile-input handling | The applicable checks above, plus independent read-only review                                                                                                                                       |
| An existing binary or installed package                         | [Test that artifact](testing/service-qualification.md#test-an-existing-binary) without rebuilding it. Run the applicable Linux checks and use an authorized disposable environment for installation. |

Use focused checks while editing, then finish with the required checks on the finished inputs. Check
that test filters actually ran tests. Missing required checks or review leaves work incomplete.
[Development](DEVELOPMENT.md#edit-and-check) describes the deterministic gate and focused commands.

Release support also needs the claimed client/service profile's correctness, access, lifecycle and
workflow evidence. Comparisons inform recommendations, not release acceptance. sccache profile and
capacity qualification is [paused](DESIGN.md#workflow-feasibility-decision) pending a credible
whole-build outage bound. The standalone artifact API qualifies independently with a reproducible
byte-storage consumer. It needs no application producer. Application applicability and fallback
qualify at their own boundary.

## Runs, suites and CI lanes

A **suite** selects the client journey or HTTP benchmark. A **run** prepares an executable, performs
common checks and replay, executes selected work and checks its observations before success. A
hosted **CI lane** executes that run and retains its outputs. The client lane contains one
two-worker journey, not separately complete client/reuse campaigns.

A pass covers the selected work, not unselected suites, an installed service or a performance win.
[Qualification observations](testing/evidence.md) distinguishes executing acceptance from saved
reports and command outcomes.

## Maintained qualification scope

Keep correctness qualification at the boundary that can observe the guarantee. Retain measurements
when they inform a named engineering decision, not as implied performance acceptance. A completed
investigation can remain source-bound evidence without becoming a permanent current-format gate.

| Work                                            | Guarantee or question and consumer                                                                                           | Recurrence trigger                                                              | Observation owner                                                                                                                                                                                  |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Units, simulation, native and executable checks | Publication, recovery, resource ownership and progress for server changes                                                    | The change-to-check table above                                                 | [Test boundaries](#test-boundaries)                                                                                                                                                                |
| Client journey                                  | Released sccache interoperability, complete worker-local outputs and real simultaneous startup for client/server maintainers | Client recipe, wire or exact-artifact changes, or requested Linux qualification | [Client qualification](testing/client-qualification.md), `client.py` and its live independent observer                                                                                             |
| Protected access                                | Actual TLS/Unix roles, transport, local bypass protection and client behavior for access maintainers and operators           | Access policy, proxy, transport or permission changes                           | [Access checks](testing/service-qualification.md#exercise-protected-tls-and-unix-access), `transport_cases.py`, `test_protected_access.py`, `protected_client.py` and `test_access_permissions.py` |
| HTTP benchmark                                  | Transfer, pressure and inspection costs, informing worker/I/O/admission and inspection choices                               | A relevant performance comparison or requested full Linux qualification         | [HTTP workloads](testing/measurements.md#http-workloads), `benchmark.py`                                                                                                                           |

The first three rows are maintained correctness/component qualification. HTTP benchmarks remain
recurring development measurements without a numerical speed threshold or new release gate.

The optional
[operator diagnosis exercise](testing/service-qualification.md#operator-diagnosis-exercise) and
[coverage/mutation diagnostics](#optional-diagnostics) retain their existing opt-in scope.

## Development commands

Use [Development](DEVELOPMENT.md) for setup, formatting, `ci`, focused checks and `native`.

## Optional diagnostics

[Coverage and mutation testing](testing/diagnostics.md) investigate test gaps. They are opt-in and
do not replace `ci` or `native`. The reference owns tool setup, collection controls, mutation
selection and report interpretation.

## Hosted CI

The [Checks workflow](../.github/workflows/check.yml) runs `ci` and `native` on Ubuntu and macOS,
with a release-executable replay between them, on pushes and pull requests. A local commit starts
nothing. On failure, each ordinary job retains the last 1 MiB of available combined check logs,
replay stderr and replay JSON for seven days as `check-failure-OS-ATTEMPT`. The reproduction record
precedes seeded execution, so it can survive an assertion panic. Early setup failure may leave only
workflow logs. Preserve the full log when a retained tail is insufficient.

The manual [Optional coverage workflow](../.github/workflows/coverage.yml) runs Linux coverage
without requesting qualification. Its seven-day `coverage-linux-ATTEMPT` artifact contains
`rust/html/index.html`, `python/html/index.html` and failure logs. It requires no external coverage
service and is not an ordinary-check prerequisite.

### Request Linux qualification

Changed qualification owners select their unprivileged Linux lanes automatically. The finite path
mapping lives in `tests/kuna_tooling/qualification_selection.py`, following the change-to-check
table above:

| Changed owner                                                                              | Selected lanes                                        |
| ------------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| Client recipe, journey, output observer or pinned setup                                    | Client and protected, which consumes the same journey |
| Benchmark workload or observer                                                             | Benchmark                                             |
| Protected profile, rendering, transport cases or tools                                     | Protected transport and writer/reader journey         |
| Shared execution, measurement/identity, evidence, cleanup, workflow or xtask orchestration | Client, benchmark and protected                       |

Controls follow their owning consumer. Deletions and both sides of renames participate. Ordinary
unrelated Markdown, private guards, model-only changes and optional coverage retain ordinary checks.
Paths cannot classify every semantic change. Review still selects applicable qualification for
procedure, invariant, production wire and exact-artifact changes. Benchmark numbers remain decision
measurements, not numerical release-performance thresholds.

Privileged separate-identity guest checks, installed-service qualification and release work remain
separately authorized and outside these lanes. A protected lane passes only the same-user TLS/Unix
transport and writer/reader checks. It cannot establish local bypass protection.

Start the tip commit's subject with the case-sensitive reserved prefix `qualify:`:

```text
engine: clarify worker names
qualify: change engine write ordering
```

Only the second subject explicitly requests both complete client and benchmark workloads. Changed
protected owners add the protected lane. `qualify:` is an exception to component-oriented subjects,
not a release declaration. Subject selection ignores commit bodies and earlier subjects, but changed
paths cover the full comparison range.

Manual **Run workflow** dispatch, new branch refs and tags conservatively request all three
unprivileged lanes because they have no useful incremental comparison base. This does not request
privileged guest or installed-service work.

### Selection and checked source

Pull requests select from the PR head subject and compare the event's base commit with GitHub's
normal merge checkout. The selector verifies that checkout's base/head parents, so selection and
execution cover the proposed combined source. Pushes compare the event's before commit with the
checked tip, including multi-commit and force-push ranges. Selection fetches full history. Missing
comparison objects, mismatched identities and unsupported events fail selection rather than select
ordinary-only work. No API file-list truncation or rename heuristic determines ownership.

These identities follow GitHub's
[event contracts](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
and the pinned [checkout action](https://github.com/actions/checkout/tree/v4.2.2). After both
ordinary jobs pass, selected Linux lanes run in parallel from fresh normal checkouts. Each prepares
and checks its own executable, runs complete maintained workloads and checks live independent
observations before reporting success. The protected lane explicitly provisions checksum-pinned
nginx and distribution-verified htpasswd into an owned directory, without sudo, service installation
or system trust changes. Missing tools, empty suites and skipped transport tests fail qualification.
Source manifests include workflow inputs. No cached pass or another job's binary substitutes for
execution. There is no separate post-run saved-report verifier.

### Required checks and artifacts

`Required checks` always evaluates ordinary checks, selection and each of the three qualification
jobs. A selected job must succeed. An unselected job must be skipped. Missing selection outputs,
missing jobs, failures, cancellations and unexpected skips cannot pass. Coverage remains optional.

Branch rules must separately require this aggregate before it can enforce merge policy. The workflow
does not configure those rules. Offline controls and a workflow definition do not establish hosted
selection, job dependencies or aggregation. Observe selected and unselected runs and a controlled
required-lane failure before claiming that wiring works.

Required Linux evidence must cover the source to merge and complete before merge or a qualification
claim. An authorized local commit may precede it. Later source changes need another request. Hosted
lanes are source-built loopback checks, not installed-service qualification.

Linux jobs retain results and failure logs for seven days as `linux-qualification-SUITE-ATTEMPT`.
Early failures may leave only workflow logs. A new run on the same ref cancels superseded pipelines.
Automatic and explicit selection use full workloads, not smaller versions.

## Test boundaries

A correct response can still leak a descriptor or release storage too early. Observe the resource
that could fail, not just the response. Use the smallest owner that can establish the guarantee:

| Boundary                    | Owner                                                                                                                                  | What it establishes                                                                                     |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Deterministic units         | Inline `unit_` tests                                                                                                                   | Parsing, arithmetic, capacity/generation edges, literal encodings and buffer bounds                     |
| Modeled histories           | [simulation](../crates/kuna-server/src/simulation.rs)                                                                                  | Production Engine/Core transitions against independent values, pins, charges and operation owners       |
| Native adapter and executor | [native tests](../crates/kuna-server/src/server/native_tests.rs), [executor tests](../crates/kuna-server/src/executor/native_tests.rs) | Real bytes, inodes, descriptors, partial I/O and thread/return transport under controlled faults        |
| Integrated serving          | [worker tests](../crates/kuna-server/src/server/native_tests/workers.rs)                                                               | Actual listener, poll loop and workers, including disconnect, passive settlement, drain and fatal paths |
| Executable                  | [test_server.py](../tests/test_server.py)                                                                                              | Wire behavior, storage protection, locking, corruption, pressure and kill/restart recovery              |
| Released client             | [client.py](../tests/kuna_tooling/client.py)                                                                                           | Compiler reuse, fallback observations and independently correct output                                  |
| Measurements                | [benchmark.py](../tests/kuna_tooling/benchmark.py)                                                                                     | Matched workload outcomes and costs, not production scalability                                         |

Units, simulation and the offline tooling observers in `tests/offline/` run in `ci`. Ignored native
Rust tests and executable/socket checks run through `native`. Adapter-phase fixtures queue the same
executor events and use production completion routing. Integrated tests use real threads. Neither
duplicates the coordinator or requires wider internal visibility.

Retain raw observations once and derive summaries. Expected values and ownership must be specified
independently of production answers. [Style](../STYLE.md#tests-and-review) owns that separation.
Detailed schedules and assertions live in the tests.

### Extend an existing boundary

Keep one production coordinator and several observation boundaries, not one harness per feature.
Generated histories discover ordering combinations through Engine. Fixed regressions specify the
important schedules and literal bytes/digests. Native tests establish filesystem and worker facts.
The released-client journey establishes interoperability and independently correct outputs. Add an
observation where a guarantee crosses a boundary, not a copy of the scenario at every layer.

| Change                           | Extension path                                                                                                                                                                                                                                                                      | Completion evidence                                                                                                                                                                                                           |
| -------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Lifecycle or settlement          | Extend `simulation/seeded.rs` scheduling, modeled execution and independent intents together. Split an interval when other work can observe different ownership before and after it. Keep a fixed schedule for a discovered failure or an interval too rare for bounded generation. | Per-event values and exact pin/credit/buffer/fence owners, reached overlap counters and a fair per-history settlement tail with fresh useful work. Add native file/descriptor or worker observations when those facts change. |
| Wire or literal storage encoding | Extend protocol/encoder units with literal fixtures and `tests/test_server.py` through its existing daemon. Add controlled adapter faults or integrated worker tests only for hidden physical intervals.                                                                            | Exact statuses, framing and bytes, corruption/truncation rejection, unchanged protected data and eventual physical settlement as applicable. Run affected client/access consumers when compatibility changes.                 |
| Client recipe or journey         | Change the existing scenario in `client.py`, collection in the affected workload/proxy, and independent expectations in `client_evidence.py`. Extend offline omission/wrong-output controls. Reuse `ClientFixture` and `FixtureResources`.                                          | The complete live journey, worker-local uncached output inventories, actual startup traffic, fault observations and process retirement before completion. No new saved-report checker or suite format.                        |

Changing both driver and oracle is deliberate: the driver supplies events, not the required-work
inventory or expected result. Share input configuration, transport and cleanup mechanisms. Do not
derive expected artifact counts, charge constants, values or owner lifetimes from candidate output.
Observer controls must detect plausible wrong behavior even when production assertions do not fire.
A separate implementation mutation can establish path reachability. An unexercised control is not a
pass, and a production guard firing is not independent semantic detection.

#### Why these boundaries remain

Delayed publication exposed a gap in generated exploration. Extending the existing scheduler,
execution model, oracle, coverage counters and settlement tail covered that interval without a new
command or second coordinator. The [simulation contract](testing/simulation.md#simulation-contract)
defines retained job/completion ownership, closing-reader overlap and fair settlement. Fixed
literal-byte/digest, lost-outcome and native descriptor histories still establish facts that
semantic versions and a successful recovery tail cannot.

Client trials need actual startup traffic, complete worker-local outputs, interrupted-upload
invisibility, observed physical cleanup before repair and owned-process retirement. The
[client journey](testing/client-qualification.md#one-two-worker-journey) and
[evidence reference](testing/evidence.md#maintained-evidence-checks) specify their observations and
independent controls. Neither simulation nor client statistics can replace those physical checks.

A unified native/executable/client driver could share process and HTTP mechanics, but would still
need literal native descriptor tests, production worker routing, client-required work and
independent output expectations. It has not demonstrated a complete remaining responsibility it
could retire. A whole-server simulator would add HTTP, worker and process models without
establishing their physical facts. Keep the shared fixtures and extend existing histories rather
than add a driver protocol or port a verifier. The retained costs are fixed physical schedules,
separate client expectations and occasional multi-boundary edits. Revisit consolidation when it can
remove a named owner without withdrawing evidence, not merely reduce files or unify implementation
language.

## Coverage by guarantee

### Artifact contract evidence

The [client contract](DESIGN.md#artifact-and-client-contract) separates byte storage from artifact
applicability. This map identifies observations and their limits, not a record of completed runs.

| Guarantee                            | Independent observation                                                                                         | Limit or required control                                                                                            |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| Identity and applicability           | Protocol checks key spelling. Client trials compare exact source/recipe output with an uncached reference.      | Intact bytes for the wrong source, recipe, scope or envelope version must fail client validation.                    |
| Complete publication and replacement | Held-result histories and native tests compare private/final bytes and pinned old descriptors.                  | Partial uploads never become hits. Wrong values and early fence release must fail even when totals balance.          |
| Stored-byte integrity                | Native/executable tests mutate independently prepared envelopes/bodies and truncate delivery after headers.     | Corruption fails before 200. Clients still require complete delivery and artifact applicability.                     |
| Resource bounds                      | Units, fixed histories and native tests compare independent charges, pins, credits, buffers and physical files. | Wrong owners and early availability must fail. Logical counters do not establish RSS or physical disk headroom.      |
| Cancellation and unknown outcomes    | Held results, descriptor observations and fatal-process tests follow work after its request ends.               | Lost outcomes cannot become failed I/O or free capacity. Installed lock retention still needs assembled-route proof. |
| Cache loss and restart               | Executable kill/restart tests compare complete values and protect unknown data.                                 | Bad retained digests cannot become hits. Clients must tolerate cache loss. No power-loss durability is established.  |
| Outage cost                          | Matched healthy, absent, stalled and recovered client trials compare output and whole-operation cost.           | Renewed request timeouts, watchdog assistance and lost replies labelled failure cannot establish bounded fallback.   |

Installed profiles must repeat the relevant server/client guarantees through their actual route,
including physical resource and lifecycle observations.

### Artifact and client qualification

[Artifact qualification](testing/artifact-qualification.md) specifies the standalone API's
[final criteria](testing/artifact-qualification.md#standalone-final-qualification-criteria) and
[selected-client requirements](testing/artifact-qualification.md#qualify-a-selected-artifact-client).
Byte-storage qualification does not establish application applicability or useful reuse. Each
application qualifies those separately, including bounded fallback and its installed route.

### Protocol, storage and identity

Units vary byte, entry, upload and reader limits independently, check nonwrapping identities and
stale rejection after slot reuse, and compare complete literal encodings. Inspection is bounded,
redacted and nonmutating. Executable tests observe actual files and responses through interrupted
uploads, pinned replacement, eviction failure, corruption, post-header EOF and restart. Startup
protects unknown/unowned data, enforces the lock and validates settings before recovery or binding.
WebDAV discovery is parsed independently and must not change metadata.

Adapter injections cover enumeration, envelope, partial-write, rename and unlink failures. They run
inside Rust test binaries, not production fault endpoints, and do not establish arbitrary
kernel-induced failures in the executable.

### Pressure admission

Core/Engine units check bounded multi-victim reclamation and cancellation. The native
[admission histories](../crates/kuna-server/src/server/native_tests/workers/admission.rs) hold
unlink before execution and before result application. Reads and already-reserved uploads must
progress while newcomers cannot spend claimed capacity. Executable tests observe successful
multi-victim admission, surviving literal values, physical sizes and full settlement. These are
bounded correctness/progress checks, not sustained capacity or tail-latency qualification.

### Owned operations and namespace ordering

Fixed [upload](../crates/kuna-server/src/simulation/operations.rs),
[read](../crates/kuna-server/src/simulation/reads.rs) and
[namespace](../crates/kuna-server/src/simulation/namespace.rs) histories stop between preparation,
submission, physical execution, notification and application. They independently specify partial
progress, generations, pins, credits, buffers, fences and charges through cancellation, reuse,
rejection and lost outcomes. Native adapter histories add real descriptor/inode and byte
observations, failed cleanup and healthy retry.

The seeded scheduler also holds publication and read-close completions before notification and
application, interleaving competing and unrelated-key work. Every recoverable prefix must settle its
temporary obligations within a declared fair tail and admit/read/close a fresh value. Generated
negative controls challenge early pin/fence/credit release, wrong close incarnations and missing
close/cleanup settlement. These semantic value/owner checks do not replace fixed literal-byte/digest
or unknown-outcome histories, native descriptors or actual filesystem recovery. See the
[simulation contract](testing/simulation.md#simulation-contract).

### Native executor protocol

[Executor tests](../crates/kuna-server/src/executor/native_tests.rs) use real threads and owned
files to check bounded submission/returns, partial startup failure, suppressed/saturated wakes,
partial I/O, panic and endpoint loss. Physical effects are observed separately from owner-applied
notifications. Jobs and returned descriptors must retain the store lock until retirement. These
checks establish executor transport, not HTTP scheduling or installed lifecycle behavior.

### Integrated worker driver

The [worker histories](../crates/kuna-server/src/server/native_tests/workers.rs) hold physical work
or return delivery while unrelated HTTP requests progress. They observe cancellation/slot reuse,
off-owner closure, retained pins and charges, passive cleanup without new traffic, and drain before
lock release and worker joins. A held read-open also checks same-key GET deferral, deadline and
disconnect retirement before preparation, unrelated-key progress and exact bytes after settlement.
Isolated child processes check abort before owner unwind on internal fatal paths. The executable
also observes passive removal without inspection traffic at small and larger entry counts.

[Operator histories](../crates/kuna-server/src/server/native_tests/workers/operator.rs) require
inspection within a one-second native observation allowance under full data slots or exhausted
credits, without mutating Core or releasing data obligations. Drain must report `draining`.
[Socket tests](../crates/kuna-server/src/server/operator/native_tests.rs) observe physically blocked
output and trickled headers expiring at the absolute acceptance deadline while data work continues.
The protected route has a separate
[TLS saturation check](testing/service-qualification.md#exercise-protected-tls-and-unix-access).
These fixture allowances are not production wall-clock or blocked-syscall cancellation guarantees.

### Negative controls for the observers

Challenge observers with same-length wrong bytes, swapped values, wrong generations, unowned pins
and early credit/buffer/fence release while totals remain balanced. Suppressing cleanup must fail
settlement checks even after credits return. A production assertion firing is not a substitute for
an independent observer detecting the wrong result or owner.

## Inspect an upload after cancellation

A ten-byte upload has acknowledged three bytes and issued a write for the remaining seven. Cancel
it, then reuse its upload slot for a twenty-byte value. The old reservation becomes zero, but its
body plus 48-byte envelope remain 58 bytes of garbage. When the old write completes, its generation
must prevent it from advancing the replacement. Only settled I/O, descriptor closure and successful
cleanup permit that old charge to disappear.

```text
upload slot   cancel → reuse with new generation → reject old progress
old charge    58 bytes retained → settle I/O + cleanup → reap
```

This is a fixed modeled history, not elapsed time. The
[simulation walkthrough](testing/simulation.md#capture-a-checkpoint) gives commands to stop at each
boundary and inspect the independent snapshot.

### Replay and model reference

[Simulation and replay](testing/simulation.md) owns checkpoints, replay identity, expected
snapshots, model assumptions and fixed-history requirements.

## Run Linux qualification

Use a fresh owned Linux x86-64 checkout with rustup, a C linker, Python 3.10+, Node.js 22+, Git,
curl, tar, unzip and SHA-256 tools. Choose a new or empty output directory:

```sh
cargo xtask qualify client --output .build/linux-results
```

The runner provisions tools, runs `ci` and `native` once, retains that executable, replays the same
history twice and prepares the pinned client fixture once. `client` runs one eight-build two-worker
journey with full uncached artifact controls, simultaneous startup and one fault sequence. Its live
observer checks required work and outcomes before completion. The outer runner checks common
identities, selected phases and client completion, not a second client result format.

No suite means common checks/replay only, qualifying no client or experiment. The
[client reference](testing/client-qualification.md#one-two-worker-journey) defines the complete
journey selected by `client`.

[Experiments](testing/measurements.md#run-an-experiment) are separate. There is no implicit `all`.

### Run summaries

Open `summary.json` for selected work, tested source/executable digests, phase status, timings and
logs. Every selected workload and evidence check must pass. A killed runner may leave status
`running`. Client completion is `client/client-completed.json`, written after live acceptance and
owned-process retirement. Benchmark completion is `bench/benchmark-completed.json`, written after
independent live acceptance of every requested repetition and daemon retirement. Schema-version-3
summaries report the single `client-journey` phase after preparation. Worker logs, statistics,
artifact hashes and traces remain under `client/a/` and `client/b/`.

The output retains the executable, identities, raw observations and verification phase status in
`summary.json`. Preserve actual command success separately. Diagnostic files are not independently
recertified after completion. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are caller labels, not verified
identities.

### Tooling responsibilities

[run.py](../tests/kuna_tooling/run.py) selects work and reports phases. Client and benchmark
commands collect observations and apply their own independent checks before completion. The
[evidence reference](testing/evidence.md#maintained-evidence-checks) maps each guarantee to its
observer and offline controls. Its
[fixture-retirement contract](testing/evidence.md#fixture-retirement) covers command, daemon and
proxy lifetimes, retained roots and credential cleanup.

## Testing references

Use these references for client recipes, measurements and observation contracts.

### Client qualification

[Client qualification](testing/client-qualification.md) covers the single two-worker journey,
uncached output controls, retained faults and the unresolved whole-build outage limit.

### Measurements

[Measurements](testing/measurements.md) covers HTTP workloads, the operating-envelope baseline and
timing/resource interpretation.

### Retained evidence

[Qualification observations](testing/evidence.md) owns executing acceptance, source identity, read
limits and interpretation of saved observations. Consistent saved files alone do not prove
execution.

## Test an existing binary

[Service qualification](testing/service-qualification.md#test-an-existing-binary) covers supplied
executables, [installed archives](testing/service-qualification.md#check-an-installed-archive) and
the [first verified compiler reuse](testing/service-qualification.md#first-verified-compiler-reuse)
journey. Test the exact artifact without rebuilding it. Installation requires a separately
authorized disposable environment.

## Exercise protected TLS and Unix access

Access-boundary changes require `ci`, `native`, independent review and all three service checks:

- [Transport and roles](testing/service-qualification.md#transport-and-roles).
- [Released-client journey](testing/service-qualification.md#released-client-journey).
- [Separate local identities](testing/service-qualification.md#check-separate-local-identities),
  using a separately authorized disposable Linux guest.

The [operator diagnosis exercise](testing/service-qualification.md#operator-diagnosis-exercise) is
opt-in, not part of these required checks. The
[service qualification guide](testing/service-qualification.md#exercise-protected-tls-and-unix-access)
owns preparation, commands, observations and limits. [Design](DESIGN.md#proxy-transport-choices)
explains the transport selection.

## Qualification limits

Native thread/poll-loop coverage does not establish arbitrary kernel close failures or cancellation
of permanently blocked calls. Controlled adapter injections and modeled outcomes are not kernel
fault delivery. Protected tests cover their tested TLS/role/isolation and saturation conditions, not
an installed assembly or authentication floods. A real second artifact producer is still
unqualified.

Current evidence also excludes power loss, network filesystems, hostile local writers, general
WebDAV, multihost/WAN behavior and arbitrary fresh-worker reuse. The worker-root profile neither
normalizes Rust keys nor promises cross-root reuse. See
[release requirements](DESIGN.md#installed-service-qualification) for the remaining installed/client
obligations.
