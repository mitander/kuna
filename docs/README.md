# Kuna documentation

[Try Kuna locally](../README.md#quick-start) to store two versions of an artifact, inspect what they
cost and fetch the second version after restart. These guides describe **this checkout**. For the
published Linux archive, use the [0.1.0 guide and results](releases/0.1.0.md). It uses a different
nginx setup.

<a id="write-a-client"></a>

## Use the cache

- **I generate an artifact.** [Write a client](client.md). Start with a key you can compute before
  doing the work. Check the [HTTP protocol](DESIGN.md#http-protocol) and
  [failure cases](DESIGN.md#what-failures-mean-for-clients-and-the-server) when handling replies.
- **I compile Rust.** [Try a clean rebuild with sccache](sccache.md). A compiler hit and a faster
  build are [different results](DESIGN.md#why-sccache-remains-experimental).
- **I need to know if caching helps.**
  [Compare with an uncached run](testing/artifact-qualification.md#qualify-a-selected-artifact-client).
  Include the cost of a failed lookup, not just a warm hit.

## Run a cache

| Task                                        | Start here                                                                                                                                                      |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Choose a directory, endpoint and capacity   | [Startup options](configuration.md#startup-options) · [Size a store](configuration.md#size-a-store) · [Fixed limits](configuration.md#fixed-limits)             |
| Share a cache across machines               | [Protected access](protected-access.md) · [Client and operator roles](protected-access.md#connect-clients-and-operators)                                        |
| Check whether the service is accepting work | [Inspect the service](protected-access.md#connect-clients-and-operators) · [Readiness states](DESIGN.md#readiness)                                              |
| Investigate a 507 with free disk space      | [Diagnose resource pressure](protected-access.md#diagnose-storage-and-resource-pressure) · [What counts against capacity](DESIGN.md#logical-storage-accounting) |
| Restart or replace an installed service     | [Stop and restart](protected-access.md#stop-and-restart) · [Replace or remove](protected-access.md#replace-recover-and-remove)                                  |

## Read the code

Start with [one PUT](DESIGN.md#follow-a-put-in-the-source). The same operation crosses three Rust
crates. Pick the question you're trying to answer:

| Question                               | Design                                                                           | Implementation and tests                                                                                                                         |
| -------------------------------------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Which version can a reader see?        | [Replacement with an active reader](DESIGN.md#replacement-with-an-active-reader) | [Core transitions](../crates/kuna-core/src/transitions.rs) · [Reader histories](../crates/kuna-server/src/simulation/reads.rs)                   |
| Can another request use this key yet?  | [Namespace fences](DESIGN.md#namespace-fences)                                   | [Engine operations](../crates/kuna-engine/src/operation.rs) · [Conflicting jobs](../crates/kuna-server/src/simulation/namespace.rs)              |
| Who finishes a write after disconnect? | [Disk jobs and the HTTP driver](disk-jobs.md)                                    | [Completion routing](../crates/kuna-server/src/server/jobs.rs) · [Worker tests](../crates/kuna-server/src/server/native_tests/workers.rs)        |
| What survives a crash?                 | [Storage and recovery](DESIGN.md#storage-ownership-and-recovery)                 | [Files](../crates/kuna-server/src/files.rs) · [Restart during replacement](../crates/kuna-server/src/server/native_tests/workers/replacement.rs) |

<a id="change-kuna"></a>

## Change and test Kuna

[Contributing](../CONTRIBUTING.md) covers a change from setup to review. Use
[Development](DEVELOPMENT.md) for commands, [Testing](TESTING.md#required-checks-for-a-change) to
choose checks and [Style](../STYLE.md) for code and documentation.

To investigate a failure, [replay a simulation](testing/simulation.md#replay-a-failure),
[diagnose a PUT timeout](testing/measurements.md#diagnose-a-put-timeout) or
[read a run's evidence](testing/evidence.md#read-completed-results). For a performance claim,
[choose a workload](testing/measurements.md) before comparing numbers. The
[earlier results](testing/earlier-results.md) identify which experiments used a different client,
binary or proxy configuration.
