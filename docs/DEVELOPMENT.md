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

The workspace root owns profiles and lints. Client fixtures use their own compiler and lockfile.
Optional coverage and mutation tools have explicit [setup commands](testing/diagnostics.md).

## Edit and check

```sh
cargo xtask fmt
cargo xtask ci
```

`ci` checks canonical formatting, selected Python lints, strict Python types, strict all-target
workspace Clippy, explicit `pub` declaration documentation and warning-denying private-item rustdoc.
It runs units, offline fixture-observer regressions, bounded simulation and release compilation. It
opens no sockets and runs no clients or benchmarks. `docs-check` checks Rust declarations and
rustdoc links, not whether prose agrees with the code.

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

## Native checks

```sh
cargo xtask native
```

This exercises the built release executable with real files and loopback sockets. It also runs
ignored adapter tests in an optimized Rust test binary, maintained trace-proxy checks for partial
uploads, complete downloads and credential redaction, and the lookup investigation's transport
checks. Tests own their storage and listeners. Report the command, tested source/artifact and
result. A workflow definition is not evidence that it ran.

Cargo artifact messages locate the `kuna` executable from `kuna-server`, even with a custom target
directory. The path is saved in `.build/binary-path`. Python launchers use `KUNA_BINARY` or that
file rather than assuming the executable is `target/release/kuna`.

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
summaries. [Hosted CI](TESTING.md#hosted-ci) explains ordinary jobs and opt-in qualification.
Detailed procedures live in the [client](testing/client-qualification.md),
[measurement](testing/measurements.md) and [retained-evidence](testing/evidence.md) references. The
[artifact-client requirements](TESTING.md#qualify-a-selected-artifact-client) cover a future second
client. There isn't a separate artifact-client SDK or suite to install.

## Contributor tooling

The server and storage coordinator are Rust. Standard-library Python drives executable, released
client and measurement tests. It also verifies retained observations independently of the tools that
produced them. Node runs the contributor type checker, not the cache. Tests build their own fixtures
and own their temporary stores and listeners.

Changing a tool's implementation language is useful when it replaces a complete responsibility,
retires the old owner and preserves independent observations. More Rust or two passing
implementations don't by themselves reduce maintenance. A complete Rust migration isn't a V1 goal or
release gate.

Process ownership matters here too. A compiler command ending doesn't establish sccache daemon
retirement, just as a successful cache response doesn't prove all filesystem owners have settled. A
tooling replacement must preserve malformed-HTTP checks, store protection and locking,
corruption/cleanup cases, post-header EOF, redaction and independently observed process/resource
retirement. Verifiers must retain exact decoder behavior and raw negative fixtures. Keep shared
process support until every consumer has moved, and retire duplicate implementations rather than
maintaining two answers indefinitely.
