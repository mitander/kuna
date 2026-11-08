# Qualification observations

A qualification run checks raw observations before reporting success. Keep its source manifest,
executable, logs, observations and actual command outcome together. A successful command covers the
selected work, not an installed service or a performance claim.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to select checks and the
[run summary](../TESTING.md#run-summaries) to find their results.

## Maintained evidence checks

The client command checks its observations live with `client_evidence.py`. Required build
inventories, artifact cardinalities, worker-local output, strict writer counters and simultaneous
startup publication have independent expectations there, not in the driver's schedule or producer
schemas. Matching empty artifact inventories and successful startups without HTTP traffic fail
through the executing entry point. Prepared reruns and protected writer/reader access use the same
observer. Live invisibility and physical retirement before repair remain in the causal fault
scenario.

After child commands finish, `QualificationRun.verify()` calls `verify_evidence.py` before setting
`passed`. That outer checker independently expects selected phases, checks source/executable/replay
identities and requires post-retirement client completion. It no longer reinterprets client result
JSON. Benchmark acceptance remains in its existing independent observation checker.

The public `cargo xtask verify` command and the hosted post-run verification step are retired. There
is no replacement certification command or `verification.json` report. The summary still records
whether executing verification passed, but current tooling does not accept saved summaries as a
public input format or promise compatibility with historical layouts.

| Observations                                                                                     | Responsibility and owner                                                                                                                                                                               | Offline controls                                                         |
| ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------ |
| Selected phases, successful commands and completion                                              | `run.py` owns command outcomes. `verify_evidence.py` independently expects selected phases. Client completion follows live checks and cleanup, not compiler exit alone.                                | `test_linux.py`, `test_evidence.py`, `test_client.py`                    |
| Source, executable, configuration and replay identities                                          | `evidence_identity.py` binds the full source inventory and exact executable. Equal replay captures and bookmark parameters bind execution, not simulation semantics.                                   | `test_evidence.py`, client profile controls                              |
| Required client work, complete worker-local output, hits, faults and actual simultaneous startup | `client_evidence.py` judges live facts. `client.py` owns fault ordering, invisibility and cleanup before repair. A conflict needs another worker's matching successful write in the same startup pair. | `test_client.py`, `test_client_evidence.py`, native trace tests          |
| Protected writer/reader behavior and nonmutation                                                 | The shared client observer checks full parallel builds and read-only counters. `protected_client.py` independently observes stored bytes and owns route/process retirement.                            | `test_client.py`, access configuration tests, required live access lanes |
| Benchmark inventories, outcome accounting and progress                                           | `benchmark_evidence.py` retains independent window acceptance. Live byte/resource observers stay in the workload. Unknown publication outcomes are not failed or settled work.                         | `test_benchmark_evidence.py`, `test_benchmark.py`                        |
| Bounded stationary regular-file reads and external counters                                      | `evidence_files.py` still reads source and subprocess output. sccache validates consumed external statistics before live acceptance. `evidence_json.py` also serves coverage.                          | `test_files_evidence.py`, `test_client.py`, `test_coverage.py`           |

Client workloads collect outputs and statistics without implementing a second hit/output oracle. The
independent observer keeps fixed required-work inventories and artifact counts rather than accepting
whatever the driver happened to run. The executable's literal search result and causal physical
observations still execute at their direct owners. Replay byte equality and benchmark predicates
retain their existing boundaries. Identity consistency does not establish later handoff integrity.

Protected access keeps its executing TLS/Unix transport, parallel strict-writer, reader nonmutation
and separate-identity observers. It never depended on the removed public command. The relevant
[access checks](../TESTING.md#exercise-protected-tls-and-unix-access) still own those guarantees.

The narrower client campaign also retires client/reuse saved-record decoders and their complete
synthetic report families, along with repeated direct runs, cross-root comparison summaries and
client CPU/RSS collection. Focused healthy/negative facts still challenge the executing observer.
This is a deliberate withdrawal of the outer runner's second semantic reread, not a claim that
simulation supplies equivalent evidence. For a later selected client failure, extend its scenario,
owning observations and negative controls without specifying another completion payload or full
synthetic campaign. No generic event ledger or replacement receipt-certification framework is
maintained.

<a id="verify-retained-evidence"></a>
<a id="check-saved-results"></a>
<a id="choose-which-suites-to-check"></a>
<a id="expected-suites"></a>
<a id="understand-what-a-pass-means"></a>
<a id="what-verification-establishes"></a>

## Read completed results

Check the original command or CI job outcome, then inspect `summary.json` and raw observations.
Common preparation runs `ci`, `native` and exact-executable replay. The selected client command runs
one complete two-worker journey. A common-only run qualifies no client or measurement suite.

Current tooling does not automatically detect later report corruption, inconsistent persisted
summaries or incomplete copied handoffs. It also does not semantically recheck client diagnostic
files between the live observer and outer completion. A saved `passed` field or completion marker
alone does not prove execution. Actual command success and the executing observers remain necessary.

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
