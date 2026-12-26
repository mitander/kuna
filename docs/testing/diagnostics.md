# Coverage and mutation diagnostics

Use coverage to find code that never ran. Use mutation testing when the code ran but you want to
know whether its assertions would notice a mistake. Neither has a percentage target, and neither
replaces the [required checks](../TESTING.md#required-checks-for-a-change).

## Inspect test coverage

On Linux, from the repository root after [normal setup](../DEVELOPMENT.md#setup):

```sh
cargo xtask setup coverage
cargo xtask coverage
```

Coverage setup adds LLVM components to the pinned toolchain and installs cargo-llvm-cov and
coverage.py under `.dev-tools`. Ordinary setup doesn't install them. macOS profiling isn't
supported.

Each `running` line names the phase log. If collection fails, check the last failed phase and
`summary.json`. On success, open the printed Rust and Python HTML reports under
`.build/coverage/run-*`. Each run gets a new directory. To choose another new or empty directory:

```sh
cargo xtask coverage --output .build/coverage-report
```

Collection runs offline, with fixture-owned loopback sockets and no released clients or sustained
trial. It locks out concurrent coverage runs and rejects source changes during collection.
Instrumented builds go in `.build/coverage-target` regardless of `CARGO_TARGET_DIR`, so the run
won't overwrite `.build/binary-path` or produce the binary for qualification. Like `native`, it
excludes the opt-in nginx diagnosis. Still run ordinary checks on uninstrumented builds.

### Read the reports

| Report                   | Includes                                                                                                                              | Limits                                                                                                                                                                                   |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rust/html/index.html`   | Line and region execution in Core, Engine and server from units, simulation, ignored native adapter tests and Python executable tests | No nightly branch or doctest coverage. Excludes xtask, simulation/replay sources, dedicated test files and test-only adapter faults. Inline tests and shared dispatch files still count. |
| `python/html/index.html` | Statement and branch execution from `tests/offline/` discovery and root-level executable/proxy tests                                  | Excludes the offline test package and root `test_*.py` bodies, but includes unexecuted tooling modules. Python child processes aren't separately traced.                                 |

`summary.json` records status, command logs, timings and source/binary digests. `source-sha256.txt`
identifies the inputs. Python JSON and parser-counter exports let the runner check collection.
There's no combined score. Missing data, failed tests or changed source fail the run.

### Check coverage from killed servers

The executable tests terminate servers with SIGTERM and SIGKILL. Flushing profiles only on graceful
exit would lose results from these runs. Linux instrumented builds use LLVM runtime counter
relocation to map counters continuously to a file. The production executable needs no profiling
endpoint.

Two controls upload and fetch literal bytes through the process fixture, then terminate the server.
The runner independently merges each PID's profile and requires executed lines in the production
HTTP parser. An all-zero profile file doesn't count. `collection.json` records each PID and its
parser line count.

The runner also checks the executed functions in each `covered-family-*.log`. The Rust workspace run
must show a specific unit test and simulation, and the native run must show a specific ignored test.
All three families use the parser, so the Python run must show both `kuna::server::execute` and
`kuna::protocol::parse`. If a required function is missing, check the test selection and profile
names before updating the [collector](../../tests/kuna_tooling/coverage_run.py) for a rename. These
checks show that each family contributed data, not that every test ran or that storage is durable.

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
