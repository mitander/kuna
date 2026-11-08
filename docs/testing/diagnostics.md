# Coverage and mutation diagnostics

Coverage shows where code ran. Mutation testing asks whether selected mistakes get caught. Neither
is a score to maximize or a replacement for the
[required checks](../TESTING.md#required-checks-for-a-change). Both are opt-in diagnostics. Coverage
collection requires Linux. Run commands from the repository root after
[setup](../DEVELOPMENT.md#setup).

## Inspect test coverage

Prepare the coverage tools explicitly, then run the existing tests with measurement enabled:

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

The runner uses the pinned tools and compiler's LLVM components. It runs offline, opens only
test-owned loopback sockets and doesn't run released clients or benchmarks. Instrumented builds live
in `.build/coverage-target`, regardless of `CARGO_TARGET_DIR`. The command doesn't overwrite
`.build/binary-path` or supply an executable for qualification. It locks out another coverage run
and rejects source changes during collection. Its native selection excludes the explicitly opt-in
nginx diagnosis, matching `cargo xtask native`. Ordinary `ci` and `native` still apply to
uninstrumented inputs.

### Read the reports

There is one HTML report per language:

- **Rust runtime** (`rust/html/index.html`): Core, Engine and serving, exercised by workspace units,
  simulation, ignored native adapter tests and Python executable tests. The report excludes xtask,
  simulation/replay sources and dedicated test files. Their execution of runtime code still counts.
- **Python tooling** (`python/html/index.html`): statement and branch coverage from every discovered
  suite in `tests/offline/` and the root-level executable/proxy tests. Python subprocesses aren't
  separately traced, so code exercised only in a child can still appear unexecuted.

Rust reports include line and region execution, not nightly-only branch or doctest coverage. Totals
still include inline test bodies and shared runtime/command dispatch files. Test-only adapter faults
are excluded. Python reports exclude the offline test package and root-level `test_*.py` bodies but
include unexecuted maintained tooling modules. The runner retains Python JSON and parser-counter
exports for collection checks, not additional presentation formats. There is no combined percentage
or minimum score.

`summary.json` records status, commands/logs/timings and source-manifest/instrumented-binary
digests. `source-sha256.txt` binds the report to its inputs. Missing data, a failed test or changed
source fails collection. Investigate uncovered high-risk paths rather than raising a score with
tests that assert nothing.

### Check coverage from killed servers

The executable tests keep their existing termination and crash behavior. LLVM continuously maps
profile counters to a file, so collection doesn't require graceful exit or a production profiling
endpoint. Linux uses runtime counter relocation only for instrumented builds.

Two controls upload and read literal bytes through the existing process fixture, then terminate the
server with SIGTERM or SIGKILL. The runner independently merges each PID's profile and requires
executed lines in the production HTTP parser. A file full of zero counters isn't success.

Each test family's profiles must also contain executed unit, simulation, native-test or protocol
functions as appropriate. An empty filter can't pass through allocator activity alone.
`collection.json`, probe exports and per-family profiles retain these observations. Compiler or
profiling-tool changes must preserve the controls. They check collection, not storage durability.

When changing collection or setup, exercise `ci`, `native` and Linux `coverage` against the finished
inputs.

## Challenge accounting and ownership tests

Install the pinned mutation tool once, preview its selected mutations, then run them:

```sh
cargo xtask setup mutants
cargo xtask mutants --list
cargo xtask mutants
```

Setup builds cargo-mutants with its published lockfile into `.dev-tools`, using the pinned compiler.
The check runs offline in a disposable source copy, not the editing checkout. It uses release units
from Core/Engine and the server's simulation observers. Ignored native tests and Python/client
workloads aren't part of this check.

[.cargo/mutants.toml](../../.cargo/mutants.toml) selects only cancellation charge transfer,
last-reader release, retired-credit rejection and namespace-fence release. Review `--list` when
changing that selection. The command doesn't accept arbitrary scope or in-place overrides.

Read `.build/mutants.out/missed.txt`, `outcomes.json` and the per-mutation logs. Cargo-mutants keeps
the previous output as `mutants.out.old`, replacing any older copy.

A surviving mutation is a lead, not automatically a bug or permission to exclude it. Strengthen the
owning assertions when observable incorrect behavior survives. Uncompilable mutations are
inconclusive, and timeouts need separate inspection. Inspect caught failures too: a production
assertion and an independent oracle observing wrong ownership provide different evidence. Passing
establishes only that the selected generated mistakes were detected, not exhaustive correctness.
