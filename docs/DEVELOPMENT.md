# Development

Prepare a checkout, format a change and run the contributor commands from the repository root.
[Testing](TESTING.md#required-checks-for-a-change) selects completion checks and explains what their
results establish.

## Setup

Have rustup, Python 3.10+ and Node.js 22+ on `PATH`. Use the compiler in `rust-toolchain.toml` and
the single workspace `Cargo.lock`. Python fixtures need only the standard library. Node runs the
checksum-pinned local Pyright package. Neither Python nor Node is a client or server runtime.

```sh
cargo fetch --locked
cargo xtask setup
```

Setup downloads the checksum-pinned tools and locked dependencies. It doesn't change the default
toolchain, shell or hooks. Afterward, xtask uses locked offline resolution. Missing tools produce
setup instructions, not downloads. Rustup can still install a missing pinned toolchain before xtask
starts. Set `RUSTUP_AUTO_INSTALL=0` if you want that case to fail instead. All dprint plugins use
local paths, so checks cannot fetch a plugin even when dprint's cache is empty.

The workspace root owns profiles and lints. Kuna uses Rust 1.100.0. The separate ripgrep/sccache
fixture stays on Rust 1.98.0 with its own lockfile and artifact collector. Upgrading Kuna's compiler
does not qualify a new client compiler profile. Optional coverage and mutation tools have explicit
[setup commands](testing/diagnostics.md).

## Edit and check

```sh
cargo xtask fmt
cargo xtask ci
```

`ci` checks canonical formatting, selected Python lints, strict Python types, strict all-target
workspace Clippy, explicit `pub` declaration documentation and warning-denying private-item rustdoc.
It runs units, offline fixture-observer regressions, bounded simulation and release compilation. It
opens no sockets and runs no clients or benchmarks. Python regressions under `tests/offline/` use
standard `unittest` discovery, so adding an offline test does not require updating a filename list
in xtask. `docs-check` checks Rust declarations and rustdoc links, not whether prose agrees with the
code.

### Focused checks

These already run in `ci`. Use them while editing rather than repeating the entire list before it:

| Command                            | Use                                                             |
| ---------------------------------- | --------------------------------------------------------------- |
| `cargo xtask fmt-check`            | Canonical formatting, Python lints and shell syntax             |
| `cargo xtask python-check`         | Selected Ruff rules and strict Pyright across maintained Python |
| `cargo xtask docs-check`           | Explicit `pub` Rust declarations and rustdoc                    |
| `cargo xtask unit`                 | The workspace's `unit_` tests                                   |
| `cargo xtask sim`                  | The server's `sim_` tests                                       |
| `cargo test --locked -p kuna-core` | Core tests without compiling the server                         |
| `cargo tree --locked -p kuna-core` | Core's dependency direction                                     |

`cargo test --workspace` runs units, simulation and tooling. The ignored native adapter tests run
through `native`.

Run only the offline Python regressions with:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests/offline -t tests
```

Use `PYTHONPATH=tests python3 -m unittest offline.test_client` for one module. Shared daemon and
measurement controls live in `test_server_fixture.py` and `test_measurement.py`, not in benchmark or
client campaign tests. `test_resources.py` checks shared root ownership and effective native,
benchmark and standalone composition. `test_sccache.py` owns the process-inventory controls.
Executable, socket and opt-in protected tests retain their root-level entry points and separate
gates.

## Native checks

```sh
cargo xtask native
```

This exercises the built release executable with real files and loopback sockets. It also runs
ignored adapter tests in an optimized Rust test binary and maintained trace-proxy checks for partial
uploads, complete downloads and credential redaction. Tests own their storage and listeners. Report
the command, tested source/artifact and result. A workflow definition is not evidence that it ran.

Cargo artifact messages locate the `kuna` executable from `kuna-server`, even with a custom target
directory. The path is saved in `.build/binary-path`. Python launchers use `KUNA_BINARY` or that
file rather than assuming the executable is `target/release/kuna`.

## Prepare a Linux archive

On native Linux x86-64, after the normal dependency setup:

```sh
mkdir -p .build
cargo xtask package --output .build/package
```

The output must be a new directory with an existing parent, either outside the checkout or in an
ignored location. The command never installs a service or downloads tools. It needs the pinned
compiler, a C linker, GNU `readelf`, Git and tar. It builds `kuna-server`'s `kuna` target through
the same Cargo artifact-message discovery as `native`, preserving `CARGO_TARGET_DIR`. It explicitly
selects `x86_64-unknown-linux-gnu`, the pinned compiler and `-Ctarget-cpu=x86-64 -Clinker=cc`
instead of inheriting ambient Rust flags or wrappers. Release overflow checks stay enabled.

The directory contains `kuna-linux-x86_64.tar.gz`, its outer `SHA256SUMS` and the unpacked staging
tree. The archive includes source, per-file identities, the source delta, compiler/linker/libc and
ELF runtime requirements, binary hash, existing protected configuration, service templates and
operator documentation. Inspect nonignored new files before packaging: they are source inputs and
will be included. Source changes during assembly fail without a completed outer checksum file. A
failed assembly leaves its partial output for inspection. Retry in a new directory, not by reusing a
possibly foreign destination. The archive is attributable, not byte-reproducible or signed.

Follow [the operator guide](protected-access.md#use-a-prepared-linux-archive) to verify the archive
and understand its outside-checkout layout. It has no qualified capacity or client/service profile.
[Service qualification](testing/service-qualification.md#test-an-existing-binary) keeps
exact-artifact execution separate from assembly and separately authorized installation.

## Formatting

`cargo xtask fmt` formats the workspace with separate native tools:

- `cargo fmt --all` uses the toolchain in `rust-toolchain.toml` and `rustfmt.toml`.
- `.dev-tools/bin/ruff` sorts Python imports and formats `tests`.
- `.dev-tools/bin/dprint` formats Markdown, JSON and TOML selected by `dprint.json`.

`cargo xtask fmt-check` checks the same scopes without rewriting files, and adds Python lints and
shell syntax checks. `cargo xtask ci` includes this formatting gate. Rust formatting uses no
separate nightly toolchain or dprint process plugin.

Editors should format the current buffer with rustfmt or Ruff directly. They do not need to run the
workspace command or load unrelated dprint plugins for Rust and Python. Rustup selects the project's
Rust toolchain automatically. [Style](../STYLE.md#formatting-and-lints) owns formatting choices,
lint policy and caller-documentation requirements.

## Qualification commands

[Testing](TESTING.md#run-linux-qualification) covers Linux prerequisites, suite selection and run
summaries. [Hosted CI](TESTING.md#hosted-ci) explains ordinary jobs, changed-owner routing and
explicit full qualification. Detailed procedures live in the
[client](testing/client-qualification.md), [measurement](testing/measurements.md) and
[qualification-observation](testing/evidence.md) references. The
[artifact-client requirements](testing/artifact-qualification.md#qualify-a-selected-artifact-client)
cover a future second client. There isn't a separate artifact-client SDK or suite to install.

## Contributor tooling

The server and storage coordinator are Rust. Standard-library Python drives executable, released
client and measurement tests. Qualification checks observations independently of the tools that
produced them before reporting success. Node runs the contributor type checker, not the cache. Tests
build their own fixtures and own their temporary stores and listeners.

A tooling replacement must retire a complete responsibility while preserving its observations and
process ownership. Compiler-command exit is not daemon retirement. Keep shared process support until
all consumers move, and retire duplicate implementations. Preserve the
[protocol/storage and lifecycle checks](TESTING.md#test-boundaries), credential redaction and the
executing checkers' input safety and raw negative fixtures. Implementation language or two passing
copies do not establish reduced maintenance. A complete Rust migration is not a V1 release gate.
