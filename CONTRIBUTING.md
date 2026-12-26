# Contributing

Use the [source map](docs/README.md#read-the-code) to find the implementation and tests for the
behavior you're changing. Follow a request through any work that continues after the response.

For example, a PUT can return 201 while a reader still has the old file open. The
[replacement example](docs/DESIGN.md#replacement-with-an-active-reader) shows how long both versions
count against capacity. In the
[worker tests](crates/kuna-server/src/server/native_tests/workers.rs),
`native_worker_close_holds_pin_and_credit_before_and_after_physical_closure` pauses a worker before
and after `close` to check when the coordinator releases the pin and credit.

## Build and check

From the repository root with the [prerequisites](docs/DEVELOPMENT.md#setup) installed:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask fmt
cargo xtask ci
```

Setup fetches the tools. Checks run offline once the pinned tools and toolchains are installed. Use
[focused commands](docs/DEVELOPMENT.md#edit-and-check) while editing. For file, socket or
cross-cutting runtime changes, also run `cargo xtask native`. Use only disposable stores and
loopback listeners.

<a id="what-belongs-where"></a>

## Where changes belong

- **Clients** choose keys, validate hits and handle fallback. A new
  [artifact format](docs/client.md) shouldn't require a server-side recipe.
- **[Engine](docs/DESIGN.md#one-coordinator-for-the-server-and-simulator)** owns metadata changes
  for the server and simulator. Exercise its production transitions. Don't widen a test API or build
  another coordinator.
- **Tests** need independent expectations. If unlink fails, check the file and its charge, not just
  the return code. [Decide what to keep](docs/TESTING.md#decide-what-to-keep) before turning an
  investigation into a permanent tool.
- **Documentation** changes with the promise, limit or procedure. Update the
  [owning guide](docs/README.md), its summaries and the check that would catch a regression.
  [Style](STYLE.md#documentation-responsibilities) explains where each fact belongs.

## Check the reading path

Follow the links a reader would use to reach the section you changed. An operator investigating
[a 507 with space left on disk](docs/protected-access.md#diagnose-storage-and-resource-pressure)
needs a check they can run without reading the whole design. Explain why a pinned file still counts
beside the accounting example. Keep the exact sequence of events in the test.

Run the [documentation checks](docs/DEVELOPMENT.md#check-documentation) and try changed examples.
Follow links into the middle of a page too. A result for an older binary needs its version and
limits next to the numbers, even if the introduction already mentions them.

## Before review

Run the [checks for your change](docs/TESTING.md#required-checks-for-a-change) and report what you
observed. Recovery, publication, access control, hostile-input handling and qualification acceptance
need independent read-only review. Test installed-package changes against the actual archive, not a
rebuild. Privileged and installed-service tests require a separately authorized disposable guest.

[Hosted CI](docs/TESTING.md#hosted-ci) runs macOS checks and Linux client and protected-access jobs
on pull requests. Required checks must pass on the source to merge.
