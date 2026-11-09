# Simulation and replay

The [cancellation walkthrough](../TESTING.md#a-cancellation-history-you-can-stop) follows one
request whose work outlives it. This reference covers checkpoints, replay identity and the
independent model behind the histories. Run commands from the repository root after
[setup](../DEVELOPMENT.md#setup).

## Capture a checkpoint

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

Each checkpoint has a specific observation:

- `reservation_released`: reservation is zero, while 58 bytes remain charged as garbage.
- `slot_reused`: the same upload slot now has a different generation.
- `stale_rejected`: old progress was rejected and the replacement's written position remains zero.
- `complete`: reservation is zero, stored bytes are 68 and one stale notification was rejected.

## Replay identity and arguments

The random scheduler can stop at an event prefix. Asking for N+1 reruns the history from the
beginning and executes one more event. A bookmark binds source SHA-256, compiler, target,
configuration, the two-value initial store, scheduler version, seed and prefix.

Version 6 uses source-owned SplitMix64 with an FNV semantic signature. Publication execution, result
notification and metadata application remain separate choices. Read-close preparation, physical
execution, notification and application are now separate too. The seeded model has three credits and
three buffers so idle closure competes with uploads. Fixed histories retain four-credit limits.
Reader release opportunities are spaced 16 events apart except when credits are full. Rejected
owners retry without that spacing. Close application opportunities are spaced four events apart to
retain replacement overlap while other credits remain usable. The fair tail has no such delay.

The operation set and these workload choices intentionally change version 5's histories. Refactors
must preserve operation choice order, coverage bits and RNG draw order unless deliberately changing
the scheduler version. Historical captures stay bound to their producing source and scheduler, not
regenerated for version 6.

Before seeded execution, the CLI and seeded tests flush a `simulation-reproduction` JSON record to
stderr. It includes source SHA-256, executable-file digest, compiler, target, profile, optimization,
encoded Rust flags, debug-assertion setting, model/operation limits, initial state, scheduler
version, seed and requested prefix. The record survives a later assertion panic without changing
scheduler choices or the final stdout capture format. A file-read or output failure prevents
execution.

Run from an owned, stationary artifact. Don't rebuild, overwrite or replace its executable file from
launch through replay. `executable_file_sha256` hashes the file at `current_exe()` and is cached per
process. The record states `executable_file_assumption: "unchanged_since_launch"`. It doesn't
establish loaded-image identity if the pathname was replaced, including on macOS. The executable
test uses its own copy and checks its digest before launch and after exit.

A returned simulation error also produces a failed stdout capture and nonzero exit. A panic can
prevent that final capture. Save stdout and stderr, not just the seed, with matching source and
executable. Invalid arguments or output failure can prevent a complete record. For a longer history:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

The defaults are `--seed 1 --events 1000 --debug-stage complete`. Flags can appear in any order.
Repeated or unknown flags, missing values and counts above one million are rejected. A capture is a
record for replay from the beginning, not enough state to restore the simulator or roll back a live
process.

To locate a failure, replay the same source, executable and seed with shorter prefixes. Inspect the
passing/failing boundary and preserve the important history as a fixed regression. A general
shrinker needs a demonstrated case that prefix replay can't resolve. Don't silently change the
scheduler or regenerate an expected snapshot to make a failure disappear.

### Expected cancellation snapshot

`crates/kuna-server/src/snapshots/cancel_reuse.json` is the reviewed expectation for the fixed
history. There is no automatic update command. Change it when expected behavior changes, not when
private layout changes or implementation fails to match it.

## Simulation contract

The simulator calls production Engine coordination and settlement as well as Core. Its own work is
scheduling, RNG, modeled execution and the complete namespace. It must not reproduce Engine's
operation lifecycle, credit accounting or namespace fences in another coordinator.

The [operation histories](../TESTING.md#coverage-by-guarantee) use owned jobs and completions, not
synchronous compatibility mutation methods. The random driver's semantic version oracle remains
independent of fixed read histories' modeled bytes and digest fixtures.

### What each layer can establish

The seeded model derives values, progress, pins and charges from its own history. Fixed read
histories specify literal bytes and digest vectors independently. `audit_core_records` additionally
checks production-record consistency, but isn't an independent semantic oracle.

Modeled descriptors and syscall outcomes drive real Engine preparation, submission, execution and
application. That exercises the production coordinator, not the filesystem. Fixed held-result
histories stop in Preparing, Queued, Executing and AwaitingApplication to challenge early credit,
buffer, pin or fence release. The cancellation history also retains its reviewed semantic snapshot.

Native observations establish real bytes, inodes and descriptor lifetimes under controlled syscall
outcomes. [Executor and integrated worker tests](../TESTING.md#native-executor-protocol) exercise
real scheduling, completion delivery, fatal paths, lock retention and drain. Executable tests cover
wire behavior and restart. Those observations do not qualify an installed service.

Receiving a completion doesn't make its resources available. These layers check that rule at
different boundaries, with different evidence.

### Values and resource owners

The independent oracle tracks complete values, versioned pins, namespace state and expected owners,
charges and pending work. It doesn't take answers from production pools or eviction choices. After
every event it checks:

- One upload owner for each private entry and at most one live value for each key.
- The exact resource kind per pending upload and its credit/buffer owners.
- Matching model pins and Core readers, including generation and stable entry identity.
- Complete reservation/live/retired/garbage charges and the resource inequality.
- The values lookup and pinned reads are expected to return.

[seeded.rs](../../crates/kuna-server/src/simulation/seeded.rs) derives resource kinds and credits
from semantic pending intents, not the execution inventory. Writes hold buffers, publications and
read closes do not, and cancellation retains the resource kind implied by still-pending I/O.
Negative controls swap resource kinds or release/assign credits and buffers while totals remain
balanced. The independent oracle must reject them without relying on a production assertion.

The generator retains actual publication jobs, then completions, across separate execution,
notification and application events. Its independent intent records specify the operation identity,
credit phase and key-local fence until application. The modeled physical namespace changes at
successful execution, while expected lookup visibility changes only at application. Competing
read/admission attempts must remain fenced, and eviction must skip the pending key. Unrelated keys
can progress with spare resources. A modeled read-open compares the physical semantic version with
metadata, and an existing descriptor retains its pinned version through replacement.

Closing-reader intents retain the exact reader incarnation, entry, version and close-operation
identity through physical closure and notification. Close preparation under credit pressure retains
the idle descriptor and pin for retry. A read close claims no namespace fence. Replacement can
retire the pinned version, but cannot change its value or release its charge until close
application. The modeled descriptor disappears at physical execution, not at pin release.

Cleanup can fail and return its operation credit without releasing the garbage charge. Successful
retry must remove that obligation. These checks remain semantic value and resource observations, not
verified download bytes or filesystem recovery. Fixed byte/digest, rollback, unknown-outcome and
native histories remain. Snapshots preserve values, owners, charges and pending work, not private
pool layout.

### Failure, overlap and healthy progress

The scheduler issues writes separately from completion delivery. It can duplicate notifications,
cancel pending writes, deliver stale outcomes after reuse, fail writes, renames or cleanup, hold
readers through replacement/eviction and restart from the modeled complete namespace. Publication
results can wait before notification and again before application. Read-close jobs wait before
execution and their results wait before notification and application. Submission and physical
execution of a close share one event. Setup, body-write returns, read-open, eviction and cleanup
still execute and apply within one selected event.

Histories start with two specified complete values, so reads and eviction don't depend on a new
upload succeeding. Two hot keys, long-held readers and a four-entry pool create overlap and metadata
pressure. Separate byte properties exercise reservation pressure. Fault-heavy intervals alternate
with healthy ones.

The fixed run repeats 32 seeds of 1,000 events exactly. All 18 operation classes and 20 semantic
counters must execute. The original overlap requirements remain:

- Cancellation with pending I/O.
- Stale completion after reuse.
- Failed publication.
- Replacement with a pinned reader.
- Metadata exhaustion.
- Failed write after a partial write.

The additional counters require publication execution and notification, fenced reads and admissions,
unrelated-key work while a result is held, one publication applying while another result is held,
and failed cleanup. Close counters additionally require preparation, execution, notification,
replacement while closing, credit-pressure rejection followed by a later successful preparation, and
unrelated-key progress with a spare credit while a close is held. Coverage comes only from the
random prefix, not settlement.

This fixed set runs in routine CI. Longer campaigns are opt-in or separately budgeted. Release-guard
or overflow changes also need a short declared seed set in the optimized executable, for example
seeds 0, 7 and 19 at 1,000 events with `cargo xtask explore`. Preserve stdout and stderr. Coverage
and targeted mutation remain diagnostics without percentage gates.

Every semantic counter must be nonzero across the fixed seeds. A separate healthy-window publication
counter must not advance during fault-only intervals, even if they publish. See
[observer controls](../TESTING.md#negative-controls-for-the-observers) for wrong-value and owner
checks.

<a id="progress-assumptions"></a>

### Per-history settlement

Every generated prefix, including an empty prefix, must settle under supplied recovery conditions.
The tail stops arrivals and restarts, supplies returning successful I/O and cleanup retries, and
serves pending upload and closing-reader intents round-robin. Idle readers request closure, but a
credit rejection retains their owners while other issued work returns. Readers do not all close
before uploads get a turn. Already executed failures remain failures and must take their cleanup
path. No timeout changes an unknown outcome into success.

The allowance is 413 attempted events for the current small model. Each of four pending uploads can
need four issue/return pairs, five sealing/publication steps and one cleanup attempt, at most 56
productive events. Two readers each need four close steps, adding eight. Every fair sweep attempts
at most six obligations and advances at least one: occupied credits have returning work, held close
results need no new credit, and successful application removes any blocking fence. Thus 64 sweeps
cost at most 384 attempts, including rejected preparations. Add ten bounded admission/eviction
attempts, fourteen events for a fresh upload and five for its read/close. The named budgets live
beside `SETTLEMENT_EVENT_ALLOWANCE` in `seeded.rs`. Suppressed settlement exhausts this allowance
rather than spinning indefinitely or borrowing another history's progress.

At settlement the independent model and Engine must agree on remaining live values and charges, with
no uploads, pins, private/retired/garbage entries, held jobs/completions, credits, buffers or
namespace fences left over. Bounded successful eviction then makes room if needed for a fresh
admission, publication and semantic read. That work must also settle. The capture's
`settlement_events` reports tail work separately from prefix signature and coverage.

Permanent I/O failure, permanently held readers and lost/unknown physical outcomes do not meet these
recovery conditions. Fixed degraded/recovery histories retain their fences, credits, pins and
charges rather than claiming successful settlement. A bounded history isn't an exhaustive search or
a promise that every request finishes. Native tests still need to observe rename, reader lifetimes
and cleanup on real storage.

### Challenge the generated observers

```sh
cargo test --locked --offline -p kuna-server sim_generated_ -- --nocapture
```

The controls use ordinary generated choices, not a hand-authored failure schedule. Across seeds 0–31
at 1,000 events, they challenge retained publication ownership before notification and before
application. Removing a fence or returning a credit in an otherwise balanced observation must fail
the independent oracle. At the existing 640-event fault-window boundary, a second control suppresses
cleanup for naturally reached garbage. The history must exhaust its allowance even after every
credit and buffer returns. Restoring cleanup must then settle it.

Close controls challenge held preparation, physical results and notified results separately. They
forge early pin/credit release, missing or stale close owners and an incorrectly assigned transfer
buffer. A separate control suppresses close application, requiring the finite tail to fail with its
pin and credit still retained. A naturally reached pressure prefix must retain its idle owner and
then settle through interleaved recovery. Fixed cancelled-read histories cover retained closure for
open, verification and streaming cancellation in every pending phase. Lost close outcomes retain
their pins and retired charges outside the fair-tail promise. Native descriptor and fatal-process
checks remain at their physical owners.

Each control reports reached and rejected counts. An unexercised fault fails separately from an
exercised mistake accepted by the oracle. Forged observations validate the observer, not production
fault reachability. Disposable Engine mutations can separately test that distinction. Preserve their
patch, source/artifact reproduction records, command and failure observation. A production assertion
alone is not independent defect detection. The existing
[mutation diagnostic](diagnostics.md#challenge-accounting-and-ownership-tests) remains opt-in.
