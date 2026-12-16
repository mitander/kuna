# Contributing

Start with the operation you're changing. For a replacement, a 201 tells you the PUT succeeded. Can
the reader that opened the old file still finish? Follow the
[replacement example](docs/DESIGN.md#replacement-with-an-active-reader), then choose a
[test that can observe the old descriptor](docs/TESTING.md#what-the-tests-establish).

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
  the return code.
- **Documentation** changes with the promise, limit or procedure. Update the
  [owning guide](docs/README.md), its summaries and the check that would catch a regression.
  [Style](STYLE.md#documentation-responsibilities) explains where each fact belongs. Run
  [documentation checks](docs/DEVELOPMENT.md#check-documentation) and try changed examples.

## Before review

Run the [checks for your change](docs/TESTING.md#required-checks-for-a-change) and report what you
observed. Recovery, publication, access control, hostile-input handling and qualification acceptance
need independent read-only review. Test installed-package changes against the actual archive, not a
rebuild. Privileged and installed-service tests require a separately authorized disposable guest.

[Hosted CI](docs/TESTING.md#hosted-ci) runs macOS checks and Linux client and protected-access jobs
on pull requests. Required checks must pass on the source to merge.
