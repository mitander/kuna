# Coverage and mutation diagnostics

Use coverage to find code the tests may have missed. Use mutation testing when the code ran but you
want to know whether its assertions would notice a mistake. Neither has a percentage target, and
neither replaces the [required checks](../TESTING.md#required-checks-for-a-change).

## Inspect test coverage

On Linux, from the repository root after [normal setup](../DEVELOPMENT.md#setup):

```sh
cargo xtask setup coverage
cargo xtask coverage
```

Coverage setup adds LLVM components to the pinned toolchain and installs cargo-llvm-cov, the offline
test dependencies and coverage.py under `.dev-tools`. Ordinary setup doesn't install the coverage
tools. macOS profiling isn't supported.

Open the two index pages printed on success. Each run writes to a fresh directory under
`.build/coverage/`. To choose another new or empty directory:

```sh
cargo xtask coverage --output .build/coverage-report
```

Collection runs offline with disposable stores and loopback sockets. Keep the source unchanged while
it runs. The command uses temporary build and profile directories under `.build/` regardless of
`CARGO_TARGET_DIR`. It doesn't update `.build/binary-path`. If a command fails, read its terminal
output and retry in a fresh directory. Don't use partial reports from the failed run.

### Read the reports

- **Rust** (`rust/html/index.html`): cargo-llvm-cov runs release tests for Core, Engine and the
  server, including simulation and ignored native tests but not `protected_operator_diagnosis`. The
  line and region report filters out simulation, replay and native test files. Inline tests can
  still count. It doesn't cover xtask, doctests or Rust code run by Python.
- **Python** (`python/html/index.html`): coverage.py measures statements and branches in the offline
  pytest run, then appends data from the executable and transport backend tests. Those run under
  `unittest` outside the offline socket guard. The executable tests use a separate uninstrumented
  release build. The report omits offline and root `test_*.py` files and doesn't trace child
  processes.

Neither report proves that every test contributed data. Killed processes can leave no counts.
Coverage doesn't run nginx, released clients or the sustained trial.

After changing collection or setup, run `ci`, `native` and Linux `coverage` on the finished inputs.

## Challenge accounting and ownership tests

```sh
cargo xtask setup mutants
cargo xtask mutants --list
cargo xtask mutants
```

Setup builds cargo-mutants with its published lockfile under `.dev-tools` using the pinned compiler.
The runner works offline in a disposable source copy. It runs optimized Core/Engine units and the
server's simulation observers, not ignored native or Python/client tests.

[`.cargo/mutants.toml`](../../.cargo/mutants.toml) targets cancellation charge transfer, last-reader
release, retired-credit rejection and namespace-fence release. Inspect `--list` when changing the
selection. The command doesn't accept arbitrary scope or in-place overrides.

Start with `.build/mutants.out/missed.txt`, `outcomes.json` and the per-mutation logs. The previous
run moves to `mutants.out.old`, replacing the older copy. A surviving mutation is worth
investigating: if it changes observable behavior, strengthen the test at that boundary. An
uncompilable mutant is inconclusive. Investigate timeouts separately. For a caught mutant, check
_why_ it failed. An invariant panic and an oracle catching the wrong reader version tell you
different things.
