# Testing

The simulator checks values and owners after cancellation. Native tests observe real files,
descriptors and worker delivery. Client trials establish whether a build gets correct output and
useful reuse. None of those boundaries substitutes for the others.

Run commands from the repository root after [setup](DEVELOPMENT.md#setup).

<a id="ordinary-completion-and-targeted-lanes"></a>

## Required checks for a change

| Change                                                          | Required checks                                                                                                                                                                         |
| --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ordinary code or documentation                                  | `cargo xtask ci`                                                                                                                                                                        |
| Mutation selection or command                                   | `ci` and `cargo xtask mutants`                                                                                                                                                          |
| File/socket work or cross-cutting runtime behavior              | `ci` and `cargo xtask native`                                                                                                                                                           |
| Client recipe, journey, output collection or acceptance         | `ci`, `native` and the complete Linux client journey                                                                                                                                    |
| Benchmark workload, measurement or acceptance                   | `ci`, `native` and the applicable complete Linux benchmark run                                                                                                                          |
| Protected proxy, transport or roles                             | `ci`, `native`, independent review and the applicable [protected transport and writer/reader checks](#exercise-protected-tls-and-unix-access)                                           |
| Shared fixture execution or cleanup                             | `ci`, `native` and the affected maintained client, benchmark or protected runs                                                                                                          |
| Exact-artifact behavior                                         | `ci`, `native` and applicable finished-artifact Linux runs                                                                                                                              |
| Qualification acceptance                                        | `ci`, `native`, applicable finished-source Linux runs and independent read-only oracle/evidence/input-boundary review. See [acceptance changes](testing/evidence.md#change-acceptance). |
| Recovery, publication, access control or hostile-input handling | The applicable checks above, plus independent read-only review                                                                                                                          |
| An existing binary or installed package                         | [Test that artifact](#exact-artifact-checks) without rebuilding it. Run the applicable Linux checks and use an authorized disposable environment for installation.                      |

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

| Work                                            | Guarantee or question and consumer                                                                                           | Recurrence trigger                                                              | Observation owner                                                                                                                                                  |
| ----------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Units, simulation, native and executable checks | Publication, recovery, resource ownership and progress for server changes                                                    | The change-to-check table above                                                 | [Test boundaries](#test-boundaries)                                                                                                                                |
| Client journey                                  | Released sccache interoperability, complete worker-local outputs and real simultaneous startup for client/server maintainers | Client recipe, wire or exact-artifact changes, or requested Linux qualification | [Client qualification](testing/client-qualification.md), `client.py` and its live independent observer                                                             |
| Protected access                                | Actual TLS/Unix roles, transport, local bypass protection and client behavior for access maintainers and operators           | Access policy, proxy, transport or permission changes                           | [Access checks](#exercise-protected-tls-and-unix-access), `transport_cases.py`, `test_protected_access.py`, `protected_client.py` and `test_access_permissions.py` |
| HTTP benchmark                                  | Transfer, pressure and inspection costs, informing worker/I/O/admission and inspection choices                               | A relevant performance comparison or requested full Linux qualification         | [HTTP workloads](testing/measurements.md#http-workloads), `benchmark.py`                                                                                           |

The first three rows are maintained correctness/component qualification. HTTP benchmarks remain
recurring development measurements without a numerical speed threshold or new release gate.

The pinned multi-release [build-history campaign](testing/measurements.md#build-history-retention)
is retired, including its producer, acceptance format and hosted lane. It no longer reproduces
compiler-key retention across those releases. Native retention checks and generated churn are not
substitutes for that finding. Future useful-capacity or retention claims need an explicitly selected
representative workload, inputs, budgets and acceptance. Retirement does not select a supported
build profile or relax the existing capacity and workload requirements.

The completed lookup/outage and Myran investigations are also retired. Their producers, commands,
exclusive watchdog/configuration controls and paired-worker workflow are no longer maintained.
Historical findings remain with the producing source and raw evidence in the
[client investigation](testing/client-qualification.md#historical-configurable-timeout-finding) and
[Myran pilot](testing/measurements.md#matching-path-myran-pilot) references. Retirement withdraws
ongoing reproduction against changed environments, not the aggregate outage contract, build-profile
pause or future selected-client fault qualification. Reopening needs a selected question and
redeclared inputs and acceptance. Myran's CI is unchanged.

The optional [operator diagnosis exercise](#operator-diagnosis-exercise) and
[coverage/mutation diagnostics](#optional-diagnostics) retain their existing opt-in scope.

<a id="selected-simplification"></a>

### Retired Caddy campaign

The standalone Caddy transport/client experiment is retired. nginx is the maintained protected route
and consumes the wire, file and fault observers. The Caddy configuration, executable/version check,
ephemeral credentials, process lifecycle, client wrapper and policy expectations are no longer
maintained. There is no replacement Caddy command or hosted lane.

The transport cases, raw Unix upstream, trace proxy, client/output controls and their cleanup remain
with their retained consumers. Retirement withdraws ongoing Caddy TCP keepalive, flush-setting
comparison and Caddy compiler-route regression evidence. nginx evidence does not reproduce those
facts. Keep old results and the producing source unchanged, including the timeout finding that
explains the proxy selection. Reopening Caddy would require a newly selected experiment.

Retaining everything would preserve that comparative reproduction, but the protected-access change
already required reconciling both proxies' different connection policies. Dropping native or client
observations instead would have removed distinct evidence, not duplicate responsibility. The later
[client narrowing](testing/client-qualification.md#one-two-worker-journey) relocates its executing
expectations while retaining those observations. Neither cut justifies weakening the native or
protected boundaries. A stronger simulator cannot establish real client interoperability, installed
permissions or hardware costs.

The [acceptance scope](testing/evidence.md#maintained-evidence-checks) accounts for independent
observations and offline controls. The sccache outage limitation/pause, future artifact-workload
support selection and assembled-service requirements remain unchanged.

<a id="running-checks"></a>
<a id="run-the-development-checks"></a>
<a id="setup-and-commands"></a>

## Development commands

Use [Development](DEVELOPMENT.md) for setup, formatting, `ci`, focused checks and `native`.

<a id="inspect-test-coverage"></a>
<a id="read-the-reports"></a>
<a id="check-coverage-from-killed-servers"></a>
<a id="challenge-accounting-and-ownership-tests"></a>

## Optional diagnostics

[Coverage and mutation testing](testing/diagnostics.md) investigate test gaps. They are opt-in and
do not replace `ci` or `native`. The reference owns tool setup, collection controls, mutation
selection and report interpretation.

<a id="request-and-interpret-hosted-ci"></a>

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

<a id="select-the-long-linux-lanes"></a>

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

<a id="understand-selection-and-execution"></a>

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

<a id="interpret-required-checks-and-artifacts"></a>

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
Automatic and explicit selection use full workloads, not smaller versions. The retired backend
comparison is not selected.

<a id="what-the-tests-observe"></a>
<a id="choose-the-right-test-boundary"></a>
<a id="choose-the-smallest-proof-owner"></a>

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
independently of production answers. [Style](../STYLE.md#shared-facts-and-independent-expectations)
owns that separation. Detailed schedules and assertions live in the tests.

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

Delayed publication exposed a real gap in generated exploration. `simulation/seeded.rs` now retains
the production publication job and completion across execution, notification and application. Its
modeled executor changes the physical semantic version at rename. Its independent intent changes
expected visibility only at application and retains the fence/credit meanwhile. Cleanup failure
returns a credit without erasing garbage. The recovery tail owns draining each history and then
publishing/reading fresh work. Extending the scheduler, execution storage, oracle, coverage counters
and tail was necessary to expose and judge that interval. New commands or a second coordinator were
not. Fixed literal-byte/digest and lost-outcome histories still cover facts that semantic versions
and a successful recovery tail cannot establish.

Read closure uses `prepare_close`, worker descriptor drop and `apply_close` in both serving and the
generated driver. The generator retains production close jobs/results separately from its expected
reader incarnation, version and close-credit owner. Preparation, physical closure, notification and
application are separate choices. Replacement retains the old pin and charge through application,
and credit pressure must return the unchanged idle owner for retry. The fair tail interleaves close
debt and uploads instead of assuming all readers can claim credits first.

The native worker close history still observes old literal bytes, a closed descriptor and the
retained pin/credit/retired charge before application. The executable's steady-inspection check
waits for operations, readers and close debt because body delivery is earlier. Generated semantic
values cannot replace either physical observation. Setup, write-return, read-open, eviction and
cleanup intervals remain fixed-history obligations until a concrete change needs generated overlap
there.

The released-client journey has a different owner. `client.py` arranges simultaneous startup and
interruption before one repair. The trace supplies actual GET/PUT attempts, lengths and hashes.
`client_evidence.py` independently requires both workers' traffic and a matching successful peer PUT
for a 409, plus literal artifact cardinalities and worker-local output hashes. The scenario checks
404 and physical private-file disappearance before repair. Client statistics cannot replace that
file observation. `ClientFixture` retires commands, daemons and proxy handlers before
`FixtureResources` removes their roots. Changing the scenario, collected facts, independent
expectations and their offline controls is necessary coupling. Reinterpreting the same client JSON
in the outer runner was duplicate responsibility and remains retired.

A unified native/executable/client driver is the important alternative. It could share process and
HTTP mechanics, but would still need literal native descriptor tests, production worker routing,
client-required work and independent output expectations. These examples do not demonstrate a
complete remaining responsibility it could retire. Keep the existing shared fixtures rather than add
a driver protocol or port a verifier. A whole-server simulator would likewise add HTTP, worker and
process models without establishing their physical facts. Prefer the small generated-close
extension. Retained costs are explicit fixed physical schedules, separate client expectations and
occasional multi-boundary edits. Revisit consolidation when it can remove a named owner without
withdrawing its evidence, not merely reduce files or unify implementation language.

<a id="guarantee-map"></a>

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

#### Qualify the standalone artifact API

Use the existing GET/PUT route with independently specified key/version-specific bytes and a small
consumer needing no sibling application. Require complete responses, replacement, near-full useful
service, pinned readers, cleanup, corruption rejection and process-crash recovery. Keep successful
GET/PUT timings separate from misses, rejections, errors and timeouts. Qualify physical headroom,
the actual access route and installed lifecycle separately from logical storage charges. The
[bounded baseline](testing/measurements.md#standalone-operating-envelope-baseline) selects the
proposed envelope. It is not the sustained-capacity or installed-service campaign.

The consumer uses a five-second absolute whole-request budget and no retries. Failure or an unknown
PUT reply returns control without losing an already available result. Exercise absence, stall and
incomplete delivery against that budget. A server or proxy timeout does not prove client fallback or
settle issued disk work. No real application producer or comparison win is required for this API
qualification.

#### Standalone final qualification criteria

These criteria are fixed before sustained qualification. They consume the proposed
[service profile](DESIGN.md#worker-memory-qualification-model) and the
[bounded baseline's observations and limits](testing/measurements.md#baseline-observations-and-decision).
They are not a record of a completed qualification. Change an untenable envelope explicitly rather
than relax a threshold after a failed final run.

Use Debian 13 x86-64, two CPUs and a demonstrated 2-GiB service memory envelope without swap, local
ext4 SSD storage and the unchanged nginx 1.26.3/cost-12 profile. The configured limits remain 256
entries, 1 GiB logical storage and 64 MiB Core pools. The qualified consumer body range is 0 through
8 MiB. The protocol's existing 64-MiB acceptance ceiling is not a qualified latency promise for
larger bodies. Use the existing native/executable boundary cases for empty and maximum framing. Four
simultaneous data operations are the claimed workload, not an arbitrary-client saturation guarantee.

Run three fresh-store repetitions, with two distinct ten-minute steady windows per repetition:

- **Byte pressure:** populate the declared mixed resident set near 97% of the byte budget. Churn new
  values with three 8-MiB bodies for each 1-MiB body, alongside replacements and recent reads.
  Require at least 90% logical byte occupancy at every steady round boundary.
- **Entry pressure:** fill the entry pool with 64-KiB values, then churn 4-KiB, 64-KiB and 1-MiB
  values. Require at least 95% live-entry occupancy at every steady round boundary. This isolates
  metadata capacity rather than disguising it as full-byte service.

Each window schedules exactly 1,200 independently named operations at two offered operations/s, with
at most four in flight and no unbounded waiting queue. Its required inventory is 800 GETs, 200 new
PUTs and 200 replacement PUTs. Required GETs observe recent published values. Give each operation a
five-second absolute deadline and no retry. Record any inability to issue scheduled work as failure,
not reduced offered load. All 1,200 must finish correctly by 605 seconds after the first scheduled
operation. Declare the exact key/version/size schedule before execution, independent of results, and
retain every offered operation. This is a selected service load, not maximum capacity.

| Acceptance owner     | Required numerical result in every repetition/window                                                                                                                                                                                                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Successful service   | 1,200/1,200 required operations succeed with independently expected bytes. No miss, rejection, error or timeout substitutes for success                                                                                                                                         |
| Separate tails       | Successful GET p99 ≤ 4 s, PUT p99 ≤ 2 s, and every successful operation ≤ 5 s. Use sorted sample index `min(N - 1, floor(0.99 * N))` for p99 and retain per-size outcomes separately                                                                                            |
| Retention            | After arrivals stop, 16/16 most recently inserted values survive and return exact bytes, with no intervening writes. No general LRU or hot-set promise                                                                                                                          |
| Resource cost        | Kuna + all nginx processes ≤ 256 MiB summed lifetime RSS high-water and ≤ 1.5 CPU cores averaged over each steady window. Record each process separately                                                                                                                        |
| Physical headroom    | At least 1 GiB free filesystem space and 1,000 free inodes throughout the campaign, independently of logical counters. Observe blocks held by unlinked pinned descriptors too                                                                                                   |
| Cleanup and recovery | Temporary obligations settle within 5 s after arrivals/faults stop and readers retire under returning-I/O/successful-unlink assumptions. Three settled-store process-crash restarts per repetition each reach readiness within 30 s and preserve the settled expected inventory |
| Operator             | Complete protected inspection within 2 s at the claimed data load and in the separately controlled full-slot/credit/drain histories, while owner and proxy remain runnable                                                                                                      |

Keep outcome groups separate for successful GET, successful PUT, miss, rejection, error and timeout.
Expected-fault trials have their own explicit outcomes and do not enter healthy percentiles. Include
partial GET/PUT, pinned replacement, temporary cleanup failure, several-victim admission,
corruption-before-200, unknown outcomes and fresh useful work after settlement. Reuse controlled
native histories for hidden physical intervals, but repeat the externally observable behavior
through the selected route. Do not inject a permanently blocked syscall and then claim its resources
settled because a deadline passed.

The final campaign budget is these six 1,200-operation windows, their declared population and
fault/recovery schedules, and 90 minutes of execution excluding build/tool preparation. Stop at a
wrong byte, missing required work, resource breach or execution budget. Preserve failed evidence and
unresolved cleanup owners. Do not optimize or extend the matrix inside qualification.

The installed API/operator journey consumes the same settings and thresholds on the exact archive,
without rebuilding. It additionally checks service identities, local bypass protection, lifecycle,
credential rotation and checkout-free first use. A two-host protected route must independently
record network conditions and meet the same whole-operation budget. This loopback baseline does not
establish that route. Application integrations and sccache retain their separate requirements.

#### Qualify a selected artifact client

No application artifact-client suite is implemented yet. Each application supplies its profile and
independent reference workload, extending the existing observation owners:

1. Declare canonical source/recipe identity, envelope schema, trust/scope and refresh rules, plus an
   absolute whole-operation time budget and cost allowance. Use the existing object route and a
   dedicated loopback instance/store. Record source, executable and client identities.
2. Compare no cache, competent app-owned storage and isolated Kuna with matched inputs and logical
   cache budgets. Observe cold derivation, population and validated warm reuse. Change source and
   recipe independently and offer intact but inapplicable envelopes as negative controls.
3. Exercise miss, rejection/pressure, eviction/loss, corruption, restart, absence/stall, interrupted
   GET/PUT and lost PUT reply. Require complete delivery, current permissions and bounded optional
   cache cost. An uncertain optional PUT must not invalidate an already-derived result.
4. Before installed support, qualify the actual client/operator route against the backend resource,
   access, readiness and lifecycle requirements. A contract review is not runtime evidence.

<a id="capacity-and-identity-checks"></a>
<a id="publication-and-crash-histories"></a>
<a id="filesystem-and-descriptor-ownership"></a>
<a id="injected-storage-faults"></a>
<a id="http-and-diagnostic-encoding"></a>
<a id="webdav-collection-discovery"></a>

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

<a id="owned-upload-operations"></a>
<a id="owned-reads-and-eviction"></a>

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
The protected route has a separate [TLS saturation check](#exercise-protected-tls-and-unix-access).
These fixture allowances are not production wall-clock or blocked-syscall cancellation guarantees.

### Negative controls for the observers

Challenge observers with same-length wrong bytes, swapped values, wrong generations, unowned pins
and early credit/buffer/fence release while totals remain balanced. Suppressing cleanup must fail
settlement checks even after credits return. A production assertion firing is not a substitute for
an independent observer detecting the wrong result or owner.

<a id="a-cancellation-history-you-can-stop"></a>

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

[Simulation and replay](testing/simulation.md) owns checkpoints, replay identity, expected
snapshots, model assumptions and fixed-history requirements.

<a id="linux-client-and-benchmark-qualification"></a>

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

No suite means common checks/replay only, qualifying no client or experiment. Separate `reuse`
selection, suite-order combinations and repeated direct journeys are retired. The
[client reference](testing/client-qualification.md#one-two-worker-journey) states the retained
observations and explicit measurement/repetition withdrawals.

[Experiments](testing/measurements.md#run-an-experiment) are separate. There is no implicit `all`.

<a id="read-the-run-summary"></a>

### Run summaries

Open `summary.json` for selected work, tested source/executable digests, phase status, timings and
logs. Every selected workload and evidence check must pass. A killed runner may leave status
`running`. Client completion is `client/client-completed.json`, written after live acceptance and
owned-process retirement. Benchmark completion is `bench/benchmark-completed.json`, written after
independent live acceptance of every requested repetition and daemon retirement. Schema-version-3
summaries report the single `client-journey` phase after preparation. Worker logs, statistics,
artifact hashes and traces remain under `client/a/` and `client/b/`.

The output retains the executable, identities, raw observations and verification phase status in
`summary.json`. There is no separate `verification.json` certification report or public saved-report
verifier. Preserve actual command success separately. Later report corruption or incomplete copied
handoffs are no longer automatically checked. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are caller labels,
not verified identities.

<a id="tooling-ownership"></a>
<a id="where-the-qualification-tools-live"></a>

### Tooling responsibilities

<a id="prepare-a-run"></a>
<a id="follow-the-processes"></a>
<a id="choose-work-and-inject-faults"></a>
<a id="judge-the-result-independently"></a>

[run.py](../tests/kuna_tooling/run.py) selects work and reports phases.
[client_fixture.py](../tests/kuna_tooling/client_fixture.py) owns client/backend sessions, with
separate compiler-command and daemon retirement. The session owns cleanup before issuing startup,
even if its command fails or loses its reply. Its process inventory is bounded by the fixture
process's birth: older host services cannot own its fresh socket roots. Unreadable in-scope
processes keep retirement unresolved. Closing a fixture attempts each independent resource's
retirement even when another stop fails. The shared `resources.py::FixtureResources` owns dependent
roots for client, executable, transport, benchmark and coverage fixtures. It removes them only after
all registered cleanup succeeds, including when the scenario failed. Failed cleanup reports and
retains private roots without a directory finalizer. A close retry repeats the cleanup sequence,
including final credential redaction. The trace proxy owns and joins both its serving thread and
request handlers. Listener closure alone cannot settle a held request or its final trace write.
Retained roots can contain fixture credentials and are not copied into result artifacts. The
standalone permission observer keeps its no-checkout-import boundary and independently requires its
issued children to have retired before removing its private workspace. Workloads collect compiler
outputs and statistics. [client_evidence.py](../tests/kuna_tooling/client_evidence.py) independently
judges required work, artifact completeness, cache outcomes and startup publication in the live
client command, prepared reruns and protected access. Scenarios retain causal fault ordering and
physical observations. [measurement.py](../tests/kuna_tooling/measurement.py) keeps shared
identities, store observations and HTTP benchmark measurements, not a client resource sampler.
[benchmark_evidence.py](../tests/kuna_tooling/benchmark_evidence.py) independently judges the
benchmark's live repetitions, windows and accounting before completion.
[verify_evidence.py](../tests/kuna_tooling/verify_evidence.py) checks common identity/completion,
not a second interpretation of either suite's result files. Offline tests challenge these owners in
`ci` without a live compiler campaign.

## Testing references

Older anchors below preserve routes to the detailed references.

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

[Client qualification](testing/client-qualification.md) covers the single two-worker journey,
uncached output controls, retained faults and the unresolved whole-build outage limit.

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

<a id="bound-an-investigation"></a>

### Measurements

[Measurements](testing/measurements.md) covers HTTP workloads and timing/resource interpretation,
plus the retired build-history, matching-path pilot and backend-comparison campaigns.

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

[Qualification observations](testing/evidence.md) owns executing acceptance, source identity, read
limits and historical-report limits. Consistent saved files alone do not prove execution.

<a id="exact-artifact-checks"></a>

## Test an existing binary

With Python 3.10+ and this test harness, test the supplied executable without rebuilding it:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record SHA-256, source identity, compiler, OS and result. A Linux run keeps one executable for
native, client and benchmark checks. For the
[prepared archive](DEVELOPMENT.md#prepare-a-linux-archive), verify its outer checksum, extract into
a new owned staging directory, verify the inner checksums and pass that exact `bin/kuna` to this
command. Compare its digest with `build.json` and independently compare the archived
configuration/source inventory with the submitted inputs. Exercise a custom `CARGO_TARGET_DIR`,
explicit CPU flags and refusal to reuse an existing output directory when the assembly route
changes. Packaging units cover command selection and path rules. These observations prove assembly
and executable behavior, not systemd or installed permissions.

Installation needs a separately authorized disposable environment and the actual package being
qualified, not a fresh build. Use the maintained check below for the service templates and manual
endpoint retirement procedure. Selected-client and useful-capacity requirements remain unchanged.

### Check an installed archive

Use a **fresh**, separately authorized Debian 13 x86-64 KVM guest with owned ext4 storage. Verify
its image, actual acceleration and SSH host key as for
[separate local identities](#check-separate-local-identities). Install distribution-verified nginx
1.26.3, apache2-utils and OpenSSL 3 before the check. Prevent the vendor nginx service from starting
during package installation and mask it before any subsequent boot. No default or public listener is
part of this trial.

Provision `kuna`, `kunaproxy` and `kunaoutside` as distinct non-root identities and `kuna-edge` as a
dedicated group. Only `kunaproxy` joins the group. Do not provision the install layout, units or
storage: the observer refuses any pre-existing installation. Transfer the trusted archive and both
standalone observers, `tests/test_installed_package.py` and `tests/test_access_permissions.py`, into
`/opt/kuna-package-check/`. That directory, both scripts and their ancestors must be root-owned,
nonwritable by other identities and safely traversable/readable for the unprivileged permission
probes (directories 0755, scripts 0644). No checkout, Cargo, client or private helper is needed.

The administrator writes the trusted outer archive SHA-256 alone into the root-owned 0600 file
`/etc/kuna-package-qualification`. This marks purpose, not authority to alter a live machine. Run:

```sh
sudo env KUNA_ISOLATED_PACKAGE_TEST=1 python3 /opt/kuna-package-check/test_installed_package.py \
  --archive /opt/kuna-package-check/kuna-linux-x86_64.tar.gz \
  --archive-sha256 ARCHIVE_SHA256 \
  --output /var/tmp/new-kuna-package-results
```

Retain exit success, `completed.json` and `service-journal.log`. The observer verifies outer and
inner checksums, records the exact binary, observer/configuration hashes and runtime versions, then
installs that archive without rebuilding. Trial-only capacity is 32 entries, 16 MiB logical bytes
and an 8 MiB Core-pool ceiling, not defaults or process-RAM limits. It reuses the standalone
permission observer's certificate issuer and kernel probes.

Live observations cover authenticated PUT/GET and independently read physical bytes, all three
operator credential refusals, separate cross-listener route rejection, filesystem/socket bypass
negatives, process identities and listener bounds. The real service-manager sequence checks
readiness, inspection under occupied data slots, stop/restart, process interruption/recovery,
invalid settings and ownership, a foreign endpoint, unavailable storage, failed replacement EXEC,
same-artifact replacement and storage-preserving removal. Systemd static verification alone is not
lifecycle evidence.

Success follows retirement of the owned services. Failure retains the installation for diagnosis,
never repairs an unknown installation or deletes storage. A stop timeout leaves retirement
unresolved. The guest supervisor must independently establish final VM retirement and retain its
state/evidence. Never rerun this fresh-install check on its failed layout. This does not establish
older-version upgrade/downgrade, boot enablement, useful capacity, selected-client reuse, power-loss
durability or cancellation of a permanently blocked syscall. Signals interrupt Kuna, not initiate a
graceful drain.

<a id="first-verified-reuse"></a>
<a id="time-the-first-verified-compiler-reuse"></a>

### First verified compiler reuse

The installed adoption target is verified compiler reuse within five minutes on a prepared machine.
Time from download/configuration and client wiring through population and a clean-rebuild hit with
independently correct output. Record compiler/dependency provisioning and authorization waits
separately. A source-built loopback trial does not establish this installed journey.

<a id="unqualified-boundaries"></a>
<a id="understand-the-remaining-qualification-gaps"></a>

## Exercise protected TLS and Unix access

Access-boundary changes require `ci`, `native`, independent review and the three checks below:
transport/roles, the released-client journey and separate local identities. The optional diagnosis
exercise is separate. These are maintained procedures, not a declaration that a run passed.

Use explicitly provisioned and verified nginx 1.26.3, `htpasswd` and OpenSSL 3, with bcrypt cost 12.
The separate-identity Linux reference uses Debian's signed `nginx 1.26.3-3+deb13u10` package. The
unprivileged hosted lane builds checksum-pinned upstream nginx and extracts authenticated Ubuntu
packages for htpasswd without installing them. `ci` checks rendering and redaction offline. Neither
ordinary gate installs a proxy or treats skipped tests as qualification.

On a fresh Ubuntu 24.04 checkout with its compiler, OpenSSL 3 and development libraries, prepare a
new owned tool directory and run the complete same-user transport/client composition:

```sh
mkdir -p .build
bash tests/setup-protected.sh "$PWD/.build/protected-tools"
set -a
. .build/protected-tools/tools.env
set +a
cargo xtask qualify protected --output .build/protected-results
```

The command keeps the existing source/binary identity checks, live client expectations and physical
transport observers. It does not run the separately authorized local-identity guest checks.

### Transport and roles

```sh
export NGINX_BINARY=/absolute/path/to/verified/nginx
export HTPASSWD_BINARY=/absolute/path/to/verified/htpasswd
export OPENSSL_BINARY=/absolute/path/to/verified/openssl
KUNA_ACCESS_RESULTS=.build/protected-access python3 tests/test_protected_access.py -v
```

Independent upstream and file observers check TLS trust, roles/routes, credential stripping,
framing, incomplete transfers, inactivity, disconnects, no retries, explicit downstream closure and
rotation. Backend saturation uses direct Unix partial uploads so proxy timeouts cannot remove the
pressure before protected inspection. It requires inspection within two seconds including TLS and
bcrypt, unchanged physical private bytes and healthy protected PUT/GET after pressure clears. This
is not authentication-flood or installed-service qualification.

### Released-client journey

First prepare the pinned fixture through [Linux `qualify client`](#run-linux-qualification). Then
run from the repository root:

```sh
repo=$PWD
export KUNA_SOURCE_MANIFEST=/absolute/path/to/qualification-results/source-sha256.txt
cd .build/client-fixture
export PYTHONPATH="$repo/tests"
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
python3 -m kuna_tooling.protected_client --output /absolute/path/to/new-protected-client-results
```

The journey keeps the pinned compiler, roots, flags and independent uncached output controls. Writer
population, warm reuse and restart must work through TLS/Unix. Reader warm hits and cold misses must
leave stored bytes unchanged with zero cache writes. sccache reports local read-only write refusals
on cold misses as `cache_write_errors`, unlike writer builds, which require zero write errors.

### Check separate local identities

Same-user fixtures cannot establish bypass protection. Use an explicitly authorized disposable
Debian 13 Linux x86-64 guest with actual KVM acceleration and owned ext4 storage. Verify
architecture, publisher image identity, guest SSH host key and transferred artifact digests. Do not
forward an agent or share writable host directories.

Provision distinct non-root `kuna`, `kunaproxy` and `kunaoutside` identities. Only `kunaproxy` joins
`kuna-edge`. The guest administrator creates the root-owned `/etc/kuna-access-qualification` marker.
It records purpose, not permission to test a live host. Transfer only the executables, profile and
standalone observer. Inside the guest:

```sh
sudo env KUNA_ISOLATED_ACCESS_TEST=1 python3 /opt/kuna-access/test_access_permissions.py \
  --kuna /opt/kuna-access/kuna \
  --nginx /opt/kuna-access/nginx \
  --htpasswd /opt/kuna-access/htpasswd \
  --profile /opt/kuna-access/protected.nginx.conf \
  --output /absolute/path/to/new-permission-results
```

The observer creates no users or services. It runs real authenticated TLS/Unix publication under
separate identities and reads the complete stored envelope/body independently. Outsider connections
to both sockets and storage reads must fail with `EACCES`. Proxy storage reads must fail while both
proxy socket connections succeed. Kernel descriptor observations must show no backend TCP listener
and only the two loopback proxy listeners.

For every check, retain command success, full logs and raw observations. Completion follows owned
process retirement. Keep credentials and private keys out of retained artifacts. These checks do not
install a service or resolve the whole-build outage requirement.

### Operator diagnosis exercise

With the same explicit nginx and htpasswd tools:

```sh
KUNA_OPERATOR_DIAGNOSIS_RESULTS=.build/operator-diagnosis \
  cargo test --locked --offline --release -p kuna-server protected_operator_diagnosis \
  -- --ignored --test-threads=1
```

`native` explicitly excludes this opt-in case, which fails if nginx is missing. The fixture holds
known pin, cleanup and execution-capacity causes and independently checks files, charges and healthy
settlement. Diagnose saved captures A/B/C with the
[operator procedure](protected-access.md#diagnose-pressure) before reading the injected causes.
Record the proposed action or truthful limitation. Distinguish author interpretation from
independent diagnosis. Captures are read-only evidence, not production fault controls.

<a id="exercise-the-caddy-transport-candidate"></a>

## Historical Caddy results

The [Caddy campaign is retired](#retired-caddy-campaign). Current source no longer produces its
configuration/executable identities, transport-case JSON or compiler-route identity/completion
records. Retained results remain tied to the original source and command receipts. For reproduction,
use that source's instructions rather than adapting old manifests to the smaller current inventory.

The [Unix timeout limitation](DESIGN.md#earlier-caddy-transport-experiment) still explains the nginx
selection. The old HTTP loopback/compiler observations did not qualify TLS, local isolation,
deployed authentication cost, installed lifecycle, useful capacity or whole-build outage behavior.

## Qualification limits

Native thread/poll-loop coverage does not establish arbitrary kernel close failures or cancellation
of permanently blocked calls. Controlled adapter injections and modeled outcomes are not kernel
fault delivery. Protected tests cover their tested TLS/role/isolation and saturation conditions, not
an installed assembly or authentication floods. A real second artifact producer is still
unqualified.

Current evidence also excludes power loss, network filesystems, hostile local writers, general
WebDAV, multihost/WAN behavior and arbitrary fresh-worker reuse. The worker-root profile neither
normalizes Rust keys nor promises cross-root reuse. See
[release requirements](DESIGN.md#qualify-the-assembled-service-before-claiming-support) for the
remaining installed/client obligations.
