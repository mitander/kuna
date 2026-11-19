# Simulation and replay

The simulator runs the same Engine as the server. What changes is the disk: tests choose when an
operation executes, when its result arrives and when Engine applies it. That makes an awkward race
repeatable without adding sleeps to a worker test.

## Capture a checkpoint

From the repository root after [setup](../DEVELOPMENT.md#setup):

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

These commands stop the
[same cancellation history](../TESTING.md#inspect-an-upload-after-cancellation) at different points:

| Stage                  | What to look for                                                          |
| ---------------------- | ------------------------------------------------------------------------- |
| `reservation_released` | Zero reserved bytes, but 58 bytes still charged as garbage                |
| `slot_reused`          | Same upload slot, new generation                                          |
| `stale_rejected`       | The old write returned. The replacement's written position is still zero. |
| `complete`             | Zero reserved bytes, 68 stored bytes, one rejected stale notification     |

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
repeated flags and missing values are errors. Reduce `--events` to find the first failing prefix.
Prefix N+1 replays from the beginning and takes one more step. A capture isn't a checkpoint you can
resume or a way to roll back a live server.

A reproducible history needs source, compiler, target, config, initial state, scheduler version,
seed and prefix. A seed alone won't survive a change in RNG draw order. Keep operation selection and
draw order stable during refactors. Bump the scheduler version for intentional changes. Keep the
binary unchanged from launch through replay: hashing a replaced pathname doesn't identify the
already-loaded image, including on macOS. Retain the failing history as a fixed regression. Add a
general shrinker when there's a failure prefix replay can't isolate.

## Simulation contract

### Model the intervals another operation can observe

Let a rename succeed but withhold its completion. The filesystem now names the replacement while
Core still names the old version. A new open on that key must wait. Another key with spare resources
should still progress. Model execution, notification and application separately wherever collapsing
them would hide an observable state.

Use production jobs and completions, not a second coordinator. Generated histories must reach the
declared faults and overlaps during exploration, with healthy work between fault-heavy intervals.
Don't count the recovery tail as exploration coverage. Keep fixed histories for specific races. Use
literal bytes and digest vectors where version tags alone can't detect a swap. Real file
descriptors, worker delivery, lock retention and recovery still need native tests.

### Keep expected values and owners independent

After each event, calculate what should be visible from the test history. Don't copy Core's
accounting or eviction policy into the oracle. A balanced total can hide a pin on the wrong
generation. Hold the job or completion and check _who owns what_ as well as the sums. Snapshots
describe those semantics, not private struct layout.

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

Routine CI runs a fixed seed set and checks required overlaps. Longer campaigns need a question and
a budget. For release-guard or overflow changes, also run a small declared seed set through the
optimized executable, for example seeds 0, 7 and 19 at 1,000 events with `cargo xtask explore`. Keep
stdout and stderr.
