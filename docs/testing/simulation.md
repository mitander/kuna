# Simulation and replay

Use simulation to explore ordering and resource ownership through production Engine/Core. It can
hold outcomes that are difficult to arrange on real storage, but cannot establish filesystem or
worker behavior. The [cancellation walkthrough](../TESTING.md#inspect-an-upload-after-cancellation)
shows one request whose work outlives it.

Run commands from the repository root after [setup](../DEVELOPMENT.md#setup).

## Capture a checkpoint

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

Follow the value and its owners across checkpoints:

- `reservation_released`: reservation is zero, while 58 bytes remain charged as garbage.
- `slot_reused`: the same upload slot now has a different generation.
- `stale_rejected`: old progress was rejected and the replacement's written position remains zero.
- `complete`: reservation is zero, stored bytes are 68 and one stale notification was rejected.

The reviewed expectation is
[`cancel_reuse.json`](../../crates/kuna-server/src/snapshots/cancel_reuse.json). Change it when
expected behavior changes, not to match a failing implementation or a private layout change.

## Replay a failure

The scheduler can stop at an event prefix. Asking for N+1 reruns from the beginning and executes one
more event. A bookmark binds source, compiler, target, configuration, initial state, scheduler
version, seed and prefix. A capture is an observation, not enough state to restore execution or roll
back a live server.

Save stdout and stderr with the matching source and executable. Before seeded work, the CLI and
tests flush a `simulation-reproduction` record to stderr so identities can survive a later panic. A
returned simulation error also produces a failed stdout capture and nonzero exit. Invalid arguments,
output failure or a panic can prevent a complete capture.

Keep the executable file unchanged from launch through replay. Its recorded file digest is not proof
of the loaded image if that pathname was replaced, including on macOS. For a longer history:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

The defaults are `--seed 1 --events 1000 --debug-stage complete`. Counts above one million, unknown
or repeated flags, and missing values are rejected.

Replay shorter prefixes to locate the first failing boundary, then retain that history as a fixed
regression. Preserve operation choice and RNG draw order during refactors. Deliberate scheduler
changes require a version change, not regenerated captures that conceal a failure. A general
shrinker needs a case that prefix replay cannot resolve.

## Simulation contract

The simulator supplies scheduling, randomness and modeled external outcomes. It uses production
Engine jobs, completions and settlement. It must not implement a second coordinator or copy Core's
accounting and eviction decisions into its oracle.

### Model the intervals another operation can observe

Separate physical execution from notification and metadata application where those intervals affect
visibility or ownership. For example, a rename can finish while the coordinator still retains the
old metadata and publication fence. A competing read must not combine the new filename with the old
metadata. Unrelated work should still progress when resources are available.

Generated histories must reach their declared faults and overlaps during exploration, with healthy
work between fault-heavy intervals. The recovery tail cannot supply missing coverage. Keep fixed
histories for discriminating schedules. Literal-byte and digest checks establish facts that semantic
versions cannot. Native observations remain necessary for actual descriptors, files, worker
delivery, lock retention and recovery. Neither a model nor an equal replay capture qualifies an
installed service.

### Keep expected values and owners independent

After each event, compare observable values and resource ownership with expectations derived from
the test's history, not from production pools or policy. A balanced total can still hide the wrong
version, pin, credit, buffer or fence owner. Snapshots should preserve those semantics rather than
private record layout.

Retain jobs and outcomes while checking each observable interval. Cancellation suppresses delivery,
not settlement. Reader closure must keep its pin and retired storage charge until close application.
A known cleanup failure can return a credit without erasing garbage. Unknown outcomes retain their
obligations rather than becoming failed I/O.

### Require settlement after faults stop

Every generated prefix, including an empty one, must have a bounded recovery tail. Stop new arrivals
and restarts, supply returning successful I/O and cleanup retries, and give each pending obligation
a fair turn. Credit pressure must not be bypassed by assuming all readers close before uploads can
proceed. Already observed failures must still take their cleanup paths.

At settlement, the model and Engine must agree on live values and charges, with no temporary owners,
pins, credits, buffers or fences left over. Then publish, read and close a fresh value to show
useful work can resume. Exhausting the event allowance must fail rather than spin or borrow progress
from another history. The allowance and its derivation live beside the
[seeded implementation](../../crates/kuna-server/src/simulation/seeded.rs).

This promise assumes returning I/O, retiring readers and eventually successful cleanup. Permanent
failures and lost physical outcomes remain outside it. Their fixed histories must retain the
unresolved owners. A bounded recovery tail is not an exhaustive search or a request-latency promise.

## Check the observers

```sh
cargo test --locked --offline -p kuna-server sim_generated_ -- --nocapture
```

Negative controls must reach the interval they challenge and reject a plausible wrong observation.
Useful controls include early resource release while totals balance, stale identities, and withheld
cleanup or close application after other resources return. Restore the omitted work and require
settlement. An unexercised control cannot pass.

Forged observations test the oracle, not whether production can make that mistake. A targeted
implementation mutation can establish reachability. Preserve its patch, source/executable
identities, command and failure observation. A production assertion firing is not independent
semantic detection. [Mutation testing](diagnostics.md#challenge-accounting-and-ownership-tests)
remains opt-in.

Routine CI owns the fixed seed set and required overlap coverage. Longer campaigns need a declared
question and budget. Release-guard or overflow changes also need a short declared seed set in the
optimized executable, for example seeds 0, 7 and 19 at 1,000 events with `cargo xtask explore`.
Preserve stdout and stderr. Coverage and mutation are diagnostics, not percentage gates.
