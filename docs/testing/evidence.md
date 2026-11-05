# Qualification observations

A qualification run checks raw observations before reporting success. Keep its source manifest,
executable, logs, observations and actual command outcome together. A successful command covers the
selected work, not an installed service or a performance claim.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to select checks and the
[run summary](../TESTING.md#run-summaries) to find their results.

## Maintained evidence checks

`QualificationRun.verify()` calls the independent checker in `verify_evidence.py` after selected
commands finish and before the run becomes `passed`. The checker does not import producer schemas,
workloads or acceptance predicates. It supplies observations that command success alone cannot:
matching empty worker artifact inventories and successful startups with no HTTP traffic both fail.
Keeping that central owner avoids copying its independent expectations into several producers.

The public `cargo xtask verify` command and the hosted post-run verification step are retired. There
is no replacement certification command or `verification.json` report. The summary still records
whether executing verification passed, but current tooling does not accept saved summaries as a
public input format or promise compatibility with historical layouts.

| Observations                                                                                                 | Responsibility and owner                                                                                                                                                                                                                       | Offline controls                                                                                                                 |
| ------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| Exact selected phases, successful commands, completion and process retirement                                | `run.py` owns command outcomes. `verify_evidence.py` independently expects selected work. Component completion follows cleanup in the client/backend owners. Neither child exit nor a completion marker substitutes for workload observations. | `test_linux.py`, `test_evidence.py`, `test_client.py`                                                                            |
| Source, executable, configuration and replay identities                                                      | `evidence_identity.py` binds observations to the full source inventory and exact executable. Equal replay captures and bookmark parameters bind the requested execution, not simulation semantics.                                             | `test_evidence.py` and component identity controls                                                                               |
| Client builds, output, hits, interrupted writes, repair, invalid source and fallback                         | `client_evidence.py` checks independently specified build inventories and outputs. Producer checks also fail early. Live byte/fault observations stay in the client and trace owners.                                                          | `test_client_evidence.py`, `test_client.py`, native trace tests                                                                  |
| Worker-local executable, rlib, metadata and dep-info output, warm hits and real simultaneous startup GET/PUT | `reuse_evidence.py` owns independent artifact cardinalities and startup traffic acceptance, including conflicts backed by another worker's matching successful write. Producer equality checks alone are insufficient.                         | `test_reuse_evidence.py`, plus healthy and empty-inventory/absent-traffic controls through the real runner in `test_evidence.py` |
| Benchmark workload/repetition inventories, outcome accounting and healthy progress                           | `benchmark_evidence.py` checks independently specified windows. The producer observes response bytes, resource usage and workload execution. Unknown admission/publication outcomes remain unknown, not failed or settled work.                | `test_benchmark_evidence.py`, `test_benchmark.py`                                                                                |
| Bounded, stationary, regular-file reads                                                                      | `evidence_files.py` still reads subprocess output and source files. Removing the public command does not remove that input boundary. `evidence_json.py` also supplies scalar parsing to coverage.                                              | `test_files_evidence.py`, component malformed-input controls, `test_coverage.py`                                                 |

Some predicates deliberately overlap producer checks, such as output equality, hit counts and replay
byte equality. The producer detects failure promptly. Independent acceptance additionally detects
missing work and incomplete observation inventories. Those checks are not replaced by sharing the
producer's expected answers. Configuration digests and reuse-summary comparisons check consistency
inside the executing run. They do not establish a later handoff's integrity.

Protected access keeps its executing TLS/Unix transport, parallel strict-writer, reader nonmutation
and separate-identity observers. It never depended on the removed public command. The relevant
[access checks](../TESTING.md#exercise-protected-tls-and-unix-access) still own those guarantees.

A change to simultaneous startup conflict acceptance still touches the scenario when its behavior
changes, `reuse_evidence.py` and independent healthy/negative fixtures. Removing the public command
does not reduce those semantic sites. It removes the separate completed-summary/label decoder,
certification report types and assertions, public CLI controls and CI dispatch. No new receipt
format or second acceptance implementation replaces them. Capability fixtures remain because they
challenge the executing oracle, not because a saved-report API needs a synthetic success family.

<a id="verify-retained-evidence"></a>
<a id="check-saved-results"></a>
<a id="choose-which-suites-to-check"></a>
<a id="expected-suites"></a>
<a id="understand-what-a-pass-means"></a>
<a id="what-verification-establishes"></a>

## Read completed results

Check the original command or CI job outcome, then inspect `summary.json` and the selected suites'
raw observations. Common preparation runs `ci`, `native` and exact-executable replay. Standalone
reuse includes one direct-client journey. Combined client/reuse runs get direct conformance from the
client's three repetitions. A successful common-only run qualifies neither suite.

Current tooling no longer automatically detects corruption introduced after execution, inconsistent
persisted summaries or incomplete copied handoffs. The executing checker cannot reproduce those
post-hoc properties. A saved `passed` field alone does not prove that a command ran or succeeded,
and a successful artifact transfer does not establish qualification.

Retain historical reports unchanged with their producing source and original command outcomes. If
that revision had a public verifier, its original command can check its own saved format. Do not
rewrite records or manifests to fit today's checker. Retired build-history, backend-comparison,
Caddy, lookup/outage and Myran investigations remain historical. Their acceptance formats and
reproduction procedures are not reinstated here.

<a id="match-the-tested-source-inputs"></a>
<a id="source-identity-and-older-formats"></a>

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

<a id="know-what-the-saved-records-cannot-prove"></a>
<a id="limits-of-saved-observations"></a>

## Observation limits

Rust's simulation tests own semantic expectations, including fixed cancellation snapshots. The
qualification checker does not interpret simulation or Core debug-page layouts. Equal captures still
compare every diagnostic byte.

Benchmark windows omit response bodies. The checker can validate the recorded 507 error/rejection
split, not independently prove rejection before admission. Live response observers remain necessary.
Consistent records cannot establish an honest producer, replay historical responses or reconstruct
work that never ran.

<a id="read-limits-and-safety"></a>
<a id="verifier-inputs-and-read-limits"></a>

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

<a id="verifier-only-completion"></a>
<a id="validate-a-verifier-only-change"></a>
<a id="verifier-only-changes"></a>

## Change acceptance

Changes to qualification acceptance require `cargo xtask ci`, `cargo xtask native`, the applicable
finished-source Linux runs and independent read-only oracle/evidence/input-boundary review. There is
no verifier-only shortcut using historical results. Preserve independent wrong-output, missing-work,
retirement and unsafe-input controls alongside healthy acceptance. Ordinary gates and old reports
cannot substitute for a changed procedure's live observations.
