# Testing

Test where the failure can be observed. A correct HTTP response can still hide a leaked descriptor,
a wrong reader version or storage released before cleanup. Simulation, native tests and client
trials answer different questions. None substitutes for the others.

Run commands from the repository root after [setup](DEVELOPMENT.md#setup).

- [Choose checks for a change](#required-checks-for-a-change).
- [Choose a test boundary](#test-boundaries) and
  [keep expectations independent](#independent-expectations).
- [Run Linux qualification](#run-linux-qualification) or [request hosted CI](#hosted-ci).
- Use the [qualification guides](#qualification-and-diagnostics) for detailed procedures and
  acceptance criteria.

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
[Development](DEVELOPMENT.md#edit-and-check) owns local commands and focused checks.

Release support also needs the claimed client/service profile's correctness, access, lifecycle and
workflow evidence. Comparisons inform recommendations, not release acceptance. sccache profile and
capacity qualification is [paused](DESIGN.md#workflow-feasibility-decision) pending a credible
whole-build outage bound. The standalone artifact API qualifies independently with a reproducible
byte-storage consumer. It needs no application producer. Application applicability and fallback
qualify at their own boundary.

## Maintained qualification scope

Units, simulation, native, executable, released-client and protected-access checks establish
correctness at their respective boundaries. Select them with the change-to-check table above.

HTTP benchmarks measure transfer, pressure and inspection costs for engineering decisions. Run them
for a relevant performance comparison or requested Linux qualification. They have no numerical speed
gate and do not qualify a client or release profile by themselves. Keep completed findings bound to
their source rather than turning every experiment into a permanent gate.

[Coverage and mutation](testing/diagnostics.md) and the
[operator diagnosis exercise](testing/service-qualification.md#operator-diagnosis-exercise) are
opt-in. They do not replace the required checks.

## Test boundaries

Use the smallest boundary that can establish the guarantee. Add observations across boundaries when
the same operation has both logical and physical obligations.

| Question                                                              | Boundary and owner                                                                                                                                                       | Required observation and limit                                                                                                                                               |
| --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Are parsing, arithmetic and identity bounds correct?                  | Inline unit tests                                                                                                                                                        | Literal encodings, boundary values and handled rejections. No filesystem or scheduling evidence.                                                                             |
| Are values visible and resources retained at the right time?          | [Production Engine/Core under simulation](../crates/kuna-server/src/simulation.rs)                                                                                       | Independent values, pins, charges and pending owners across reordered outcomes. Modeled I/O is not physical execution.                                                       |
| Do files, descriptors, workers and locks have the intended lifetimes? | [Native adapter and integrated serving tests](../crates/kuna-server/src/server/native_tests.rs) and [executor tests](../crates/kuna-server/src/executor/native_tests.rs) | Actual bytes, descriptors, namespace effects, delivery and unrelated progress. Controlled faults do not prove arbitrary kernel behavior or cancellation of blocked syscalls. |
| Does the executable preserve the wire and recovery contract?          | [Executable tests](../tests/test_server.py)                                                                                                                              | Complete responses, corruption rejection, protected storage and process-crash recovery. No power-loss durability claim.                                                      |
| Is a cached artifact applicable and useful to its client?             | [Released-client qualification](testing/client-qualification.md)                                                                                                         | Complete worker-local uncached references, actual reuse and whole-operation failure cost. A stored-byte checksum or request timeout cannot establish these.                  |
| Does the deployed access and lifecycle boundary work?                 | [Service qualification](testing/service-qualification.md)                                                                                                                | TLS, roles, local bypass protection, readiness and retirement through the actual route. Same-user fixtures do not establish separate-identity isolation.                     |
| Is service useful under the claimed load and storage pressure?        | [Measurements](testing/measurements.md) and [artifact qualification](testing/artifact-qualification.md)                                                                  | Successful work, separate outcome groups and independently observed CPU, RSS and physical headroom. Fast rejection or logical counters alone are insufficient.               |

Units, simulation and offline tooling-observer controls run in `ci`. Ignored native Rust tests and
executable/socket checks run through `native`. Serving and modeled histories use production Engine
coordination rather than a second coordinator or a wider testing API.

Engine rustdoc examples exercise exported preparation return types. The compiling upload example
runs setup, publication and cleanup through shared submission and notification. Compile-fail
examples reject cross-kind execution methods and publication-only closure on a setup completion.
Discard examples deny `unused_must_use` and reject unused jobs, completions, read owners and
obligation-bearing wrappers, including successful unwrap and `?` paths. Compiling examples exercise
submission, rollback, application and close with that lint denied. Inspect compile-fail diagnostics
to distinguish the intended warning from an unrelated type error. These checks establish method
availability and targeted discard warnings, not receipt validity or eventual physical settlement.
Bindings, explicit drop and unannotated wrappers can bypass the warnings. Unit checks retain
exact-outcome and phase rejection, while modeled and native histories still observe held results,
partial setup, failed unlink, slot reuse and unknown publication outcomes. Run the examples with
`cargo test --locked --offline -p kuna-engine --doc -- --show-output` to inspect their compiler
diagnostics as well as the result.

### Add a regression at its owner

Start with the value or resource that could be wrong, then choose how to observe it independently.
Keep a fixed history for a discovered ordering defect. Extend generated exploration when an
unmodeled interval allows another operation to observe different state. Test physical effects with
native or executable observations, not a larger model of the same assumption.

For cancellation, distinguish preparation, issued work, physical execution, notification and
metadata application wherever those intervals affect another owner. Retain the exact jobs and
outcomes while the test challenges early release. After recoverable faults stop, require settlement
and fresh useful work under declared recovery assumptions. The
[simulation contract](testing/simulation.md#simulation-contract) explains this approach.

Reuse shared fixtures and the production lifecycle. A unified driver or whole-server simulator does
not remove the need for physical observations and client-local output controls. Consolidation must
retire a responsibility without withdrawing its evidence.

## Independent expectations

The driver supplies events, not the required-work inventory or expected answer. Specify values,
charges, versions and owner lifetimes independently of production output and policy. Share input
configuration and transport where useful, but do not derive expected artifact counts or eviction
choices from the candidate's results. [Style](../STYLE.md#tests-and-review) gives the code-level
conventions.

When a workload changes, update its scenario, observations and independent expectations together.
Detailed schedules, fixture cardinalities, counters and assertions belong with the tests. The guides
should change when the testing approach, procedure, guarantee, acceptance or interpretation changes,
not whenever a regression is added.

### Challenge the observers

Use plausible wrong observations: same-length wrong bytes, swapped versions, missing work, empty
inventories and early pin, fence, credit or buffer release while totals still balance. Suppress
cleanup or result application to check that unresolved obligations cannot pass as settled.

A control must reach the interval it challenges. An unexercised control cannot pass. A production
assertion firing is not independent semantic detection. Forging an observation tests the oracle; a
targeted implementation mutation can separately establish defect reachability. The
[evidence guide](testing/evidence.md#keep-acceptance-independent-of-the-workload) explains live
acceptance and its limits.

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

## Run Linux qualification

Use a fresh owned Linux x86-64 checkout with rustup, a C linker, Python 3.10+, Node.js 22+, Git,
curl, tar, unzip and SHA-256 tools. Choose a new or empty output directory:

```sh
cargo xtask qualify client --output .build/linux-results
```

The runner provisions tools, runs `ci` and `native`, retains that executable, replays it and
prepares the pinned client fixture. The selected journey checks its observations live before
completion. Use the [client guide](testing/client-qualification.md#run-the-client-journey) for
output controls, startup, failure and recovery expectations.

No suite means common checks/replay only, qualifying no client or experiment.
[Experiments](testing/measurements.md#run-an-experiment) are separate. There is no implicit `all`.

### Run summaries

Open `summary.json` for selected work, source/executable identities, phase status, timings and logs.
Require actual command success and every selected phase to pass. The
[evidence guide](testing/evidence.md#read-completed-results) explains completion, retirement and the
limits of saved records.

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

## Qualification and diagnostics

| Task                                                              | Guide                                                                                                       |
| ----------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| Qualify the byte-storage API or an application client             | [Artifact qualification](testing/artifact-qualification.md), including fixed acceptance criteria            |
| Check released sccache interoperability and output                | [Client qualification](testing/client-qualification.md)                                                     |
| Test a supplied executable, protected access or installed archive | [Service qualification](testing/service-qualification.md), including separate-identity and lifecycle checks |
| Compare transfer, pressure or resource costs                      | [Measurements](testing/measurements.md), including the operating-envelope baseline                          |
| Replay a failure or extend the model                              | [Simulation and replay](testing/simulation.md)                                                              |
| Interpret completion, source identity and raw observations        | [Qualification observations](testing/evidence.md)                                                           |
| Investigate coverage or surviving mutations                       | [Optional diagnostics](testing/diagnostics.md)                                                              |

Use the exact supplied artifact for service checks, without rebuilding. Access-boundary changes
require `ci`, `native`, independent review, and all three protected checks: transport/roles, the
released-client journey and separate local identities. Installation and separate-identity checks
require separately authorized disposable environments. Operator diagnosis remains opt-in.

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
