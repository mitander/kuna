# Repository instructions

Kuna is a bounded artifact cache written in Rust, with experimental sccache compatibility. Use
[Contributing](CONTRIBUTING.md) for setup, changes and review, [Development](docs/DEVELOPMENT.md)
for commands, and [Testing](docs/TESTING.md#required-checks-for-a-change) to select completion
checks. Read [Style](STYLE.md), the affected design contract, implementation and direct tests before
editing.

## Technical constraints

- Clients own reusable-work identity, artifact applicability and fallback. Kuna owns complete-byte
  publication and physical-resource settlement. Follow the
  [artifact/client contract](docs/DESIGN.md#artifact-and-client-contract). Keep application-specific
  source, recipe, graph and annotation semantics out of the server.
- Core transitions are deterministic. They do not allocate, call the OS, read clocks or generate
  randomness.
- Engine privately owns Core. Serving and simulation share its operation and settlement lifecycle.
  Follow the [coordination contract](docs/DESIGN.md#selected-coordinator-boundary).
- A request ending does not settle its issued work. Unknown physical outcomes retain credits,
  fences, pins and storage obligations until recovery or proven settlement resolves them.
- Tests need independent expected values and resource observations. Do not widen internal APIs for
  tests or duplicate the coordinator in a harness.
- Native tests own their stores and loopback listeners. Never use valuable data or live services.

## Permissions

Keep one editing process per checkout and preserve unrelated work. Do not commit, publish, deploy,
install a service or expose a listener beyond loopback without explicit permission.

## Earlier contributor links

Existing links into this file now lead to [Contributing](CONTRIBUTING.md):

- <a id="making-a-change"></a>[Make a change](CONTRIBUTING.md#make-a-change)
- <a id="checks-and-evidence"></a><a id="run-checks-and-report-their-limits"></a>[Checks and review](CONTRIBUTING.md#checks-and-review)
- <a id="request-the-long-linux-lanes"></a>[Hosted qualification](docs/TESTING.md#hosted-ci)
- <a id="keep-live-actions-explicit"></a>[Permissions](CONTRIBUTING.md#permissions)
