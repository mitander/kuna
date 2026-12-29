# Kuna documentation

[Try Kuna locally](../README.md#quick-start) to store two versions of an artifact, inspect what they
cost and fetch the second version after restart. These guides describe **this checkout**. For a
Linux download, use the [0.2.0 installation notes](releases/0.2.0.md) or the
[0.1.0 guide and results](releases/0.1.0.md). The two releases use different nginx configurations.

<a id="write-a-client"></a>

## Use the cache

- [Write a client](client.md) for a generated artifact. Derive a key before running the generator.
  Check the [HTTP protocol](DESIGN.md#http-protocol) and
  [failure cases](DESIGN.md#what-failures-mean-for-clients-and-the-server) when handling replies.
- [Try a clean Rust rebuild with sccache](sccache.md). Even if every eligible compilation hits,
  [the full build may not finish sooner](DESIGN.md#why-sccache-remains-experimental).
- [Compare with an uncached run](testing/artifact-qualification.md#qualify-a-selected-artifact-client).
  Include time spent on failed lookups and fallback as well as successful hits.

## Run a cache

| Task                                        | Start here                                                                                                                                                      |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Choose a directory, endpoint and capacity   | [Startup options](configuration.md#startup-options) · [Size a store](configuration.md#size-a-store) · [Fixed limits](configuration.md#fixed-limits)             |
| Share a cache across machines               | [Protected access](protected-access.md) · [Client and operator roles](protected-access.md#connect-clients-and-operators)                                        |
| Check whether the service is accepting work | [Inspect the service](protected-access.md#connect-clients-and-operators) · [Readiness states](DESIGN.md#readiness)                                              |
| Explain a miss after successful PUTs        | [Try three uploads](configuration.md#which-limit-evicted-my-file) · [Admission and eviction](DESIGN.md#admission-and-eviction)                                  |
| Investigate a 507 with free disk space      | [Diagnose resource pressure](protected-access.md#diagnose-storage-and-resource-pressure) · [What counts against capacity](DESIGN.md#logical-storage-accounting) |
| Restart or replace an installed service     | [Stop and restart](protected-access.md#stop-and-restart) · [Replace or remove](protected-access.md#replace-recover-and-remove)                                  |

## Read the code

Follow [one PUT](DESIGN.md#follow-a-put-in-the-source) through the three Rust crates or start with a
specific operation:

| Question                               | Design                                                                           | Implementation and tests                                                                                                                         |
| -------------------------------------- | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| Which version can a reader see?        | [Replacement with an active reader](DESIGN.md#replacement-with-an-active-reader) | [Core transitions](../crates/kuna-core/src/transitions.rs) · [Reader histories](../crates/kuna-server/src/simulation/reads.rs)                   |
| Can another request use this key yet?  | [Namespace fences](DESIGN.md#namespace-fences)                                   | [Engine operations](../crates/kuna-engine/src/operation.rs) · [Conflicting jobs](../crates/kuna-server/src/simulation/namespace.rs)              |
| Who finishes a write after disconnect? | [Disk jobs and the HTTP driver](disk-jobs.md)                                    | [Completion routing](../crates/kuna-server/src/server/jobs.rs) · [Worker tests](../crates/kuna-server/src/server/native_tests/workers.rs)        |
| Which files can make room for a PUT?   | [Admission and eviction](DESIGN.md#admission-and-eviction)                       | [Admission](../crates/kuna-engine/src/admission.rs) · [Held unlinks](../crates/kuna-server/src/simulation/seeded/pressure.rs)                    |
| What survives a crash?                 | [Storage and recovery](DESIGN.md#storage-ownership-and-recovery)                 | [Files](../crates/kuna-server/src/files.rs) · [Restart during replacement](../crates/kuna-server/src/server/native_tests/workers/replacement.rs) |

<a id="change-kuna"></a>

## Change and test Kuna

[Contributing](../CONTRIBUTING.md) covers a change from setup to review. Use
[Development](DEVELOPMENT.md) for commands, [Testing](TESTING.md#required-checks-for-a-change) to
choose checks and [Style](../STYLE.md) for code and documentation. To trace a guarantee to a
specific assertion, [find a test by behavior](testing/guarantees.md#find-a-test). See
[how the suite fits together](TESTING.md#how-the-suite-fits-together) for the difference between an
offline check of a tool and a live run.

To investigate a failure, [replay a simulation](testing/simulation.md#replay-a-failure),
[interpret a PUT timeout](testing/measurements.md#how-a-storage-stall-produced-two-put-504s) or
[read a run's evidence](testing/evidence.md#read-completed-results). For a performance claim,
[choose a workload](testing/measurements.md) and
[compare useful work at capacity](testing/measurements.md#compare-useful-work-at-capacity). The
[earlier results](testing/earlier-results.md) identify which experiments used a different client,
binary or proxy configuration.
