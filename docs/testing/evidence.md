# Reading qualification results

Start with the exit status of the command that ran the suite. Then read `summary.json`, the selected
phases and their logs. A JSON file containing `"passed"` isn't evidence that a compiler ran, let
alone that it produced the right binary.

## Keep acceptance independent of the workload

Specify what must happen independently of what the driver did. If a driver silently skips the second
build, a list derived from the completed builds will skip it too.

Independence is about where the expected answer comes from. A scenario can compare a GET with the
bytes it specified before the PUT. It doesn't need another program to read back a report. For a long
schedule, a separate checker can make omissions easier to spot. Give it the actual observations and
an independently specified inventory.

| Check                                                               | Who checks it                                                                                                                                              |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Required builds, compiler outputs, cache hits and client roles      | [Client observer](../../tests/kuna_tooling/client/evidence.py)                                                                                             |
| Sustained offers, response digests and resource limits              | [Capacity observer](../../tests/kuna_tooling/capacity/evidence.py)                                                                                         |
| File contents, descriptor lifetime and fault ordering               | Live scenarios and native observers. Saved counters can't reconstruct an unobserved interval.                                                              |
| Successful transport cases and cleanup                              | [Live transport tests](../../tests/test_protected_access.py) report success only after fixture retirement.                                                 |
| Source, executable, selected phases and completion after retirement | [Outer checker](../../tests/kuna_tooling/verify_evidence.py). It checks each transport record's identity, not the meaning of individual HTTP observations. |

Give the checker plausible bad results: same-length wrong bytes, two matching empty inventories,
missing traffic, unsafe file input. A control that never reaches its target hasn't tested it.
Exercise the code that _accepts_ a run, not just the code that generates it. A production assertion
by itself doesn't establish independent detection.

Observe a failure where you can still distinguish its causes. A 507 during PUT can mean rejection at
admission or disk failure after admission. Classify the
[response and body](measurements.md#outcome-classification) while receiving them rather than
inferring the outcome later from aggregate counters. Two equal replay captures establish
repeatability, not correctness.

## Fixture retirement

Register cleanup before starting a process. A failed startup can leave a daemon behind. Stop and
reap only processes the fixture owns, and try independent cleanup even if another stop failed. A
closed listener doesn't prove its request handlers are gone. Commands, daemons, serving threads and
handlers must retire before removing their working directories. The Kuna fixture expects SIGTERM for
an ordinary stop and SIGKILL for a deliberate crash. An exit already observed before the stop fails
the run, even if the status matches. A failed wait retains the child and log for retry.

If ownership or retirement is uncertain, fail the run and retain the directories. Run cleanup after
failed scenarios too. Retained roots may contain fixture passwords and keys. Don't copy them into
results. See the [shared resource owner](../../tests/kuna_tooling/resources.py).

## Read completed results

Keep the command outcome, source manifest, executable, logs and raw observations together. A killed
runner may leave `running` in the summary. Every selected phase must pass and every owned process
must retire. A common-only run qualifies no transport, client or capacity workload. A `transport`
run ends with `protected-transport`. A `protected` run must also complete client preparation and
`protected-client`. A `capacity` run must follow transport with the sustained trial. Both use the
same retained Kuna executable as their transport phase. The records must agree on the nginx
executable and both the gateway and verifier templates. The rendered paths, ports and fixture
credentials can differ.

Completion files are diagnostics, not independently verifiable certificates. Internally consistent
records can't establish an honest producer or reconstruct missing work. There's no public
saved-report format to migrate. Keep older reports with their producing source and original outcome
rather than rewriting them for the current checker.

## Bind results to their inputs

The run checks paths and digests against the source manifest, including preparation inputs outside
the selected suite's imports. That includes the root Markdown files, guides under `docs/` and the
archive README template. Changing a guide can change a link or startup-default check without
changing the simulator's replay identity. The run also records the executable and effective
configuration. Workspace-relative paths make identity independent of checkout and Cargo target
locations. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are caller labels, not verified identities. A dirty
checkout can change the tested source without changing the commit ID.

## Read retained files safely

Read stationary outputs after the producing children have retired, from a trusted, stationary source
root. Descriptor-relative reads reject traversal, symlinks, hard links and nonregular files. Changes
in size or timestamp during the read fail the check. This is not an atomic filesystem snapshot and
does not support hostile concurrent writers.

The [file reader](../../tests/kuna_tooling/evidence_files.py) and
[identity checker](../../tests/kuna_tooling/evidence_identity.py) bound file sizes, counts and
cumulative reads. Filesystem calls themselves have no hard deadline. Ordinary CI must exercise
malformed, oversized and incomplete inputs, not only healthy reports.

<a id="change-acceptance"></a>

## Change the acceptance criteria

If the rules for accepting a run change, run `cargo xtask ci`, `cargo xtask native` and the
applicable Linux suites on the finished source. Get independent read-only review of the oracle,
evidence and input boundaries. Keep wrong-output, missing-work, retirement and unsafe-input
controls. Checking a historical report isn't a shortcut for observing the new procedure live.
