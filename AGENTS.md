# Contributing

What must you know before changing Kuna? Start with [README](README.md) to build and run it, then
read [STYLE](STYLE.md) and the affected contracts in [DESIGN](docs/DESIGN.md). Use
[TESTING](docs/TESTING.md#required-checks-for-a-change) to select completion checks.

## Setup

Run these commands from the repository root:

- Prepare a checkout with `cargo fetch --locked`, then `cargo xtask setup`.
- Format with `cargo xtask fmt` and finish an ordinary change with `cargo xtask ci`.
- Add `cargo xtask native` for file/socket work and cross-cutting runtime changes.

Use the compiler from `rust-toolchain.toml` and the workspace `Cargo.lock`. Python fixtures use only
the standard library. After setup, checks work offline without installing tools. The deterministic
`ci` gate opens no sockets. [Setup and focused checks](docs/TESTING.md#setup-and-commands) cover
prerequisites and individual commands.

<a id="making-a-change"></a>

## Make a code change

Before editing behavior, name the invariant and an observation that could expose its violation. Keep
expected values and semantic snapshots independent of the implementation. Read the changed functions
in full, inspect the finished diff and run the required checks.

Metadata changes must go through the designated owner in
[DESIGN](docs/DESIGN.md#coordination-and-resource-ownership). Its
[coordination contract](docs/DESIGN.md#selected-coordinator-boundary) defines the relationship
between serving, modeled execution and settlement.

Each checkout must have one editing process. Preserve unrelated edits and user data. Put tests at
their [owning boundary](docs/TESTING.md#test-boundaries), without widening internals into a testing
SDK or creating another cache/client harness.

Preserve architectural contracts through refactors. An intentional design change must update the
owning explanation with its reason, consequences and affected checks. Follow
[documentation responsibilities](STYLE.md#documentation-responsibilities) rather than duplicating
contracts or implementation status here.

<a id="checks-and-evidence"></a>
<a id="run-checks-and-report-their-limits"></a>

## Checks and review

Changes to recovery, publication, access control or hostile-input handling require independent
read-only review. Client, benchmark and exact-artifact changes follow the
[change-to-check table](docs/TESTING.md#required-checks-for-a-change). Cross-compilation is not
runtime evidence. Missing required tests or review means the work is incomplete.

`cargo xtask docs-check` checks explicit `pub` Rust declarations and rustdoc links.
[STYLE](STYLE.md#documentation-and-checks) defines the caller-facing documentation contract. Review
the explanation as well as its presence.

<a id="request-the-long-linux-lanes"></a>

### Hosted qualification

Full Linux qualification is opt-in. [Hosted CI](docs/TESTING.md#hosted-ci) defines the `qualify:`
subject exception, manual selection and result requirements. An authorized local commit may precede
the long checks, but required qualification must complete against the source you will merge.
Ordinary green CI cannot substitute for it.

<a id="keep-live-actions-explicit"></a>

## Commits and deployment permissions

Kuna is under development, not an installed or remotely exposed service. **Do not commit, publish,
deploy, install a service or expose a listener beyond loopback without explicit permission.**
