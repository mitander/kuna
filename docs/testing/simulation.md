# Simulation and replay

A write can finish after the server has cancelled the upload and reused its slot. The result belongs
to the old upload. Applying it to the new one would count bytes the new client never sent.

The simulator runs the [same Engine](../DESIGN.md#one-coordinator-for-the-server-and-simulator) as
the server, with a model of the disk. Tests control when an operation runs, when its result arrives
and when Engine applies it. You can inspect the upload slot between those steps.

## Capture a checkpoint

A successful [`explore` run](../../crates/kuna-server/src/replay.rs) puts **two separate histories**
in one JSON document:

- `simulation` runs the [seeded scheduler](../../crates/kuna-server/src/simulation/seeded.rs) for
  `--events` steps, then checks that the work settles. `--seed` chooses the sequence.
- `debug` runs only after that succeeds. It starts over with one upload slot and follows the
  [fixed cancellation history](../../crates/kuna-server/src/simulation/debug.rs) to `--debug-stage`.
  Neither the seed nor the event count changes that history.

From the repository root after [setup](../DEVELOPMENT.md#setup), choose unused output filenames:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

Compare `debug.final` across the four files. It shows the state at the selected checkpoint, not
necessarily the end of the run. The
[first upload](../TESTING.md#inspect-an-upload-after-cancellation) is ten bytes, the second is
twenty. Each needs a 48-byte envelope. The `simulation` result should stay the same.

| `debug.stage`          | What to look for in `debug.final`                                                   |
| ---------------------- | ----------------------------------------------------------------------------------- |
| `reservation_released` | `reserved_bytes` drops to 0, but `stored_bytes` still includes 58 bytes of garbage. |
| `slot_reused`          | `uploads[0].generation` is now 2. The new upload reserves 68 bytes.                 |
| `stale_rejected`       | `stale_count` rises to 1. `uploads[0].written_bytes` stays at 0.                    |
| `complete`             | `reserved_bytes` is 0 and `stored_bytes` is 68. Only the second file remains.       |

[`cancel_reuse.json`](../../crates/kuna-server/src/snapshots/cancel_reuse.json) records the reviewed
expectation. A changed private layout isn't a reason to regenerate it, and neither is a failing
implementation.

## Replay a failure

Save stdout, stderr, the matching source and the unchanged executable. Before seeded work, the CLI
and tests flush a `simulation-reproduction` record to stderr so it can survive a panic. A returned
simulation error also writes a failed stdout capture and exits nonzero. Argument errors, output
failure or a panic can prevent a complete capture.

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

Defaults are `--seed 1 --events 1000 --debug-stage complete`. Counts above one million, unknown or
repeated flags and missing values are errors.

For a **seeded failure**, shorten `--events` with the same seed. Both runs start from scratch. The
longer run takes one more step **before** its settlement tail. That step can change which jobs
remain.

```text
N events       replay first N events → settle pending work
N + 1 events   replay first N events → one more event → settle pending work
```

For a **fixed cancellation failure**, change `--debug-stage` instead. Neither capture can resume
execution or roll back a live server.

A reproducible history needs source, compiler, target, config, initial state, scheduler version,
seed and prefix. A seed alone won't survive a change in RNG draw order. Keep operation selection and
draw order stable during refactors. Bump the scheduler version for intentional changes. Keep the
binary unchanged from launch through replay: hashing a replaced pathname doesn't identify the
already-loaded image, including on macOS. Retain the failing history as a fixed regression.

## Simulation contract

### Model the intervals another operation can observe

Let a rename succeed but withhold its completion. The filesystem now names the replacement while
Core still names the old version. A new open on that key must wait. Another key with spare resources
should still progress. Model execution, notification and application separately wherever collapsing
them would hide an observable state.

Find `sim_lifecycle_fences_physical_namespace_until_application_and_preserves_pins` in the
[fixed histories](../../crates/kuna-server/src/simulation/operations.rs). Even after Engine receives
the successful result, the test expects the old index entry, a busy key and a charge for both files.
Only `apply_publication` can change the visible version. The
[native publication tests](guarantees.md#publication-files) compare the original inode with the
visible file on success or the private file on known failure. They check descriptor closure before
result delivery on success and after application on failure.

Use production jobs and completions, not a second coordinator. Generated histories must reach the
declared faults and overlaps during exploration, with healthy work between fault-heavy intervals.
Don't count the recovery tail as exploration coverage. Keep fixed histories for specific races. Use
literal bytes and digest vectors where version tags alone can't detect a swap. Real file
descriptors, worker delivery, lock retention and recovery still need native tests.

### Keep expected values and owners independent

After each event, calculate what should be visible from the test history. Don't copy Core's
accounting or eviction policy into the oracle. A balanced total can hide a pin on the wrong
generation. Hold the job or completion and check _who owns what_ as well as the sums. Snapshots
describe those semantics, not private struct layout. For setup, compare the entry passed to the
worker callback with the reservation before job preparation. For unlink, use the cancelled entry,
even when unlink fails. A matching slot with a different generation targets another file.

Check refusals too. Before a direct upload attempt the
[model](../../crates/kuna-server/src/simulation/seeded/oracle.rs) counts live files, distinct
retired versions still pinned, private entries and garbage. Only noncancelled uploads occupy upload
slots. A conflict takes precedence over resource limits. If several limits bind, the reported cause
must be one of them. With no blocker the reservation must succeed. For reads, check namespace fences
first, then operation credits, then visibility. These checks don't predict what eviction could
reclaim.

Cancellation stops delivery to the client. It doesn't apply pending I/O. A read close must retain
its pin and retired charge until close application. A known cleanup failure can release a credit
while keeping the garbage charge. A lost result keeps its unresolved obligations.

### Require settlement after faults stop

Every prefix, even an empty one, ends with a bounded recovery tail. Stop arrivals and restarts, let
I/O return, retry cleanup and give each pending owner a fair turn. Don't sidestep credit pressure by
closing every reader first. Already observed failures still need their cleanup paths.

At the end, model and Engine must agree on live values and charges. No temporary pins, credits,
buffers or fences may remain occupied. Publish, read and close a fresh value to check that the cache
can do useful work again. Exceeding the
[seeded event allowance](../../crates/kuna-server/src/simulation/seeded.rs) fails the history. This
argument assumes retiring readers and eventually successful I/O and unlink. Fixed histories for
permanent failure and lost outcomes must retain their owners instead. The bound is on scheduled
events, not request latency.

## Check the observers

```sh
cargo test --locked --offline -p kuna-server sim_generated_ -- --nocapture
```

Make the checker distinguish a real defect from a plausible-looking state: release a credit early
while totals balance, supply a stale identity, or withhold cleanup or close application. A negative
control must reach its target and reject the wrong observation. Restore the omitted work and check
settlement.

Forging an observation tests the oracle. To establish that production can actually make the mistake,
use a targeted implementation mutation and retain the patch, source and binary identities, command
and failure. A production assertion firing isn't independent detection.
[Mutation testing](diagnostics.md#challenge-accounting-and-ownership-tests) is opt-in.

Routine CI checks required overlaps across a fixed seed set. To find a seed for an overlap, run:

```sh
cargo test --locked --offline -p kuna-server sim_interleaved_faults_independent_values_and_ownership -- --nocapture
```

For each overlap, `count` totals occurrences across the 1,000-event prefixes and `first_seed` is the
first seed with a nonzero count. Replay that seed with `--events 1000` and check
`simulation.semantic_coverage`. Settlement events don't contribute to these counts.

For example, replay the pressure admission race with scheduler version 7:

```sh
cargo xtask explore -- --seed 16 --events 47
cargo xtask explore -- --seed 16 --events 48
```

Compare `simulation.semantic_coverage.competitor_waited_for_cancelled_unlink`. At 47 events it's
zero. The first eviction freed enough space for the smaller PUT, but the cancelled admission still
owns the second unlink. The competitor waited both before and after Engine received the result.
Event 48 applies it and the same competitor reserves its upload. Only that prefix counts the
witness, even though both runs settle. The
[pressure history](../../crates/kuna-server/src/simulation/seeded/pressure.rs) checks the victim,
fence, credit and stored bytes while the result is held.

Longer campaigns need a question and a budget. For release-guard or overflow changes, also run a
small declared seed set through the optimized executable, for example seeds 0, 7 and 19 at 1,000
events with `cargo xtask explore`. Keep stdout and stderr.
