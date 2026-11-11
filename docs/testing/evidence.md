# Qualification observations

A qualification run checks raw observations before reporting success. Keep its source manifest,
executable, logs, observations and actual command outcome together. A successful command covers the
selected work, not an installed service or a performance claim.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to select checks and the
[run summary](../TESTING.md#run-summaries) to find their results.

## Maintained evidence checks

Offline controls live under `tests/offline/` and are discovered together by `ci`. Native and
protected observations retain their separate executable entry points.

The client command checks its observations live with `client_evidence.py`. Required build
inventories, artifact cardinalities, worker-local output, strict writer counters and simultaneous
startup publication have independent expectations there, not in the driver's schedule or producer
schemas. Matching empty artifact inventories and successful startups without HTTP traffic fail
through the executing entry point. Prepared reruns and protected writer/reader access use the same
observer. Live invisibility and physical retirement before repair remain in the causal fault
scenario.

The benchmark command also checks its observations before completion. `benchmark_evidence.py`
independently expects the requested repetitions and complete window inventory, cardinalities,
outcome accounting and progress. It consumes the existing in-memory measurements after daemon
retirement, without importing the driver's schedule or producer records. Live response and
allocation observers remain at the boundaries that see those facts.
[measurement.py](../../tests/kuna_tooling/measurement.py) owns shared identities, store observations
and HTTP benchmark measurements. It does not sample client resources.

After child commands finish, `QualificationRun.verify()` calls `verify_evidence.py` before setting
`passed`. That outer checker independently expects selected phases, checks source/executable/replay
identities and requires post-retirement completion. Benchmark completion must agree with its
configuration's repetition count. The outer checker does not reinterpret client or benchmark result
JSON.

The summary records whether executing verification passed. Current tooling does not accept saved
summaries as a public input format or promise compatibility with historical layouts.

| Observations                                                                                     | Responsibility and owner                                                                                                                                                                               | Offline controls                                                         |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| Selected phases, successful commands and completion                                              | `run.py` owns command outcomes. `verify_evidence.py` independently expects selected phases. Client completion follows live checks and cleanup, not compiler exit alone.                                | `test_linux.py`, `test_evidence.py`, `test_client.py`                    |
| Source, executable, configuration and replay identities                                          | `evidence_identity.py` binds the full source inventory and exact executable. Equal replay captures and bookmark parameters bind execution, not simulation semantics.                                   | `test_evidence.py`, client profile controls                              |
| Required client work, complete worker-local output, hits, faults and actual simultaneous startup | `client_evidence.py` judges live facts. `client.py` owns fault ordering, invisibility and cleanup before repair. A conflict needs another worker's matching successful write in the same startup pair. | `test_client.py`, `test_client_evidence.py`, native trace tests          |
| Protected writer/reader behavior and nonmutation                                                 | The shared client observer checks full parallel builds and read-only counters. `protected_client.py` independently observes stored bytes and owns route/process retirement.                            | `test_client.py`, access configuration tests, required live access lanes |
| Benchmark inventories, outcome accounting and progress                                           | `benchmark_evidence.py` judges live repetition/window observations before completion. Live byte/resource observers stay in the workload. Unknown publication outcomes are not failed or settled work.  | `test_benchmark_evidence.py`, `test_benchmark.py`, `test_measurement.py` |
| Bounded stationary regular-file reads and external counters                                      | `evidence_files.py` still reads source and subprocess output. sccache validates consumed external statistics before live acceptance. `evidence_json.py` also serves coverage.                          | `test_files_evidence.py`, `test_client.py`, `test_coverage.py`           |

Client workloads collect outputs and statistics without implementing a second hit/output oracle. The
independent observer keeps fixed required-work inventories and artifact counts rather than accepting
whatever the driver happened to run. The executable's literal search result and causal physical
observations still execute at their direct owners. Replay byte equality retains its existing
boundary. Identity consistency does not establish later handoff integrity.

The [access checks](service-qualification.md#exercise-protected-tls-and-unix-access) own TLS/Unix
transport, parallel strict-writer, reader nonmutation and separate-identity guarantees. When a
workload changes, update its scenario, owning observations and negative controls together. Keep live
required-work expectations independent of producer records.

## Fixture retirement

[client_fixture.py](../../tests/kuna_tooling/client_fixture.py) owns client/backend sessions, with
separate compiler-command and daemon retirement. A session owns cleanup before issuing startup, even
if its command fails or loses its reply. Its process inventory is bounded by the fixture process's
birth: older host services cannot own its fresh socket roots. Unreadable in-scope processes keep
retirement unresolved.

Closing a fixture attempts each independent resource's retirement even when another stop fails.
[FixtureResources](../../tests/kuna_tooling/resources.py) owns dependent roots for client,
executable, transport, benchmark and coverage fixtures. It removes them only after all registered
cleanup succeeds, including when the scenario failed. Failed cleanup reports and retains private
roots without a directory finalizer. A close retry repeats the cleanup sequence, including final
credential redaction.

The trace proxy owns and joins both its serving thread and request handlers. Listener closure alone
cannot settle a held request or its final trace write. Retained roots can contain fixture
credentials and are not copied into result artifacts. The standalone permission observer keeps its
no-checkout-import boundary and independently requires its issued children to have retired before
removing its private workspace.

## Read completed results

Check the original command or CI job outcome, then inspect `summary.json` and raw observations.
Common preparation runs `ci`, `native` and exact-executable replay. The selected client command runs
one complete two-worker journey. A common-only run qualifies no client or measurement suite.

Current tooling does not automatically detect later report corruption, inconsistent persisted
summaries or incomplete copied handoffs. It also does not semantically recheck client or benchmark
diagnostic files between the live observer and outer completion. A saved `passed` field or
completion marker alone does not prove execution. Actual command success and the executing observers
remain necessary.

Keep historical reports unchanged with their producing source and original command outcomes. A
historical checker only checks its own format. Do not rewrite records or manifests to fit current
code.

## Source identity

The executing check compares every source path and digest with the run manifest. Broad provenance is
intentional: preparation runs CI across all inventoried tests. It is not a dependency-inventory
system and does not narrow identity to a suite's imports.

Replay identity covers product package sources, manifests/build scripts, the workspace
manifest/lockfile, Cargo configuration and formatter/lint configuration hashed by the server build
script. Qualification also includes maintained fixtures, xtask and Python type-check configuration.
Paths are workspace-relative, independent of checkout and Cargo target directories.

`KUNA_RUN_ID` and `KUNA_SOURCE_ID` remain optional caller labels. They do not supply content
identity or prove execution. A different Git HEAD with identical inputs does not change those
inputs, but historical results never automatically qualify changed source.

## Observation limits

Rust's simulation tests own semantic expectations, including fixed cancellation snapshots. The
qualification checker does not interpret simulation or Core debug-page layouts. Equal captures still
compare every diagnostic byte.

Benchmark windows omit response bodies. The live aggregate observer can validate the recorded 507
error/rejection split, not independently prove rejection before admission. The response observer
checks the rejection body while receiving the response. Consistent records cannot establish an
honest producer, replay historical responses or reconstruct work that never ran.

## Input safety

After child retirement, the checker reads stationary output with a trusted, stationary source root.
Component-relative descriptor reads reject traversal, symlinks, hard links and nonregular files.
Detected size or timestamp changes fail acceptance. This is not an atomic snapshot and does not
support hostile concurrent writers.

| Read scope            | Limit                                           |
| --------------------- | ----------------------------------------------- |
| Each selected root    | 4,000 files and 512 MiB of cumulative reads     |
| Each JSON/source file | 4 MiB                                           |
| Executable            | 128 MiB                                         |
| Phase logs            | Remaining root budget, without parsing contents |

Filesystem calls have no hard wall-clock deadline. Invalid or incomplete observations fail the run.
Reader and malformed-input controls remain in `ci`. Coverage collection still requires execution of
`verify_evidence.py`, because it remains the qualification oracle.

## Change acceptance

Changes to qualification acceptance require `cargo xtask ci`, `cargo xtask native`, the applicable
finished-source Linux runs and independent read-only oracle/evidence/input-boundary review. There is
no verifier-only shortcut using historical results. Preserve independent wrong-output, missing-work,
retirement and unsafe-input controls alongside healthy acceptance. Ordinary gates and old reports
cannot substitute for a changed procedure's live observations.
