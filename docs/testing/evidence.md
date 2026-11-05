# Retained evidence

Saved results preserve observations after a run's processes are gone. The verifier checks that those
files agree with the tested source and the requested work. It doesn't turn consistent files into
proof that a job actually ran.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to choose checks, and its
[run and suite definitions](../TESTING.md#runs-suites-and-ci-lanes) when interpreting a summary.

## Maintained evidence checks

Keep standalone verification for assembled `client`, `reuse`, `history` and `bench` runs. These have
recurring consumers and an explicit saved-result acceptance boundary. `run.py` checks observations
before completion. The public `verify` command separately requires a passed persisted summary and
verification status. The hosted lane's final invocation checks that completed handoff, rather than
supplying a second workload oracle.

| Producer and retained records                                                                                 | Independent saved-file acceptance                                                        | Dedicated offline controls                                    |
| ------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------------------------------- |
| `run.py`: schema-version-3 summary, source/executable identities, replay and logs                             | `verify_evidence.py`, `evidence_identity.py`, `evidence_files.py` and `evidence_json.py` | `test_evidence.py`, `test_files_evidence.py`, `test_linux.py` |
| `client.py`: trace/direct results, uncached controls and completion                                           | `client_evidence.py` and `sccache_evidence.py`                                           | `test_client_evidence.py`, `test_client.py`                   |
| `client_reuse.py`: two worker records/artifact controls                                                       | `reuse_evidence.py`, with direct conformance composed by `verify_evidence.py`            | `test_reuse_evidence.py`, `test_client.py`                    |
| `client_history.py`: canonical build results, version-1 history references and independent store observations | `history_evidence.py`, with trace conformance checked separately                         | `test_history_evidence.py`                                    |
| `benchmark.py`: window observations, identity and repetition completion                                       | `benchmark_evidence.py`                                                                  | `test_benchmark_evidence.py`, `test_benchmark.py`             |

These checkers remain independent of producer schemas and acceptance predicates. Shared raw
statistics, identities and process support are not a reason to merge the observations. History
already retains each build payload once and derives display counters. Do not repeat that cleanup or
introduce another observation format. Keep wrong-output, impossible-counter, missing/reference
order, resource and unsafe-file negative controls.

Protected transport, client and separate-identity permission checks retain their own raw
observations, identities, logs and command outcomes. Their executing observers remain necessary,
without a standalone capability in `cargo xtask verify`. A completion JSON file alone cannot
establish a pass. The retired lookup/outage investigations and Myran pilot keep their compiler
outputs, traces, timing, watchdog observations, worker-local controls and store inventories as
historical evidence with their producing source. Their producers, commands and exclusive lifecycle
controls are no longer maintained. No standalone saved-file verifier existed for these
investigations, and none is added for their historical results. The
[retired Caddy campaign](../TESTING.md#retired-caddy-campaign) no longer produces dedicated
transport or compiler-route records. Its existing observations and producing source remain
unchanged. No Caddy-specific saved verifier existed, and the assembled-run checkers above remain.

Commands and cleanup remain with their execution owners. `cli.py`, `run.py` and the hosted workflow
dispatch the four assembled suites. `client_fixture.py`, `client_command.py`, `sccache.py` and
`server.py` own shared client/backend retirement. Retained workload and proxy owners close and join
their own listeners and handlers before completion. Retain those mechanisms for their remaining
consumers. Removing the Caddy-only wrapper/configuration leaves nginx's wire/file observers and
client controls with their existing owners.

Historical evidence does not create an indefinite current-decoder obligation. Keep its bytes,
producing source and observed command outcome together. Use that source's verifier where one
existed, or inspect the original raw observations and execution receipt where none did. Do not
rewrite old records, backfill a new verifier or silently qualify current source from historical
consistency.

<a id="verify-retained-evidence"></a>

## Check saved results

Use the verifier with completed results and the source inputs that produced them. It reads saved
files only. It doesn't execute the retained binary, rerun clients, start CI jobs or download tools.
Run this command from the repository root after [setup](../DEVELOPMENT.md#setup):

```sh
cargo xtask verify /path/to/linux-results --expect client reuse
```

<a id="choose-which-suites-to-check"></a>

### Expected suites

Name the exact ordered suites you expect. Otherwise a shorter run could satisfy a larger request.
With no names, `--expect` checks common work only.

For standalone reuse results, use `--expect reuse`. It requires both workers' artifact controls,
warm-hit checks and invalid-source checks, plus simultaneous startup probes and the separate
direct-client completion. With `--expect client reuse` or `--expect reuse client`, direct
conformance comes from the selected client suite's three repetitions instead. Missing client direct
work fails even when worker observations are complete. Suite order and executed phase order must
match the request. Passing reuse does not satisfy whole-build outage acceptance.

<a id="understand-what-a-pass-means"></a>

### What verification establishes

A pass means the saved evidence is consistent with the selected source. It does not prove the
original job ran or succeeded. Confirm the original command or CI job outcome separately. The JSON
makes the distinction explicit with `evidence: consistent` and `queue_outcome: not_verified`.

The verifier checks these parts of the saved run:

- **Run and inputs:** the exact phase inventory and logs, complete source-path inventory and SHA-256
  of local inputs.
- **Executable and replay:** the executable against both retained digests, equal bounded captures
  marked passed, and a supported bookmark with the requested seed, event prefix and debug stage. The
  bookmark's source identity must match the selected product inputs, and its compiler and target
  identities must be present.
- **Client:** measurement/configuration identities, uncached output controls, warm hits, invalid
  compilation and recorded interruption, repair and fallback.
- **Benchmark:** repetition/window inventories, workload controls, outcomes, healthy progress, page
  advice and the inspection pair.
- **History:** canonical build records matched to the configured inputs and shared reference
  workloads, store bounds and enough distinct offered keys to create metadata pressure. Each output
  must match its own input's control.

Rust's simulation tests own semantic expectations, including the fixed cancellation snapshot. The
saved-file verifier does not interpret simulation results or Core debug-page layouts. This keeps
internal diagnostic changes from creating a second semantic checker in Python. Equal captures still
include all diagnostic bytes, even fields the verifier does not interpret.

Backend-comparison verification is retired along with its commands. Use the matching source
revision's verifier for historical comparison results. See the
[retired comparison scope](measurements.md#backend-comparisons).

<a id="match-the-tested-source-inputs"></a>

### Source identity and older formats

For an older run, point `--source-root /path/to/tested-checkout` at matching inputs. Their contents
must match, including which paths exist. A different Git HEAD is acceptable if those inputs are
identical. Qualification remains specific to the tested inputs, not automatically to later commits.
A matching source root does not add support for older inventory rules or result layouts. Use the
producer revision's verifier when those differ.

Replay identity covers every product package's source, manifest/build script, the workspace
manifest/lockfile, Cargo configuration and formatter/lint configuration hashed by the server build
script. Linux evidence also includes maintained fixtures, xtask, the local exec-plugin descriptor
and Python type-check configuration. Paths are workspace-relative, independent of checkout and Cargo
target directories.

The current verifier accepts schema-version-3 assembled runs only. Version 3 omits `reuse-direct`
and `reuse/direct/` from combined client/reuse runs. Standalone client still has trace conformance
and three direct repetitions. Standalone reuse still has worker observations and one direct journey.
Other suite layouts are unchanged. The shared run schema marks this selected-work contract, not a
change to the component observation formats.

Version-2 assembled runs and original lane-format results remain historical evidence. Verify them
with the verifier and source inputs from their matching source revision, using that revision's
documented command. Do not convert retained files to satisfy the current verifier. This keeps old
orchestration formats out of current acceptance checks. History additionally uses its own
[versioned observation layout](measurements.md#retention-records-and-limits). `--run-id` and
`--source-id` check labels, not content or execution success.

<a id="know-what-the-saved-records-cannot-prove"></a>

### Limits of saved observations

Pressure errors must remain separate from successes. Saved windows omit response bodies, so the
verifier can check a recorded 507 error/rejection split but cannot independently prove rejection
before admission.

Consistent files don't establish an honest producer. They cannot reconstruct missing compilers,
replay historical responses or replace a run that never happened.

<a id="read-limits-and-safety"></a>

### Verifier inputs and read limits

Read completed evidence that is no longer changing, with a trusted source root that is also
stationary. Component-relative descriptor reads reject traversal, symlinks, hard links and
nonregular files. Detected size or timestamp changes fail the check. This is not an atomic snapshot
and does not support hostile concurrent writers.

The reader enforces these budgets:

| Read scope            | Limit                                           |
| --------------------- | ----------------------------------------------- |
| Each selected root    | 4,000 files and 512 MiB of cumulative reads     |
| Each JSON/source file | 4 MiB                                           |
| Executable            | 128 MiB                                         |
| Phase logs            | Remaining root budget, without parsing contents |

Filesystem calls have no hard wall-clock deadline. Invalid or incomplete evidence exits nonzero,
without modifying the directory. `evidence_files.py` owns these reads independently of capability
acceptance. Offline reader checks in `tests/test_files_evidence.py` and capability corruption checks
in `tests/test_*_evidence.py` run in `ci`. `tests/test_evidence.py` keeps public assembled-path,
identity and suite-isolation checks. Synthetic fixtures do not import producer orchestration or
acceptance predicates.

<a id="verifier-only-completion"></a>
<a id="validate-a-verifier-only-change"></a>

## Verifier-only changes

A change confined to the retained-evidence verifier, its offline tests and their documentation
doesn't need fresh compiler builds. Run `cargo xtask ci`, including independent corruption
regressions. Then run the changed verifier on completed results for every affected qualification or
experiment run:

```sh
cargo xtask verify /path/to/completed-results --expect history \
  --source-root /path/to/original-producer-checkout
```

Choose results that exercise the changed check. The producer checkout must exactly match the
retained source manifest. Leave the source checks, saved files and independently observed run
outcome unchanged. A pass establishes consistency for that old run. It does not qualify a new binary
or producer. Evidence-boundary changes still require independent read-only review.

Run the full applicable Linux qualification or experiment when producer code, workloads, client
procedures, source identity rules or saved formats change. Do the same if matching source or
suitable completed evidence is unavailable. Do not edit old evidence or its source manifest to make
the verifier pass.
