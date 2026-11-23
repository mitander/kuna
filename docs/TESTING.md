# Testing

A successful GET tells you which bytes arrived. It doesn't tell you whether Kuna leaked the
descriptor, released the wrong reader's pin or counted the old version as free space too soon. Those
are different tests. Use the [check table](#required-checks-for-a-change) for the commands and the
[test boundaries](#test-boundaries) to decide where a regression belongs.

Run checkout commands from the repository root after [setup](DEVELOPMENT.md#setup).

## Required checks for a change

| Change                                                          | Required checks                                                                                                                                                                        |
| --------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ordinary code or documentation                                  | `cargo xtask ci`                                                                                                                                                                       |
| Mutation selection or command                                   | `ci` and `cargo xtask mutants`                                                                                                                                                         |
| File/socket work or cross-cutting runtime behavior              | `ci` and `cargo xtask native`                                                                                                                                                          |
| Client recipe, journey, output collection or acceptance         | `ci`, `native` and the complete Linux client journey                                                                                                                                   |
| Benchmark workload, measurement or acceptance                   | `ci`, `native` and the applicable complete Linux benchmark                                                                                                                             |
| Protected proxy, transport or roles                             | `ci`, `native`, independent review and the [protected checks](testing/service-qualification.md#exercise-protected-tls-and-unix-access)                                                 |
| Shared fixture execution or cleanup                             | `ci`, `native` and affected client, benchmark or protected runs                                                                                                                        |
| Exact-artifact behavior                                         | `ci`, `native` and applicable Linux runs on the finished artifact                                                                                                                      |
| Qualification acceptance                                        | `ci`, `native`, applicable Linux runs on the finished source and [independent read-only review of the oracle, evidence and input boundaries](testing/evidence.md#change-acceptance)    |
| Recovery, publication, access control or hostile-input handling | Applicable checks above, plus independent read-only review                                                                                                                             |
| An existing binary or installed package                         | [Test that binary](testing/service-qualification.md#test-an-existing-binary) without rebuilding. Run applicable Linux checks. Installation needs an authorized disposable environment. |

Use [focused commands](DEVELOPMENT.md#edit-and-check) while editing. Check that a filter actually
ran the test. A focused transport case can diagnose a failure, but only the full protected suite
qualifies the transport. Changes to `tests/kuna_tooling/http_wire.py` require the benchmark and
protected runs because both use its request path. Benchmark workload policy alone does not require a
protected run. Finish with the required checks and review against the source or binary you intend to
merge.

## Test boundaries

| Question                                                             | Where to test                                                                                                                                     | What to observe                                                                                 |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Did the parser, arithmetic or identity check reject the right input? | Inline units                                                                                                                                      | Literal encodings, boundary values and the specific rejection                                   |
| Was the right version visible while a disk result was pending?       | [Production Engine/Core in simulation](../crates/kuna-server/src/simulation.rs)                                                                   | Independent expected values, pins, charges and jobs as events interleave                        |
| What happened to the file, descriptor, worker or lock?               | [Native serving tests](../crates/kuna-server/src/server/native_tests.rs) and [executor tests](../crates/kuna-server/src/executor/native_tests.rs) | Actual bytes, inode and descriptor lifetimes, notification delivery, progress on unrelated keys |
| Does the executable honor the protocol and recover the store?        | [Executable tests](../tests/test_server.py)                                                                                                       | Complete wire responses, corruption refusal, storage ownership and process-crash recovery       |
| Did a compiler hit save work and produce the right output?           | [Released-client tests](testing/client-qualification.md)                                                                                          | Complete outputs against each worker's uncached reference, actual reuse and total failure cost  |
| Does the deployed access boundary hold?                              | [Service qualification](testing/service-qualification.md)                                                                                         | TLS, role refusals, local bypass attempts, readiness and retirement on the actual route         |
| Is the cache useful at the claimed load?                             | [Measurements](testing/measurements.md) and [artifact qualification](testing/artifact-qualification.md)                                           | Successful operations under churn, latency by outcome, CPU, RSS and physical headroom           |

`ci` runs units, simulation and offline tests of the Python fixtures and their observers. `native`
runs ignored Rust adapter tests and executable/socket checks. The simulator shares Engine with the
server. It doesn't reproduce the kernel or worker scheduler. A larger model can't tell you whether a
real descriptor closed.

Engine's doctests also check the Rust interface. Use
`cargo test --locked --offline -p kuna-engine --doc -- --show-output` to inspect compile-fail
diagnostics when adding or changing a snippet. The stable runner checks that compilation fails, not
that it fails for the intended reason. Look for the missing method or `unused_must_use` diagnostic
that the example names. These examples check which operations compile, not whether physical work
settled. Warnings can't prevent explicit drop or prove that a caller applied a result.

### Add a regression at its owner

Keep a fixed history for an ordering bug. If execution and notification can be separated long enough
for another operation to see the difference, let the scheduler explore that interval too. Hold the
real job or completion while testing early release. After a recoverable fault stops, check that
temporary owners retire **and** that fresh useful work succeeds. See the
[simulation contract](testing/simulation.md#simulation-contract) for the progress assumptions.

## Independent expectations

Don't ask the code that picked a victim which value the test should expect to survive. Derive the
expected inventory from the workload, not the operations that happened to complete. Two matching but
empty output directories don't establish compiler correctness. Share config and transport where
useful, not production answers. Keep detailed schedules and expected counts in the tests. Update the
guides when the procedure or the interpretation actually changes.

Challenge the checker with a plausible wrong answer: same-length wrong bytes, swapped versions or a
credit released while another job still owns it. A balanced byte total can hide the wrong owner.
Make the test reach the interval it claims to check. Feeding the oracle a forged observation tests
the oracle. Mutating the implementation can separately show the mistake is reachable. A production
assertion firing isn't independent detection. See
[checking the checkers](testing/evidence.md#keep-acceptance-independent-of-the-workload).

## Inspect an upload after cancellation

Start with a ten-byte upload: three bytes acknowledged, seven in flight. Cancel it and reuse its
slot for a twenty-byte upload. Cancellation drops the old reservation to zero, but the body and
48-byte envelope now count as **58 bytes of garbage**. When the seven-byte write completes, its
generation mustn't advance the new upload. Only after I/O settles, the descriptor closes and unlink
succeeds can the old charge disappear.

```text
request slot: cancel → reuse with new generation → reject old write progress
old file:     still charged → settle issued write → close → unlink → reap
```

[Capture each checkpoint](testing/simulation.md#capture-a-checkpoint) to compare the two lifetimes.
Events here are ordered by the simulator, not by sleeping and hoping for the race.

## Run Linux qualification

Use a fresh owned Linux x86-64 checkout with rustup, a C linker, Python 3.10+, Node.js 22+, Git,
curl, tar, unzip and SHA-256 tools. Choose a new or empty output directory:

```sh
cargo xtask qualify client --output .build/linux-results
```

The runner prepares tools, runs `ci` and `native`, saves and replays that executable, then prepares
the pinned fixture and runs the
[sccache builds](testing/client-qualification.md#run-the-client-journey). The suite checks its
observations before it reports completion. Omitting the suite runs common checks and replay only.
There is no implicit `all`. [Benchmarks](testing/measurements.md#run-an-experiment) are separate.

Open `summary.json` for the selected phases, source and executable identities, timings and logs.
Check the actual command result as well as the summary. A saved pass marker can't establish that the
selected work ran. See [reading a completed run](testing/evidence.md#read-completed-results).

## Hosted CI

On pushes and pull requests, the [Checks workflow](../.github/workflows/check.yml) runs `ci`,
release-executable replay and `native` on Ubuntu and macOS. The replay producer publishes its JSON
through the just-built Kuna on loopback. A later step opens the same job-local store with a fresh
Kuna process, fetches the replay and checks its bytes against the producer's SHA-256. Download
`verified-replay-OS-ATTEMPT` for the fetched copy (seven days). No service spans jobs.

On failure, look for `check-failure-OS-ATTEMPT` (seven days). It keeps the last 1 MiB of available
combined check logs, replay stderr and replay JSON. The reproduction record is flushed before seeded
execution, so it can survive a panic. Early failures may leave only workflow logs. Save a full log
if its tail isn't enough.

### Request Linux qualification

The [selector](../tests/kuna_tooling/qualification_selection.py) maps changed files to complete
unprivileged Linux jobs:

| Changed files                                                                              | Jobs                                             |
| ------------------------------------------------------------------------------------------ | ------------------------------------------------ |
| Client recipe, journey, output observer or pinned setup                                    | Client and protected (shares the client journey) |
| Benchmark workload or observer                                                             | Benchmark                                        |
| Protected profile, rendering, transport cases or tools                                     | Protected transport and writer/reader journey    |
| Shared execution, measurement/identity, evidence, cleanup, workflow or xtask orchestration | Client, benchmark and protected                  |

Controls follow the suite they check. Deletions and both sides of renames count. Unrelated Markdown,
private guards, model-only changes and optional coverage use ordinary checks. Paths can't detect a
wire change that affects sccache. Review the required runs even if the selector requests none.

To request the **client and benchmark** jobs explicitly, start the tip commit subject with the
case-sensitive prefix `qualify:`, for example `qualify: change engine write ordering`. Changed
protected files still select the protected job. The prefix is a CI request, not a release
declaration. Commit bodies and earlier subjects don't count. The changed-file comparison covers the
entire range.

Manual **Run workflow**, new branch refs and tags request all three unprivileged jobs. None
authorizes a separate-identity guest, installed-service check or release. The hosted protected job
tests TLS/Unix transport and writer/reader builds under one OS user, not local bypass protection
between separate users.

### Selection and checked source

Pull requests select on the PR head subject and compare the base with GitHub's normal merge
checkout. The selector verifies the merge parents so the checked source is the proposed combination.
Pushes compare the event's before commit with its checked tip, including multi-commit and force-push
ranges. Selection fetches the full history of branches and tags instead of relying on a truncated
API file list. If the old tip of a force-push isn't in that checkout, all three jobs run rather than
skipping qualification without a diff. Other missing commits, mismatched identities or unsupported
events fail selection. See GitHub's
[event contracts](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
and the [pinned checkout action](https://github.com/actions/checkout/tree/v4.2.2).

After both ordinary jobs pass, selected jobs run in parallel from fresh checkouts. Each builds its
own executable, checks its live observations and includes workflow inputs in its source manifest.
The protected job provisions checksum-pinned nginx and distribution-verified htpasswd in an owned
directory without sudo, service installation or changes to system trust. Missing tools, empty suites
and skipped transport tests fail the job. No job borrows another job's pass or recertifies a saved
report.

### Required checks and artifacts

`Required checks` evaluates ordinary checks, selection and all three Linux jobs. Selected jobs must
pass. Unselected jobs must be skipped. Missing outputs, missing jobs, failures, cancellations and
unexpected skips don't pass. Branch rules must separately require this aggregate. A workflow file
alone doesn't establish its hosted behavior: check selected and unselected runs and a controlled
required-job failure before claiming enforcement.

Required qualification must finish on the source to merge. A local commit can come first. If the
source changes, run it again. Linux jobs retain results and failure logs for seven days as
`linux-qualification-SUITE-ATTEMPT`. A newer run on the same ref cancels the superseded one.
Explicit requests run the same full workloads as automatic selection.

## Maintained qualification scope

The [artifact API](testing/artifact-qualification.md) qualifies with a reproducible byte-storage
consumer. An application must separately establish correct reuse and bounded fallback. For sccache,
[further profile qualification is paused](DESIGN.md#workflow-feasibility-decision) on whole-build
outage cost, not on byte-storage correctness.
[Installed service checks](testing/service-qualification.md) must use the exact supplied artifact.
Access-boundary changes need transport/roles, the protected released-client journey and separate
local identities. The last needs a separately authorized environment.

HTTP benchmarks measure transfer, pressure and inspection costs. There's no numerical speed gate on
the ordinary benchmark. Use matched comparisons to make performance recommendations. For the
sustained trial, use its
[fixed acceptance criteria](testing/artifact-qualification.md#standalone-final-qualification-criteria).

[Coverage and mutation](testing/diagnostics.md) and the
[operator diagnosis exercise](testing/service-qualification.md#operator-diagnosis-exercise) are
opt-in. The manual [Linux coverage workflow](../.github/workflows/coverage.yml) retains
`coverage-linux-ATTEMPT` for seven days, including `rust/html/index.html`, `python/html/index.html`
and failure logs. It doesn't request qualification or depend on an external coverage service.

These checks don't establish power-loss durability, behavior on network filesystems, safety with
hostile local writers or cancellation of a permanently blocked syscall. Same-user protected tests
don't establish an installed assembly or resistance to authentication floods. Loopback tests don't
qualify multihost/WAN behavior, general WebDAV, a second application producer or arbitrary
fresh-worker reuse. The remaining [release requirements](DESIGN.md#installed-service-qualification)
are specific to the route being claimed.
