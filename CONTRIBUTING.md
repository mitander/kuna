# Contributing

Kuna's interesting changes usually cross a boundary: a file becomes visible, a reader lets go, or a
late completion arrives after its request has gone. Start with the behavior you want to change and
an observation that would tell you it went wrong. Then follow that operation through the
[design](docs/DESIGN.md), implementation and direct tests.

[README](README.md) gets the server running. This page gets a change ready for review.
[Style](STYLE.md) covers expressing ownership and control flow in the code.

## Setup

Prepare the pinned tools from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
```

[Development](docs/DEVELOPMENT.md#setup) lists prerequisites, tool pins and focused commands. Setup
is explicit. Once the pinned toolchains and tools are present, checks work offline without changing
your shell. Development also explains how to disable rustup's automatic toolchain installation.

## Make a change

```sh
cargo xtask fmt
cargo xtask ci
```

Use [Testing](docs/TESTING.md#required-checks-for-a-change) to select additional checks. File/socket
work and cross-cutting runtime changes also need `cargo xtask native`. Put regressions at their
[owning boundary](docs/TESTING.md#test-boundaries). Keep expected values and semantic snapshots
independent of the implementation.

Keep the [client boundary](docs/DESIGN.md#artifact-and-client-contract) in view. Clients decide
identity, applicability and fallback. Kuna publishes complete bytes and settles the work that owns
them. A new artifact type doesn't need server-owned recipes or workflow semantics.

Metadata changes go through the
[coordination owner](docs/DESIGN.md#production-coordination-and-simulation), shared by serving and
modeled execution. Tests exercise that owner rather than a second coordinator or a wider testing
API. The [guarantee map](docs/TESTING.md#artifact-contract-evidence) shows where to observe each
promise.

Inspect the finished diff, including its explanation. If a design changes intentionally, document
why, what it costs and which checks cover it. [Style](STYLE.md#documentation-responsibilities)
points to the right page. Keep one editing process per checkout and preserve unrelated work.

## Checks and review

Changes to recovery, publication, access control or hostile-input handling require independent
read-only review. Client, benchmark and exact-artifact changes follow the
[change-to-check table](docs/TESTING.md#required-checks-for-a-change). Cross-compilation is not
runtime evidence. Missing required tests or review means the work is incomplete.

`cargo xtask docs-check` checks explicit `pub` Rust declarations and rustdoc links.
[Style](STYLE.md#caller-facing-documentation) defines the caller-facing documentation contract.
Review the explanation as well as its presence.

Changed qualification owners automatically select their complete unprivileged Linux lanes.
[Hosted CI](docs/TESTING.md#hosted-ci) defines the finite routing, `qualify:` subject exception,
manual selection and result requirements. Review still classifies semantic changes that paths cannot
identify. An authorized local commit may precede the long checks, but required qualification must
complete against the source you will merge. Ordinary green CI cannot substitute for it. Privileged
guest and installed-service qualification remain separately authorized.

## Permissions

Development commands use disposable stores and loopback listeners. Never point a test at valuable
data or a live service. A local test run doesn't install Kuna or authorize changes to an existing
deployment.

Coding agents should also read [AGENTS.md](AGENTS.md).
