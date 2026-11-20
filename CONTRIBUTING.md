# Contributing

Start with the operation you're changing. If it's replacement, for example, the interesting question
isn't just whether the PUT returns 201. Can a reader that opened the old version finish reading it?
[Design](docs/DESIGN.md) describes the ordering. [Testing](docs/TESTING.md#test-boundaries) points
to the tests that can observe it.

## Build and check

From the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask fmt
cargo xtask ci
```

[Development](docs/DEVELOPMENT.md#setup) lists the prerequisites and focused checks. Setup fetches
the tools explicitly. With the pinned tools and toolchains installed, the checks run offline. For
file, socket or cross-cutting runtime changes, also run `cargo xtask native`. For client, package,
benchmark or access changes, use the
[change-to-check table](docs/TESTING.md#required-checks-for-a-change).

## What belongs where

Clients choose the key, decide whether a hit applies and handle fallback. New artifact formats
shouldn't require new server-side recipes. Inside Kuna,
[Engine](docs/DESIGN.md#production-coordination-and-simulation) owns metadata changes for both the
real server and the simulator. Exercise its production transitions rather than widening a test API
or implementing another coordinator.

Keep expected values independent of the code under test. If unlink fails, check the file and its
charge, not just the return code. When the design changes, explain the tradeoff and update the
checks that would catch a regression. [Style](STYLE.md) covers code conventions and
[caller-facing rustdoc](STYLE.md#caller-facing-documentation). `cargo xtask docs-check` checks
shared declarations and members, including restricted visibility, and rustdoc links. It can't check
that the contract you wrote is true.

## Before review

Read the finished diff. Changes to recovery, publication, access control or hostile-input handling
need independent read-only review. Qualify an exact artifact by running it, not by cross-compiling a
replacement. A missing required check or review leaves the change incomplete.

[Hosted CI](docs/TESTING.md#hosted-ci) selects full unprivileged Linux runs for changes to client,
benchmark and protected-access tooling. Check the selection: a production change can affect a client
without touching its fixtures. The `qualify:` subject and manual dispatch cover cases that paths
miss. A local commit can precede the long checks, but they must pass on the source to merge.
Privileged guest and installed-service checks require separate authorization.

Tests use disposable stores and loopback listeners. Don't use valuable data or a live service. Keep
one editing process per checkout and leave unrelated work intact. For coding agents, see
[AGENTS.md](AGENTS.md).
