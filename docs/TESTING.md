# Testing

[Find a test by behavior](testing/guarantees.md#find-a-test),
[run one case](DEVELOPMENT.md#run-focused-tests) or
[choose the required checks](#required-checks-for-a-change). A GET can return the right bytes even
if the server leaks a descriptor, releases the wrong reader's pin or counts the old version as free
space too soon. Add a regression [where the failure is visible](#what-the-tests-establish).

Run checkout commands from the repository root after [setup](DEVELOPMENT.md#setup). If you're
reading someone else's result, [check what they ran](testing/evidence.md#read-completed-results)
before drawing conclusions.

## How the suite fits together

Start with the behavior, then choose what you need to observe. For example, on replacement the
[simulator](../crates/kuna-server/src/simulation/operations.rs) can pause a rename result before
Engine applies it. A [native worker test](../crates/kuna-server/src/server/native_tests/workers.rs)
can check the actual inode. In [the executable suite](../tests/test_server.py), `PublicationTests`
holds an HTTP response open across a PUT and checks the old and new bytes. None of those tests can
replace the other two.

Rust units live beside their implementation. Under [`tests/`](../tests), the Python files separate
running a scenario from checking the tools that run it:

- **Top-level programs** exercise a binary, a socket peer, a protected gateway or an installed
  archive. Select the program explicitly. For example, `native` doesn't install a service.
- **[`offline/`](../tests/offline)** checks the tooling with pytest. Look for `test_<capability>_*`,
  such as `test_client_builds.py` for build failures or `test_client_evidence.py` for incorrect
  results that must fail verification. The socket guard applies to the pytest process, not to
  disposable child programs in [`fixtures/`](../tests/fixtures).
- **[`kuna_tooling/`](../tests/kuna_tooling)** contains shared fixtures and the Linux workloads.
  [The runner](../tests/kuna_tooling/run.py) selects the phases. The client and capacity packages
  each keep their
  [acceptance checks](testing/evidence.md#keep-acceptance-independent-of-the-workload) separate from
  the code that generates the work.

## Required checks for a change

| Change                                                          | Required checks                                                                                                                                                                                  |
| --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Ordinary code or documentation                                  | `cargo xtask ci`                                                                                                                                                                                 |
| Mutation selection or command                                   | `ci` and `cargo xtask mutants`                                                                                                                                                                   |
| File/socket work or cross-cutting runtime behavior              | `ci` and `cargo xtask native`                                                                                                                                                                    |
| Client recipe, journey, output collection or acceptance         | `ci`, `native` and the complete Linux client journey                                                                                                                                             |
| Sustained workload, measurement or acceptance                   | `ci`, `native` and the [complete Linux capacity run](testing/measurements.md#run-the-sustained-capacity-trial)                                                                                   |
| Protected proxy, transport or roles                             | `ci`, `native`, independent review and the [protected checks](testing/service-qualification.md#exercise-protected-tls-and-unix-access)                                                           |
| Shared fixture execution or cleanup                             | `ci`, `native` and affected client, capacity or protected runs                                                                                                                                   |
| Exact-artifact behavior                                         | `ci`, `native` and applicable Linux runs on the finished artifact                                                                                                                                |
| Qualification acceptance                                        | `ci`, `native`, applicable Linux runs on the finished source and [independent read-only review of the oracle, evidence and input boundaries](testing/evidence.md#change-the-acceptance-criteria) |
| Recovery, publication, access control or hostile-input handling | Applicable checks above, plus independent read-only review                                                                                                                                       |
| An existing binary or installed package                         | [Test that binary](testing/service-qualification.md#test-an-existing-binary) without rebuilding. Run applicable Linux checks. Installation needs an authorized disposable environment.           |

Use [focused commands](DEVELOPMENT.md#edit-and-check) while editing. Check that a filter actually
ran the test. A focused case can diagnose a failure. `qualify transport` runs the full same-user
TLS/Unix inventory without a compiler fixture. For an access-boundary change, run
`qualify protected` and the
[installed trial](testing/service-qualification.md#check-an-installed-archive). Only the installed
trial checks kernel access across service identities. For changes to transport selection or
acceptance, run both `transport` and `protected`. Also run `client` when changing shared compiler
dispatch or acceptance.

Changes to `tests/kuna_tooling/http_wire.py` require both capacity and protected runs because they
share that request path. A capacity workload change alone doesn't require compiler builds. Finish
with the required checks and review on the source or binary you intend to merge.

For documentation, [check links, fences and rustdoc](DEVELOPMENT.md#check-documentation). Review
internal obligations at the call site, trace each diagram against the implementation and verify
changed examples against their expected output. For quick-start or capacity changes, also run the
[README tests](DEVELOPMENT.md#check-documentation). They check the startup defaults, example URLs,
values and the replacement's byte charge against the actual file. The executable suite checks
recovery after restart separately. Before release, follow the operator links in the unpacked
archive. A valid link can still lead to instructions for the wrong version.

## Decide what to keep

Ask what decision the next run will change before adding a permanent test or tool.

- **Correctness tests** protect a product guarantee. Keep a regression for a demonstrated defect.
  Exercise the ordering that exposed it, not every step of the original investigation.
- **Qualification** answers a recurring question about a real configuration, client or workload. Can
  the protected service keep up at the declared arrival rate? A fixed schedule, independently
  expected bytes and a failure on a missed offer matter to that decision.
- **Investigations** are disposable by default. To find out why a PUT stalled, instrument the wait,
  record the conditions, findings and limits, then remove the instrumentation. Keep a diagnostic
  command only if a recurring decision needs it.

Apply the same test to an existing tool before maintaining its fixtures. A test that catches a bug
in a report tells you the check works. It doesn't tell you whether anyone needs the report.

Before adding another scenario, name the consequence and the observation missing from the
[existing checks](testing/guarantees.md). Try a new input or checkpoint in a history that already
reaches the right state. For example, an empty PUT and one with a buffered prefix can share a setup
that returns at the deadline. Check the next job offered. A missing 201 alone can't rule out a late
publication.

When replacing tests, try the same mistakes against both versions. Check why each fails and name
what would stop being detected. Losing a check on an internal assertion isn't the same as losing
evidence that an issued write keeps its credit. Try one more variation before adopting a shared
fixture. Count the hooks and helpers it takes to add that case, not just the tests it replaces.

Keep the scenario easy to follow: exercise the real operation, compare the result with an
[independent expectation](#independent-expectations), report the failure and
[retire the fixture](testing/evidence.md#fixture-retirement). Test the tooling separately where it
could hide a failure, skip required work or leave a resource behind. For example, a child that
prints a success message and exits nonzero can test the runner without simulating a whole build.

<a id="test-boundaries"></a>

## What the tests establish

| Question                                                             | Where to test                                                                                                                                     | What to observe                                                                                 |
| -------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Did the parser, arithmetic or identity check reject the right input? | Inline units                                                                                                                                      | Literal encodings, boundary values and the specific rejection                                   |
| Was the right version visible while a disk result was pending?       | [Production Engine/Core in simulation](../crates/kuna-server/src/simulation.rs)                                                                   | Independent expected values, pins, charges and jobs as events interleave                        |
| What happened to the file, descriptor, worker or lock?               | [Native serving tests](../crates/kuna-server/src/server/native_tests.rs) and [executor tests](../crates/kuna-server/src/executor/native_tests.rs) | Actual bytes, inode and descriptor lifetimes, notification delivery, progress on unrelated keys |
| Does the executable honor the protocol and recover the store?        | [Executable tests](../tests/test_server.py)                                                                                                       | Complete wire responses, corruption refusal, storage ownership and process-crash recovery       |
| Did a compiler hit save work and produce the right output?           | [Released-client tests](testing/client-qualification.md)                                                                                          | Complete outputs against an uncached reference and actual reuse                                 |
| Does the deployed access boundary hold?                              | [Service qualification](testing/service-qualification.md)                                                                                         | TLS, role refusals, local bypass attempts, readiness and retirement on the actual route         |
| Is the cache useful at the claimed load?                             | [Measurements](testing/measurements.md) and [artifact qualification](testing/artifact-qualification.md)                                           | Successful operations under churn, latency by outcome, CPU, RSS and physical headroom           |

`ci` runs units, simulation and offline tests of the Python fixtures and their observers. `native`
runs ignored `native_` adapter tests and executable/socket checks. The simulator shares Engine with
the server, not the kernel or worker scheduler. It can't tell you whether a real descriptor closed.

Before running the Rust tests, `ci` runs `cargo xtask audit`. It compares the compiled workspace
test inventory with the names libtest lists for each filter. Start the function name with `unit_`
for a unit test or `sim_` for a simulation. For a native test, use `native_` and give the reason in
`#[ignore = "…"]`. A module named `native_tests` doesn't make a test native. The only other case is
the ignored `protected_operator_diagnosis`, which must stay out of ordinary native checks.

The audit checks selection in the test profile, not execution or the contents of a release build. It
excludes doctests. `ci` still runs them with the workspace tests.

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

Control event order in native regression tests too. For a deadline, advance a test clock and deliver
expiry after the reader consumes a known fragment. Check the socket outcome, not how many times a
thread woke before a cutoff. Keep timeouts as guards against hung tests. Measure actual elapsed-time
requirements separately on the target host.

## Independent expectations

Derive the expected values from the workload, independently of the server's eviction code and the
operations that happened to complete. Tests can share configuration and transport with the server.

For example, swapping two versions of equal length leaves the byte count unchanged. Give the
[checker](testing/evidence.md#keep-acceptance-independent-of-the-workload) the wrong version and
verify that it rejects the result. A separate
[mutation test](testing/diagnostics.md#challenge-accounting-and-ownership-tests) can show whether
the suite catches the same mistake when the server makes it.

## Inspect an upload after cancellation

Upload 1 has a ten-byte body. Three bytes are acknowledged and seven are in flight. Cancel Upload 1
and reuse its slot for Upload 2, which has a twenty-byte body. The simulator makes the old write
finish **after** slot reuse.

```text
               Upload 1 cancelled     slot reused        old write done
Slot         Upload 1 ──┴─ free ───────────┴─ Upload 2 (0 B) ───╯ → still 0 B
Old body          3 B ──┴───────────────────────────────────────╯ → 10 B
Old charge       58 B ──┴─ garbage ─────────────────────────────╯ → 58 B
```

The seven bytes go to the old file. Core sees that the slot now has a different generation, so
`written_bytes` for Upload 2 stays at zero.

Cancellation releases the old reservation, but the ten-byte body and 48-byte envelope still count as
**58 bytes of garbage**. The charge remains until the write settles, the descriptor closes and the
coordinator applies the successful unlink.

[Capture each checkpoint](testing/simulation.md#capture-a-checkpoint) to compare the two lifetimes.

## Run Linux qualification

Use a fresh owned Linux x86-64 checkout with the [setup prerequisites](DEVELOPMENT.md#setup), a C
linker, Git, curl, tar, unzip and SHA-256 tools. Choose a new or empty output directory. Select one
suite:

| `cargo xtask qualify` argument                                                         | Work after common checks and replay                                                             |
| -------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Omitted                                                                                | None                                                                                            |
| [`transport`](testing/service-qualification.md#check-transport-and-roles)              | Complete protected TLS/Unix and role checks. No ripgrep checkout, sccache or compiler workload. |
| [`client`](testing/client-qualification.md#test-compiler-caching-with-sccache)         | Pinned compiler journey without nginx.                                                          |
| [`protected`](testing/service-qualification.md#exercise-protected-tls-and-unix-access) | Transport first, then pinned writer and reader builds through nginx. Both must pass.            |
| [`capacity`](testing/measurements.md#run-the-sustained-capacity-trial)                 | Transport first, then the sustained trial on the specified Debian guest. Both must pass.        |

Both compiler suites create `.build/client-fixture`. Give each its own checkout. For a diagnostic
rerun with an existing fixture,
[run just the client phase](testing/client-qualification.md#rerun-in-a-prepared-checkout). For
example, to run the plain compiler suite from scratch:

```sh
cargo fetch --locked
cargo xtask qualify client --output .build/linux-results
```

The run summary starts with tool setup, after the initial Cargo fetch. Every run includes `ci`,
`native` and two replays of the retained executable. The runner checks the selected observations
before reporting completion. There is no implicit `all`.

Open `summary.json` for the selected phases, source and executable identities, timings and logs.
Check the actual command result as well as the summary. A saved pass marker can't establish that the
selected work ran. See [reading a completed run](testing/evidence.md#read-completed-results).

## Hosted CI

The [Checks workflow](../.github/workflows/check.yml) runs on pushes to `master`, tag pushes, pull
requests and manual dispatch. For a branch without a pull request, use manual dispatch. The macOS,
Linux client and Linux protected jobs start independently. A macOS failure doesn't cancel Linux
qualification.

Both macOS and the Linux client job run `ci` and `native` and publish a release-executable replay
through Kuna on loopback. On Linux the client job uses the replay and executable it just qualified.
A later step opens the same store with a fresh process, fetches the replay and checks its bytes
against the producer's SHA-256. Download `verified-replay-OS-ATTEMPT` for the fetched copy (seven
days). No service spans jobs.

On macOS failure, `check-failure-macos-15-ATTEMPT` keeps the last 1 MiB of each available check log,
replay stderr and replay JSON for seven days. The reproduction record is flushed before seeded
execution, so it can survive a panic. Early failures may leave only workflow logs.

### Linux qualification

The client and protected jobs each run on a fresh, unprivileged Linux runner. Each job uses the
event checkout (the merge commit for a pull request), records the event SHA, builds its own
executable, checks its live observations and includes workflow inputs in its source manifest.

The required protected job runs `qualify protected`, not `qualify transport`. A failed client clone
or build fails the job even when every transport case passed. Both phases run under one OS user and
can't establish local bypass protection between separate users. The job provisions checksum-pinned
nginx and distribution-verified htpasswd in an owned directory without sudo, service installation or
changes to system trust. Missing tools, empty suites and skipped transport tests fail the job. No
job borrows another job's pass or recertifies a saved report.

### Required checks and artifacts

Start with `Required checks` on the Actions summary page. It reports the final macOS, client and
protected job results. Missing, skipped, canceled or failed results do not pass. Each Linux suite
summary links to its job log and available evidence. It shows the source and executable digests,
phase timings and log filenames. A successful suite command must leave a nonempty `summary.json`.
The job can still fail during replay or artifact upload. If no report is available, use the job log.

The aggregate reports a verdict but does not itself enforce branch protection. Offline wiring tests
use Ruby's YAML parser and exercise the configured report guard and verdict command with missing and
failed results. They require Ruby and jq on hosted runners. Before relying on it, verify a
successful hosted run and a controlled required-job failure that also fails the aggregate. The
workflow does not run the sustained capacity trial, privileged guests or installed-service checks.

Required qualification must finish on the source to merge. A local commit can come first. If the
source changes, run it again. Linux jobs retain results and failure logs for seven days as
`linux-qualification-SUITE-ATTEMPT`. A newer run on the same ref cancels the superseded one.

## Maintained qualification scope

The [artifact API trial](testing/artifact-qualification.md) checks known bytes at a fixed offered
load. It doesn't tell you whether a build got faster.

The [sccache journey](testing/client-qualification.md) checks restored outputs against uncached
builds. It doesn't test outage behavior or establish the
[whole-build outage allowance](DESIGN.md#whole-build-outage-allowance). For an installation claim,
[test the exact archive](testing/service-qualification.md#check-an-installed-archive).

[Coverage and mutation](testing/diagnostics.md) and the
[operator diagnosis exercise](testing/service-qualification.md#practice-diagnosing-resource-pressure)
are opt-in. On success the manual [Linux coverage workflow](../.github/workflows/coverage.yml)
retains both HTML reports as `coverage-linux-ATTEMPT` for seven days. For failures, read the job
log. The workflow doesn't request qualification or depend on an external coverage service.

These checks don't establish power-loss durability, behavior on network filesystems, safety with
hostile local writers or cancellation of a permanently blocked syscall. Same-user protected tests
don't establish an installed assembly or resistance to authentication floods. Loopback tests don't
qualify multihost/WAN behavior, general WebDAV, a second application producer or arbitrary
fresh-worker reuse. The remaining [release requirements](DESIGN.md#installed-service-qualification)
are specific to the route being claimed.
