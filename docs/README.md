# Kuna documentation

[Try Kuna locally](../README.md#quick-start) to store, replace and inspect an artifact. These guides
describe this checkout. For a downloaded archive, use its bundled operator guide or the
[0.1.0 release notes](releases/0.1.0.md).

## Write a client

- [Cache a generated artifact](client.md): choose the key before doing the work, validate a hit and
  handle a lost PUT reply.
- [Check the HTTP protocol](DESIGN.md#http-protocol): routes, methods and framing. See
  [request limits](configuration.md#fixed-limits) and
  [what failures mean](DESIGN.md#what-failures-mean-for-clients-and-the-server) for rejected or
  interrupted requests.
- [Try sccache](sccache.md): check for compiler hits after a clean rebuild.

## Run a cache

| I want to…                              | Start here                                                                                                                                            |
| --------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Choose a directory and listener         | [Startup options](configuration.md#startup-options)                                                                                                   |
| Set capacity                            | [Defaults and bounds](configuration.md#capacity) · [Size a store](configuration.md#size-a-store)                                                      |
| Share a cache across machines           | [Protected access](protected-access.md)                                                                                                               |
| Check availability                      | [Inspect the service](protected-access.md#connect-clients-and-operators) · [Readiness](DESIGN.md#readiness)                                           |
| Investigate a 507                       | [Diagnose resource pressure](protected-access.md#diagnose-storage-and-resource-pressure) · [Storage accounting](DESIGN.md#logical-storage-accounting) |
| Restart or replace an installed service | [Stop and restart](protected-access.md#stop-and-restart) · [Replace or remove](protected-access.md#replace-recover-and-remove)                        |

## Change Kuna

Start with [Contributing](../CONTRIBUTING.md) to prepare a change for review.

- [Design](DESIGN.md) explains publication, resource ownership and recovery.
- [Development](DEVELOPMENT.md) covers setup, focused commands and packaging.
- [Testing](TESTING.md#required-checks-for-a-change) lists the checks and review each change needs.
- [Style](../STYLE.md) covers code, rustdoc and Markdown.

To investigate a failure, [replay a simulation](testing/simulation.md#replay-a-failure),
[diagnose a PUT timeout](testing/measurements.md#diagnose-a-put-timeout) or
[read qualification results](testing/evidence.md#read-completed-results).
