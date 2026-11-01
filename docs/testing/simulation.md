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

Version 4 uses source-owned SplitMix64 with an FNV semantic signature. It includes owned upload
lifecycle jobs and the shared namespace fence, which affects which operations can proceed. Refactors
must preserve operation choice order, coverage bits and RNG draw order.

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
outcomes. The executable has separate wire, restart and storage tests. Concurrent workers still need
scheduling, completion delivery, fatal-failure, store-lock-retention and shutdown tests. Those paths
remain unimplemented and unqualified.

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

In [seeded.rs](../../crates/kuna-server/src/simulation/seeded.rs), `History::check` derives resource
kind from each `Model.pending` intent: no owner for an absent record, one private file for idle
intent, a write job for pending writes or a publication job for pending publication.
`Model::check_credits` derives expected queued writes and publications from the same semantic
intent, not the execution inventory. Writes hold a buffer. Publications don't. Cancellation retains
the resource kind implied by still-pending I/O.

Negative controls reject missing, extra and misclassified owners. A publication/private-file swap
must fail even when aggregate counts and private bytes match. Forged captures also keep totals
balanced while incorrectly releasing or adding a publication credit, or assigning it a buffer. These
checks observe after-event ownership under the seeded scheduler's atomic rename/application
boundary. Fixed held-result histories cover the gap that atomicity leaves.

The oracle must find defects even when no production assertion fires. Its controls must challenge
observations, not just provoke a panic. Fixed schedules and snapshots preserve semantic values,
owners, charges and pending work. Private pool layout isn't a snapshot contract.

### Failure, overlap and healthy progress

The scheduler issues writes separately from completion delivery. It can split or duplicate a
completion, cancel pending work, deliver stale outcomes after reuse, fail writes or renames, hold
readers through replacement/eviction and restart from the modeled complete namespace.

Histories start with two specified complete values, so reads and eviction don't depend on a new
upload succeeding. Two hot keys, long-held readers and a four-entry pool create overlap and metadata
pressure. Separate byte properties exercise reservation pressure. Fault-heavy intervals alternate
with healthy ones.

The fixed run repeats 32 seeds of 1,000 events exactly. All 13 operation classes and six overlaps
must execute:

- Cancellation with pending I/O.
- Stale completion after reuse.
- Failed publication.
- Replacement with a pinned reader.
- Metadata exhaustion.
- Failed write after a partial write.

This fixed set runs in routine CI. Longer campaigns are opt-in or separately budgeted. Release-guard
or overflow changes also need a short declared seed set in the optimized executable, for example
seeds 0, 7 and 19 at 1,000 events with `cargo xtask explore`. Preserve stdout and stderr. Coverage
and targeted mutation remain diagnostics without percentage gates.

Every semantic counter must be nonzero across the fixed seeds. Healthy-window publications have a
separate internal counter, outside replay JSON. A fault-only interval must not advance it. A seeded
test checks that distinction with a fault-only interval that really publishes. Separate
[observer controls](../TESTING.md#negative-controls-for-the-observers) reject wrong values and
unowned pins.

### Progress assumptions

Progress depends on returning I/O, continuing cleanup retries, retiring readers and enabled
operations being selected. Permanent faults or pins can prevent admission. A bounded history isn't
an exhaustive search or a promise that every request finishes. Native tests still need to observe
rename, reader lifetimes and cleanup on real storage.
