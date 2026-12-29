# Development

To [run Kuna from source](../README.md#start-kuna), you only need the Rust build tools. To change
it, you'll also need Python for the executable tests, client builds and capacity trial, and Node for
Pyright. The server doesn't need either runtime. The optional
[installed service checks](gateway.md#installed-boot-and-restart) use the host's Python.

## Setup

From the repository root with rustup, Python 3.10+ and Node.js 22+ on `PATH`. Setup needs `venv` and
`ensurepip`. The offline process tests need `os.waitid` to observe a child without reaping it. On
macOS, check `python3 -c 'from os import waitid'` or use Python 3.14.

```sh
cargo fetch --locked
cargo xtask setup
```

The workspace pins Rust 1.100.0 in `rust-toolchain.toml` and uses one `Cargo.lock`. The
ripgrep/sccache fixture has its own lockfile, output collector and compiler (Rust 1.98.0). Changing
the server compiler doesn't change the client workload.

`cargo fetch --locked` prepares the workspace dependencies before the offline `xtask` alias can
start. Setup downloads the checksum-pinned contributor tools without changing shell configuration,
hooks or the default toolchain. It installs Ruff, pytest and pytest-socket from hash-pinned wheels
in `.dev-tools/python`. You don't need to activate the environment. Subsequent checks use locked,
offline resolution and local dprint plugins. If a tool is missing, the check asks for setup rather
than fetching it. Rustup itself can still install a missing toolchain _before_ xtask starts. Set
`RUSTUP_AUTO_INSTALL=0` to make that fail instead.
[Coverage and mutation testing](testing/diagnostics.md) have separate setup commands.

To switch Python interpreters, move `.dev-tools/python` aside first. Run `cargo xtask setup` with
that `python3` on `PATH`, then `cargo xtask setup coverage` if you use Linux coverage.

## Edit and check

Use the [source map](README.md#read-the-code) to find the tests for your change and the focused
commands below to run them while editing. For the ordinary offline check, run:

```sh
cargo xtask fmt
cargo xtask ci
```

`ci` checks formatting, Python lints and types, all-target Clippy, documentation and Rust test
selection. It runs unit tests, offline Python tests, bounded simulation and a release build. For
sockets, clients or capacity measurements, see
[required checks by change](TESTING.md#required-checks-for-a-change).

After setup, `fmt` and `fmt-check` don't need Node or Pyright. `python-check` needs Ruff and Pyright
with Node.js 22+, but not rustfmt, dprint or its plugins.

| Focused command                    | What it checks                                                               |
| ---------------------------------- | ---------------------------------------------------------------------------- |
| `cargo xtask fmt-check`            | Formatting, Python lints and shell syntax                                    |
| `cargo xtask python-check`         | Selected Ruff rules and strict Pyright across maintained Python              |
| `cargo xtask docs-check`           | Local links, fenced code blocks and compiled Rust documentation              |
| `cargo xtask audit`                | Rust test names, ignore status and lane selections without running the tests |
| `cargo xtask unit`                 | Workspace `unit_` tests                                                      |
| `cargo xtask sim`                  | Server `sim_` tests                                                          |
| `cargo test --locked -p kuna-core` | Core without compiling the server                                            |
| `cargo tree --locked -p kuna-core` | Core dependencies                                                            |

### Check documentation

Run `cargo xtask docs-check` offline with Python 3.10+ and the pinned Rust toolchain. It runs the
[Markdown checker](../tests/kuna_tooling/markdown.py) and builds workspace documentation with
private items included and warnings denied. The compiler checks missing docs on externally reachable
APIs. Rustdoc checks intra-doc links in compiled documentation. Review
[internal contracts](../STYLE.md#caller-facing-documentation) and inactive code separately.

The Markdown checker reads root guides, `docs/` and the
[archive README](../xtask/src/package/README.md.in). It passes each page to
[xtask's Markdown parser](../xtask/src/markdown.rs), which uses `pulldown-cmark` to distinguish
links from examples in code spans and blocks, including blocks inside quotes.

Use single-line inline links such as `[Capacity](configuration.md#capacity)`. The checker rejects
`[text][label]` links, `[label]:` definitions, unclosed fences and raw ASCII control characters
other than tabs and line endings. It checks case-sensitive paths and GitHub-style heading IDs.
Bundled guides can't link to `AGENTS.md`, which releases omit.

The checker treats a [diagram](../STYLE.md#diagrams-and-tables) like any other fenced example. It
checks that the fence closes, not the layout or event order. Inspect the rendered page. The checker
doesn't fetch external URLs. Use `cargo xtask fmt-check` for formatting.

`cargo xtask native` checks the [quick start](../README.md#quick-start) URLs, values and output
against a disposable store. It compares the capacity tables in the README and
[configuration reference](configuration.md#capacity) with a server started without overrides. Keep
the option and default in the first two columns. To run just those checks against the executable
from `cargo xtask ci`:

```sh
python3 -B tests/test_server.py ReadmeTests
```

The tests send HTTP requests directly. They don't execute shell snippets from Markdown. Try changed
commands as written too, including the terminal and directory instructions.

### Run focused tests

`cargo test --workspace` runs units, simulation and Rust tooling tests. Use the
[coverage map](testing/guarantees.md#find-a-test) to find the Python file or class. For the whole
offline suite, a list of client cases without running them, or one named case:

```sh
.dev-tools/python/bin/python -IBm pytest -c pytest.ini --confcutdir=tests tests/offline
.dev-tools/python/bin/python -IBm pytest --collect-only -q tests/offline/test_client_*.py
.dev-tools/python/bin/python -IBm pytest 'tests/offline/test_terminal.py::test_subprocess_failure_does_not_echo_arguments_or_streams[signal]'
```

CI and coverage select [pytest.ini](../pytest.ini) explicitly and only load `conftest.py` files
under `tests/`. The configuration limits discovery to `test_*.py` under `tests/offline`, loads
pytest-socket explicitly and blocks Python socket creation during tests. It doesn't sandbox
subprocesses. Unexpected thread failures and unraisable exceptions fail the run. The Markdown tests
build xtask offline to exercise the parser from `docs-check`. Use `cargo xtask native` for
executable and socket tests.

To run one group or a single case against the release executable from `ci`, pass the class or
`Class.test_method` to the server program. For example:

```sh
python3 -B tests/test_server.py RecoveryTests
python3 -B tests/test_server.py PublicationTests.test_open_get_finishes_old_value_after_same_length_replacement
```

These open real loopback sockets. To select a different executable, see
[testing an existing binary](testing/service-qualification.md#test-an-existing-binary).

## Native checks

```sh
cargo xtask native
```

`native` exercises the release executable with real files and loopback sockets and runs ignored
`native_` adapter tests in an optimized test binary. The
[operator diagnosis exercise](testing/service-qualification.md#practice-diagnosing-resource-pressure)
requires a separate command. The Unix relay tests check the declared length and exact prefix at the
receiving socket. The
[live transport suite](testing/service-qualification.md#check-transport-and-roles) checks the
resulting files through nginx and Kuna. Each fixture owns its store and listeners. Report the tested
source or executable along with the command and result.

xtask finds `kuna-server`'s `kuna` executable from Cargo artifact messages, including with a custom
`CARGO_TARGET_DIR`. It saves the path in `.build/binary-path`. Python launchers use `KUNA_BINARY` or
that file, not a hardcoded `target/release/kuna`.

## Prepare a Linux archive

On native Linux x86-64 with the pinned compiler, a C linker, GNU `readelf`, Git and GNU tar:

```sh
mkdir -p .build
cargo xtask package --output .build/package
```

Pick a new output directory with an existing parent, outside the checkout or in an ignored location.
Inspect nonignored new files **before** packaging: they go into the source snapshot too. The command
doesn't download tools or install a service.

The build selects `x86_64-unknown-linux-gnu` and `-Ctarget-cpu=x86-64 -Clinker=cc`, with release
overflow checks enabled. It retains `CARGO_TARGET_DIR` but doesn't inherit ambient Rust flags or
compiler wrappers. As in `native`, Cargo identifies the binary.

For a release, use a fresh, clean checkout of the intended revision and pass the intended tag:

```sh
cargo xtask package --release-tag v0.2.0 --output .build/release
```

This checks the tag against Cargo's resolved `kuna-server` version before assembly. It neither
creates a tag nor publishes anything. Each release source file must match its blob in that commit,
except `AGENTS.md` files, which the release archive omits. Build with neutral checkout, home, Cargo,
toolchain and target paths. Both the binary and the verbose Cargo log can contain absolute paths.
Don't put credentials in the build environment. Review the binary strings, logs, source and the
`tar -tvzf` member listing before release. Archive headers use numeric owner and group zero rather
than the builder's identity.

The output contains the staged tree, `kuna-linux-x86_64.tar.gz` and an outer `SHA256SUMS`. Inside
are the binary, source, per-file hashes, Git delta, compiler/linker/libc and ELF runtime
requirements, nginx configuration, service templates and operator docs. `licenses/` holds the pinned
standard library's notices and the locked crates' redistribution texts. Review the actual
dependencies and their terms again when the lockfile or toolchain changes. These identify the inputs
and binary. They aren't a signature or a promise of byte-reproducible builds. A source change during
assembly fails the build without a completed outer checksum file. Inspect partial output in place
and retry in a new directory.

[Verify and unpack the archive](protected-access.md#use-a-prepared-linux-archive) outside the
checkout. Test [that binary](testing/service-qualification.md#test-an-existing-binary), not a
rebuild, when checking package behavior. Installed-service trials require a separately authorized
disposable environment.

Keep the final archive and checksum file from that run unchanged. Check that the release tag names
the manifest's exact source revision and that the tag and assets haven't been published already. The
push and tag checks run tests, not release uploads. After publication, download both files through
the public consumer route without maintainer credentials. Verify the archive and executable against
the qualified digests and
[start and verify the service](protected-access.md#start-and-verify-the-service) from the downloaded
archive. Testing a file from the build directory doesn't test the download.

## Formatting

`cargo xtask fmt` runs the pinned rustfmt for Rust, Ruff for Python imports and layout, and dprint
for Markdown, JSON and TOML. `fmt-check` checks the same files without writing, plus lints and shell
syntax. An editor can run rustfmt or Ruff directly on the current file. No separate nightly
formatter is needed. See [Style](../STYLE.md#formatting-and-lints) for lint policy.

## Contributor tooling

Start with [Linux qualification](TESTING.md#run-linux-qualification) for the released client or
[measurements](testing/measurements.md) for sustained capacity. Each new application needs its own
[reference workload](testing/artifact-qualification.md#qualify-a-selected-artifact-client).

To trace a run, start at [`QualificationRun.execute`](../tests/kuna_tooling/run.py). It saves the
executable and selects the phases. The console shows each phase's status and elapsed time. The log
names are relative to the output directory. Read `summary.json` for the recorded results and the
named log for the command's output.

The [client journey](../tests/kuna_tooling/client/journey.py) and
[capacity scheduler](../tests/kuna_tooling/capacity/steady.py) schedule the builds and requests.
[Separate checks](testing/evidence.md#keep-acceptance-independent-of-the-workload) specify which
results to expect. If the driver skips a build, the checker still expects its outputs.

### Print a human-readable report

Print the outcome first, then one `label: value` per line. Keep IDs, paths and states whole. Let the
terminal wrap plain text. For progress use a short phase name, not command arguments or environment
variables. [xtask](../xtask/src/terminal.rs) sends progress to stderr and reports to stdout.
[Python tools](../tests/kuna_tooling/terminal.py) use `event` and `failure` for progress and
`printable` for external text. `saved` records an observation, not a passing check. Keep secrets out
of diagnostics and progress out of captured bytes, JSON and replay output.

Preview the output with `cargo xtask help` and `cargo xtask audit`. Try a narrow window and redirect
stdout to a file. For a failure, run `cargo xtask unknown` and check stderr for the command name and
next action. Leave Cargo and test runner output in their native formats.
