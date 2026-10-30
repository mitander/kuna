# Contributing

Start with [README](README.md) to build and run Kuna, then read [Style](STYLE.md) and the affected
[design contract](docs/DESIGN.md). Before changing behavior, name the invariant and an observation
that could expose its violation. Read the implementation and direct tests, then inspect the finished
diff.

## Setup

Prepare the pinned tools from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
```

[Development](docs/DEVELOPMENT.md#setup) lists prerequisites, tool pins and focused commands. Setup
is explicit. Later checks work offline and do not install missing tools or change your shell.

## Make a change

```sh
cargo xtask fmt
cargo xtask ci
```

Use [Testing](docs/TESTING.md#required-checks-for-a-change) to select additional checks. File/socket
work and cross-cutting runtime changes also need `cargo xtask native`. Put regressions at their
[owning boundary](docs/TESTING.md#test-boundaries). Keep expected values and semantic snapshots
independent of the implementation.

Preserve architectural contracts through refactors. Metadata changes go through the
[coordination owner](docs/DESIGN.md#selected-coordinator-boundary), shared by serving and modeled
execution. An intentional design change must update its owning explanation with the reason,
consequences and affected checks. [Style](STYLE.md#documentation-responsibilities) describes the
documentation owners.

Each checkout must have one editing process. Preserve unrelated edits and user data. Do not widen
internals into a testing SDK or create another cache/client harness.

## Checks and review

Changes to recovery, publication, access control or hostile-input handling require independent
read-only review. Client, benchmark and exact-artifact changes follow the
[change-to-check table](docs/TESTING.md#required-checks-for-a-change). Cross-compilation is not
runtime evidence. Missing required tests or review means the work is incomplete.

`cargo xtask docs-check` checks explicit `pub` Rust declarations and rustdoc links.
[Style](STYLE.md#documentation-and-checks) defines the caller-facing documentation contract. Review
the explanation as well as its presence.

Full Linux qualification is opt-in. [Hosted CI](docs/TESTING.md#hosted-ci) defines the `qualify:`
subject exception, manual selection and result requirements. An authorized local commit may precede
the long checks, but required qualification must complete against the source you will merge.
Ordinary green CI cannot substitute for it.

## Permissions

Kuna is under development, not an installed or remotely exposed service. **Do not commit, publish,
deploy, install a service or expose a listener beyond loopback without explicit permission.**

Coding agents should also read [AGENTS.md](AGENTS.md).
