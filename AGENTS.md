# Repository instructions

Read [Style](STYLE.md), the affected [design contract](docs/DESIGN.md), its implementation and
direct tests before editing. [Contributing](CONTRIBUTING.md) covers changes and review. Use
[Development](docs/DEVELOPMENT.md) for commands and
[Testing](docs/TESTING.md#required-checks-for-a-change) to select the required checks.

## Technical constraints

- [Clients](docs/DESIGN.md#client-and-server-responsibilities) choose keys, validate artifacts and
  handle fallback. Kuna publishes whole values and accounts for files until their physical owners
  retire. Keep source, recipe, graph and annotation semantics in the client.
- Core transitions are deterministic. They don't allocate, call the OS, read clocks or draw random
  numbers.
- [Engine](docs/DESIGN.md#one-coordinator-for-the-server-and-simulator) privately owns Core. The
  server and simulator use the same jobs, completions and metadata transitions.
- Disconnect ends a request, not its issued I/O. If the physical outcome is unknown, retain the
  credit, fence, pins and storage charges until recovery or proven settlement.
- Tests need independent expected values and resource observations. Don't widen an internal API for
  tests or write a second coordinator in a harness.
- Native tests own their disposable stores and loopback listeners. Never run them against valuable
  data or a live service.

## Permissions

Keep one editing process per checkout and preserve unrelated work. Don't commit, publish, deploy,
install a service or expose a listener beyond loopback without explicit permission.
