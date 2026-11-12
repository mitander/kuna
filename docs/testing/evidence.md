# Qualification observations

A qualification run must check what happened before reporting success. Keep its source manifest,
executable, logs, raw observations and actual command outcome together. A pass covers the selected
work, not an installed service or a performance claim.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to select checks.

## Keep acceptance independent of the workload

A driver supplies work and collects observations. It must not choose the expected result from
whatever it happened to execute. Require complete work and output inventories, not agreement between
two potentially incomplete results.

| Check                               | Responsibility                                                                                                                                                                                          |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Client correctness and reuse        | The [client observer](../../tests/kuna_tooling/client_evidence.py) independently expects the required builds, worker-local outputs, cache outcomes and startup traffic.                                 |
| Benchmark completeness and progress | The [benchmark observer](../../tests/kuna_tooling/benchmark_evidence.py) independently expects the requested workload, repetitions and outcome accounting.                                              |
| Physical effects and fault ordering | Live scenarios and native observers establish bytes, descriptors, cleanup and causal ordering that saved counters cannot reconstruct.                                                                   |
| Run identity and completion         | The [outer checker](../../tests/kuna_tooling/verify_evidence.py) binds source, executable, selected phases and post-retirement completion. It does not reinterpret the suites' diagnostic result files. |

Challenge these checks with wrong output, missing work, matching empty inventories, missing traffic
and unsafe input. A control must reach the condition it challenges. Production assertions and
self-consistent records do not replace independent detection. Coverage of acceptance must exercise
the executing checks, not just the workload producers.

Keep observations at the boundary that can establish them. For example, HTTP 507 can mean admission
rejection or a later storage failure. Classify the actual response while receiving it, rather than
inferring admission from counters. [Outcome classification](measurements.md#outcome-classification)
explains that distinction. Equal replay captures establish repeatability, not simulation semantics.

## Fixture retirement

Register cleanup before starting a process: failed startup can still leave a daemon. Retire only
work owned by the trial, and attempt independent cleanup even when another stop fails. Commands,
daemons, serving threads and request handlers must retire before dependent roots are removed. A
closed listener alone is not proof of retirement.

If ownership or retirement remains unresolved, fail and retain the roots. Cleanup must also run
after a failed scenario. Retained roots can contain fixture credentials and must not be copied into
result artifacts. The shared [resource owner](../../tests/kuna_tooling/resources.py) implements
these lifetime and cleanup rules.

## Read completed results

Check the original command or CI job outcome, then inspect `summary.json` and its referenced logs,
identities and raw observations. Every selected phase must pass. A killed runner may leave status
`running`. Suite completion follows live acceptance and owned-process retirement, not compiler exit
alone. A common-only run qualifies no client or measurement suite.

A saved `passed` field or completion marker does not prove execution. Diagnostic files are not
independently recertified after completion. Consistent records cannot establish an honest producer
or reconstruct unobserved work. There is no public saved-report certification interface or
compatibility promise for historical layouts. Keep historical reports unchanged with their producing
source and original command outcomes. Do not rewrite records or manifests to fit current code.

## Bind results to their inputs

The run checks source paths and digests against the manifest and binds the exact executable and
effective configuration. The inventory covers the source checked by preparation, not just a selected
suite's imports. Paths are workspace-relative so checkout and Cargo target locations do not supply
identity. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are caller labels, not verified identities. Changed
inputs require new evidence even when the Git revision is unchanged.

## Read retained files safely

File-based verification reads stationary outputs after the producing child commands retire, with a
trusted, stationary source root. Descriptor-relative reads reject traversal, symlinks, hard links
and nonregular files. Detected size or timestamp changes fail acceptance. This is not an atomic
snapshot and does not support hostile concurrent writers.

The [file reader](../../tests/kuna_tooling/evidence_files.py) and
[identity checker](../../tests/kuna_tooling/evidence_identity.py) own file, count and cumulative
read bounds. Filesystem calls have no hard wall-clock deadline. Invalid, oversized or incomplete
inputs must fail the run, with malformed-input controls in ordinary CI.

## Change acceptance

Changes to qualification acceptance require `cargo xtask ci`, `cargo xtask native`, the applicable
finished-source Linux runs and independent read-only oracle/evidence/input-boundary review. There is
no verifier-only shortcut using historical results. Preserve independent wrong-output, missing-work,
retirement and unsafe-input controls alongside healthy acceptance. Ordinary gates and old reports
cannot substitute for a changed procedure's live observations.
