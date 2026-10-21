# Testing

Run `cargo xtask ci` for an ordinary change. File/socket work also needs `cargo xtask native`. The
commands below run from the repository root after setup. The Linux section covers the released
client and measurements.

**Command reference:** [ordinary checks](#running-checks),
[Linux client and benchmarks](#linux-client-and-benchmark-qualification),
[an existing binary](#exact-artifact-checks).

## A cancellation history you can stop

The cancellation test starts a ten-byte upload, acknowledges three bytes, then issues the remaining
seven through Engine before cancelling it. The reservation drops to zero. There are still 58 bytes
charged to storage: the ten-byte body and its 48-byte envelope. That charge stays until cleanup
succeeds.

Next it starts a twenty-byte upload. There's only one upload slot, so it has to reuse the old one.
Then it delivers the remaining seven bytes from the cancelled upload. The slot number matches, but
the generation doesn't. `wrote` returns false and the new upload's written position stays at zero.
After the old operation settles and cleanup is observed, the test reaps its charge and publishes the
new value.

```text
upload slot   cancel --> reuse with new generation --> reject old notification
old storage   58 bytes retained --------------------> settle I/O + cleanup --> reap
```

_Figure 1. Separate resource lifecycles in the fixed modeled history. Arrows show order within each
row. The new upload is published after the old cleanup._

We keep this sequence as a fixed history. You can stop between cancellation, slot reuse and the late
completion and inspect the state at each point. The random scheduler also exercises these cases, but
having this sequence available makes it easier to work on.

<a id="replay-debug-control-and-snapshots"></a>

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

At each stop point, check:

- `reservation_released`: no reservation, but 58 bytes of garbage remain charged.
- `slot_reused`: the same upload slot has a new generation.
- `stale_rejected`: the old completion was rejected, and the new upload's written position is still
  zero.
- `complete`: no reservation, 68 stored bytes and one rejected stale notification.

The random scheduler separately stops at the requested event prefix. N+1 runs one event beyond N. A
bookmark binds source SHA-256, compiler, target, configuration, the two-value initial store,
scheduler version, seed and prefix. Version 3 uses source-owned SplitMix64 and an FNV semantic
signature. Preserve operation choice order, coverage bits and RNG draw order when refactoring.

Failures emit a bookmark and exit nonzero. Keep stdout and stderr, not just the seed. Bad arguments
or output failure can prevent a complete capture. For a longer run:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

Defaults are `--seed 1 --events 1000 --debug-stage complete`. Flags can appear in any order.
Repeated/unknown flags, missing values and event counts above one million are rejected. The runner
replays from the beginning. A capture doesn't contain enough state to restore the simulator or roll
back a live process.

`crates/kuna-server/src/snapshots/cancel_reuse.json` is the reviewed expected result of the fixed
history. There is no automatic update command. Change it when the expected behavior changes, not to
match a new private layout or accommodate a failing implementation.

## Running checks

<a id="ordinary-completion-and-targeted-lanes"></a>
<a id="setup-and-commands"></a>

Contributor checks need Python 3.10+ and Node.js 22+ already available on `PATH`. Node runs the
checksum-pinned local Pyright package. Setup does not require npm or install a Python package.

On a fresh checkout:

```sh
cargo fetch --locked
cargo xtask setup
```

Setup downloads checksum-pinned tools and locked dependencies. It leaves the default toolchain,
shell and hooks unchanged. Later xtask commands use locked offline resolution. Missing tools produce
a setup instruction. The local `xtask/dprint-exec.json` descriptor has no remote references, so an
empty dprint cache cannot trigger a plugin download during a check.

Use the compiler in `rust-toolchain.toml` and the single workspace lockfile. The root owns profiles
and lints. The client fixture has its own compiler/lockfile.
[STYLE](../STYLE.md#use-the-canonical-formatter) explains formatter selection.

Run `cargo xtask ci` for ordinary completion. Cross-cutting runtime changes also need
`cargo xtask native`. Client, benchmark or exact-artifact changes need the applicable Linux lane as
well, except for [verifier-only completion](#verifier-only-completion). Recovery, publication,
access or hostile-input changes also need independent read-only review. The Linux lanes may run
after commit in [hosted CI](#hosted-ci). They are not a synchronous local pre-commit requirement.

During iteration, use the focused owner:

- `cargo xtask fmt-check`: canonical formatting, Python lints and shell syntax.
- `cargo xtask python-check`: selected Ruff rules and strict Pyright across maintained Python.
- `cargo xtask docs-check`: shared Rust declarations and rustdoc.
- `cargo xtask unit`: the workspace's `unit_` tests.
- `cargo xtask sim`: the server's `sim_` tests.
- `cargo test --locked -p kuna-core`: Core tests without compiling the server.
- `cargo tree --locked -p kuna-core`: Core's dependency direction.

These checks already run in `ci`, so there's no need to repeat them all immediately before it. Check
that a test filter actually ran tests. `cargo test --workspace` runs units, simulation and tooling,
leaving the ignored native adapter tests for `native`.

`ci` checks formatting, selected Python lints, strict Python types, strict all-target workspace
Clippy, shared-interface documentation, warning-denying private-item rustdoc, units, offline
fixture-observer regressions, bounded simulation and release compilation. It opens no sockets and
does not execute a client or benchmark. `docs-check` checks Rust declarations and rustdoc links.
Prose still needs review against the code.

`native` uses the built release executable, real files and loopback sockets, ignored adapter tests
in an optimized Rust test binary, and proxy checks for partial transfers, lost replies and
credential redaction. All storage and listeners belong to the test. Report the command and tested
source/artifact, rather than treating a CI workflow definition as evidence that it ran.

Cargo's artifact messages locate the `kuna` binary from `kuna-server`, including with a custom
target directory. The path is saved in `.build/binary-path`. Python launches use `KUNA_BINARY` or
that file. They don't assume `target/release/kuna`.

## Hosted CI

The [Checks workflow](../.github/workflows/check.yml) starts on pushes and pull requests. A local
commit alone does not start a pipeline. Every run checks `ci` and `native` on Ubuntu and macOS.

Full Linux qualification is opt-in. Request it with a tip commit whose subject starts with the
reserved `qualify:` prefix:

```text
engine: clarify worker names
qualify: change engine write ordering
```

The first example runs the ordinary checks. The second also requests all four Linux qualification
lanes. This prefix is an explicit exception to component-oriented commit subjects. It selects tests,
not a release or breaking-change declaration. The match is case-sensitive and checks only the tip
subject, not commit bodies or earlier commits in a push. Tags use the tagged commit's subject.

For pull requests, selection reads the PR head commit's subject rather than the synthetic merge
subject. Execution keeps GitHub's normal PR merge checkout, so results cover the proposed combined
source. A manual **Run workflow** dispatch always requests full qualification for the selected ref,
without requiring another commit or a particular subject.

When requested, four independent Ubuntu jobs run the complete client/reuse, history, benchmark and
backend-comparison lanes in parallel after both ordinary-check jobs pass. Each gets a fresh checkout
and uses the maintained `qualify` or `experiment` command, followed by explicit retained-evidence
verification. The lane commands still own preparation and common checks for their retained
executable. CI does not substitute a different job's binary or cache a previous pass.

`Required checks` rejects failed ordinary checks, failed selection and missing or unsuccessful
requested qualification. It accepts an intentionally unrequested qualification skip. Consequently,
an ordinary green pipeline is not a qualification result. When lane selection requires Linux
evidence, request and complete it for the source being accepted before merging or claiming
qualification. Later source changes need another request. A local commit may precede those results.

Repository branch rules can require `Required checks`, but that check alone does not enforce opting
in. The workflow does not install branch rules or waive the lane requirements above.

Each requested Linux job retains its results and failure logs as `linux-qualification-SUITE-ATTEMPT`
for seven days. A failure before result creation still has its workflow log. New runs on the same
ref cancel superseded pipelines. Opt-in selects whether the full lanes run, not reduced workloads
within them.

## What the tests observe

<a id="choose-the-smallest-proof-owner"></a>

A response can have the right body and still leave an open file or an early-released charge behind.
Choose observations that can expose the defect at its owner. Keep units beside the implementation,
simulation integration in its runner and E2E checks at the OS/client boundary. Don't widen
visibility to make an integration-test SDK.

- Inline `unit_` tests check parsing, arithmetic, capacity/generation edges, literal encodings and
  buffer limits.
- Rust simulation histories in [simulation.rs](../crates/kuna-server/src/simulation.rs) run
  production Engine private-write coordination/settlement and Core transitions with independently
  modeled values/resources. Publication/read/eviction operation coordination and actual workers
  remain unimplemented.
- [native_tests.rs](../crates/kuna-server/src/server/native_tests.rs) runs ignored `native_` tests
  with actual files/resources and controlled syscall outcomes.
- [test_server.py](../tests/test_server.py) checks the executable, socket, wire responses and owned
  storage.
- [client.py](../tests/kuna_tooling/client.py) checks released client builds, cache use, fallback
  and independent output.
- [benchmark.py](../tests/kuna_tooling/benchmark.py) measures matched workload outcomes and costs.

Use the smallest capable owner, not every test style for every feature. Accounting and settlement
invariants belong in Rust, not in a ripgrep build check. Native Rust tests establish filesystem,
descriptor, partial-I/O, worker-failure and shutdown behavior. Python observes released clients,
executable/deployment boundaries, retained artifacts and comparative measurements. A property
library is optional where it improves history generation or failure reduction.

Retain raw qualification observations once and derive summaries from them. This does not apply to
independently specified expected results, which must not call production helpers to get their
answers.

### Guarantee map

**Core and identities.** Tests exercise separate entry/upload/byte limits at capacities 1, 2 and 4,
byte boundaries, generation retirement and request-identity exhaustion. Failed admission cannot
partially claim records. Identity tests check distinct Rust types and stale rejection after
entry/upload/reader reuse. Core inspection checks page/transfer bounds and nonmutation of the full
state.

**Owned private writes.** Engine bounds operation credits and buffers separately. Simulation follows
owned jobs and completions through submission rejection, rollback, execution and application. Actual
partial progress survives errors, while cancelled or obsolete requests cannot advance a new upload.
A negative control conserves the reported totals while falsely treating an unapplied completion as
available. The independent owner check must reject it. Native cases use real private files to check
partial failure and delayed completion after request-slot reuse.

**Wire and inspection.** Protocol tables check probe/prefix/fanout paths and rejected heads,
including count and length bounds. Application capture checks literal JSON schema, identity
spelling, redaction and the fixed HTTP budget. The diagnostic encoder tries every caller-buffer
capacity below, at and above the literal result. Response units check the finite status/body
inventory and buffered/streamed framing at output-capacity boundaries. Admission classification
distinguishes expected HTTP rejection from unchanged propagation of invariant failures.

**Publication histories.** The simulator compares values and owners after every event. Fixed cases
hold readers through replacement from zero bytes through the object limit, compare old pinned
content with new lookup, and derive charges independently. Five publication crash boundaries check
restart against a separately modeled namespace. The cancellation history and semantic snapshot
retain the cleanup charge through slot reuse and late completion.

**Native ownership.** Tests observe files, descriptors, bodies and charges across replacement,
killed-process restart, interrupted upload, corruption, pressure, failed eviction unlink and EOF
after verified headers. Error-response paths retain and release pins too. Startup tests protect
unknown/unowned data, enforce the exclusive lock, use independent envelope fixtures and check
rejected settings before recovery or binding. Supported entry/byte changes are checked through
retention and restart.

**Injected faults.** Native adapter cases cover directory enumeration before claim and during
recovery, initial-envelope writes after file creation, partial private-body writes followed by
storage exhaustion, and private unlink. Thread-local `cfg(test)` guards scope these outcomes to the
adapter test. Observe real files, retained charges, rejection and healthy retry. This injection runs
in the Rust test binary. The ordinary executable has no fault controls.

**Collection discovery.** E2E parses XML independently and checks namespace, target, properties and
status. Before/after Core captures check that PROPFIND and rejected MKCOL don't mutate metadata.
Encoder units cover capacity without a second XML schema or whitespace snapshot. Inspection checks
bounds, redaction, nonmutation and allocation observations at the relevant boundary.

**Observer controls.** A wrong body of the right length must fail, as must values swapped between
keys. The model must reject a reader with no matching pin. An expected result produced by the
implementation under test would hide the same error on both sides.
[STYLE](../STYLE.md#shared-facts-and-independent-expectations) explains the intentional separation.
Keep individual regressions beside their implementation instead of cataloguing each new test here.

## Simulation contract

The runner must call production Engine coordination and settlement as well as Core. The runner owns
scheduling, RNG, modeled execution and the complete namespace. It must not reimplement Engine's
operation lifecycle, credit accounting or namespace fences. The oracle stores complete values,
versioned pins and expected resource owners, charges and pending operations. It does not copy
production pool layout or eviction decisions.

Private writes now use production Engine jobs, owned resources and completions. The driver checks
Preparing, Queued, Executing and AwaitingApplication credit/buffer ownership against independently
held model jobs and completions. Receiving a completion does not establish availability. The fixed
cancellation history retains the reviewed Core semantic snapshot through this path.

Namespace and pinned-value expectations remain in the independent semantic model. Setup/publication,
read/verification and eviction still reach Core through transitional Engine methods with synchronous
namespace obligations. Their future owned operation lifecycles and real worker scheduling, failure,
delivery and shutdown are not covered by the private-write tests.

After each event, it derives:

- One upload owner per private entry and at most one live value per key.
- A correspondence between model pins and Core readers, including generation and stable entry
  identity.
- Complete reservation/live/retired/garbage charges and the resource inequality.
- Expected lookup and pinned values.

Those checks are independent of production counters and assertions. Keep production assertions for
impossible internal relationships, but require the oracle to detect defects even when no assertion
fires. Negative controls must challenge the independent observations, not just provoke a panic.
Preserve important fixed schedules and semantic snapshots of values, owners, charges and pending
operations. Private pool layouts are not snapshot contracts.

The scheduler separates issued writes from their completions. It can split or duplicate completions,
cancel pending work, deliver stale outcomes after slot reuse, fail writes/renames, hold readers
through replacement/eviction and restart from the modeled complete namespace. Two specified complete
values start the history so reads and eviction don't depend on new uploads succeeding. Two hot keys,
long-held readers and a four-entry pool produce overlap and metadata pressure. Separate byte
properties test reservation pressure. Fault-heavy intervals alternate with healthy ones.

The fixed run is 32 seeds of 1,000 events, repeated exactly. All 13 operation classes must execute,
along with these six overlaps:

- Cancellation with pending I/O.
- Stale completion after reuse.
- Failed publication.
- Replacement with a pinned reader.
- Metadata exhaustion.
- Failed write after a partial write.

Every semantic counter must be nonzero across the fixed seeds.

Healthy-window publications have their own counter. A publication in a fault-only interval must not
advance it, and the seeded test checks a fault-only interval that really publishes. That counter is
internal, outside replay JSON. Negative controls cover a same-length wrong value and a Core reader
without a model pin.

Progress assumes I/O completes, cleanup retries continue, readers eventually release and enabled
operations get selected. Permanent faults or pins can prevent admission. These are bounded
histories, not an exhaustive state search or a claim that every request eventually completes. Native
tests supply the rename, reader-lifetime and cleanup observations that modeled I/O can't provide.

## Linux client and benchmark qualification

Use a fresh owned Linux x86-64 checkout with:

- [rustup](https://rustup.rs/) and a C linker.
- [Python 3.10+](https://www.python.org/downloads/).
- [Node.js 22+](https://nodejs.org/) for the local Python type checker.
- Git, curl, tar, unzip and SHA-256 tools.

Choose a new or empty output directory and select conformance suites explicitly:

```sh
cargo xtask qualify client reuse --output .build/linux-results
```

One coordinator provisions tools, runs `ci` and `native` once, retains the executable and replays
the same history twice. It prepares the pinned client fixture once for all selected suites. Then it
runs each complete suite, verifies retained evidence and prints the result with phase timings. There
is no pass cache or automatic change detection.

- `client`: trace conformance followed by three direct repetitions.
- `reuse`: two worker roots with independent artifact controls, followed by one direct-client run.
  This qualifies client reuse, not the whole-build outage allowance.
- No suite: common checks and replay only. This does not satisfy client or experiment qualification.

Experiments are separate, explicit selections. Each command runs the common checks once, then the
complete existing workload:

```sh
cargo xtask experiment history --output .build/history-results
cargo xtask experiment bench --output .build/bench-results
cargo xtask experiment comparison-baseline --output .build/baseline-results
```

`history` includes trace conformance and the full two-repetition build-history sweep. It can take
more than twenty minutes on a prepared machine. `bench` measures HTTP workloads. `comparison-all`
adds Kuna to the backend comparison. Comparison verification currently checks completion and
source/binary identity only, not the retained measurement contents. Its report states this limit.

Read `summary.json` for the ordered suite selection, source-manifest/binary digests, individual
phase results, verification status, elapsed times and log paths. Progress also appears on stdout.
Replay captures are separate from stderr. Each suite has its own child directory, such as `client/`,
`reuse/` or `history/`. Within that directory, existing observation formats and completion paths are
unchanged. For example, client direct completions are
`client/direct/repeat-N/client-completed.json`, and reuse completion is
`reuse/reuse/completed.json`.

The command succeeds only after all selected workloads and their retained-evidence checks pass. A
killed runner can leave `running` in the summary. The directory retains the tested executable,
identities and derived `verification.json` report. The verifier checks observations independently
rather than trusting that report. `KUNA_RUN_ID` and `KUNA_SOURCE_ID` are optional caller labels,
recorded without verification. Offline `tests/test_linux.py` checks orchestration using fake
commands.

Use xtask for assembled runs. The old `tests/linux.sh` entry point and lane aliases are retired.
`qualify --output DIR` replaces `fast`. Client qualification and benchmark experiments are separate
commands rather than an implicit `all` selection. Scenario modules remain directly executable in an
already prepared fixture, without forwarding scripts.

### Tooling ownership

`tests/kuna_tooling/` is the importable, standard-library tooling package. `run.py` owns
preparation, selection, isolated output roots and phase reporting. `cli.py` parses developer
commands. xtask forwards to the single `tests/tooling.py` entry point. The shell setup scripts
provision pinned tools and dependencies, but do not choose or run scenarios.

`server.py` owns the reusable loopback process fixture, outside the executable tests. Client and
proxy modules own external process interactions and explicit fault schedules. History, benchmark and
comparison modules own experiments. `verify_evidence.py` owns bounded retained-evidence reads and
independently specified acceptance checks. Shared source inventory lives in `source.py`. Expected
responses and success criteria remain independent of dispatch. Measurement still lives with the
existing fixture, and history still duplicates build records. Neither is normalized by this
orchestration boundary.

### Verify retained evidence

```sh
cargo xtask verify /path/to/linux-results --expect client reuse
```

Supply the exact ordered suites you expected. Use `--expect` with no suite names for common checks
only. Explicit expectations prevent a shorter run from satisfying a larger request. The verifier
reads saved files without executing the retained binary, invoking the queue, downloading tools or
rerunning clients. It checks consistency with the selected source. The original command or queue
outcome needs separate confirmation. The JSON distinguishes `evidence: consistent` from
`queue_outcome: not_verified`.

For standalone client reuse qualification, select `--expect reuse`. It requires both workers'
artifact controls, warm-hit and invalid-source checks, simultaneous startup probes and the separate
direct-client completion. Its completion record cannot satisfy whole-build outage acceptance.

The verifier checks:

- **Run and inputs:** the exact phase inventory and logs, complete source-path inventory and SHA-256
  of local inputs.
- **Executable and replay:** the retained executable against both digests, successful equal bounded
  replays and supported schemas/bookmarks.
- **Client:** measurement/configuration identities, uncached output controls, warm hits, invalid
  compilation and recorded interruption/repair/fallback.
- **Benchmark:** repetition/window inventories, workload controls, outcomes, healthy progress, page
  advice and the inspection pair.
- **History:** each step's inputs, workload and output, store bounds and enough distinct offered
  keys for metadata pressure. Each output must match its own input's control.

Replay source identity includes every product package's source, manifest/build script, workspace
manifest/lockfile, Cargo configuration and the formatter/lint configuration hashed by the server
build script. Linux evidence also includes maintained fixtures, xtask, the local exec-plugin
descriptor and Python type-check configuration. Paths are workspace-relative and independent of
checkout or Cargo target directory.

Pressure errors remain separate from successes. Saved windows omit bodies, so the verifier can check
a recorded 507 error/rejection split but cannot independently establish that a request was rejected
before admission. Internally consistent files also don't establish an honest producer, reconstruct
missing compilers or replay historical responses. They cannot replace a missing run.

For older evidence, use `--source-root /path/to/tested-checkout`. To read original lane-format
records, use `cargo xtask verify DIR --lane LANE`. `--lane` is a retained-format reader, not a run
alias or an alternative to `--expect` for assembled runs. Input contents must match, including
added/missing paths. A different Git HEAD with identical inputs is acceptable. `--run-id` and
`--source-id` check labels, not content or execution success.

Use stationary completed evidence and a trusted stationary source root. Component-relative
descriptor reads reject traversal, symlinks, hard links and nonregular files. Detected
size/timestamp changes fail the check. This is not an atomic snapshot or support for hostile
concurrent writers.

Each selected root has a budget of 4,000 files and 512 MiB of cumulative reads. Individual
JSON/source files are limited to 4 MiB, and the executable to 128 MiB. Phase logs use the remaining
root budget without parsing their contents.

Filesystem calls have no hard wall-clock deadline. Invalid or incomplete evidence exits nonzero
without modifying the directory. `tests/test_evidence.py` supplies offline negative controls in
`ci`.

### Verifier-only completion

Changes confined to the retained-evidence verifier, its offline tests and their documentation do not
require new compiler builds. Run `cargo xtask ci`, including independent corruption regressions,
then run the changed verifier on completed evidence for each affected lane:

```sh
cargo xtask verify /path/to/completed-results --expect history \
  --source-root /path/to/original-producer-checkout
```

Choose the lane that exercises the changed check. The producer checkout must match the retained
source manifest exactly. Keep the existing source checks, saved files and independently observed run
outcome unchanged. A passing check establishes consistency of the old run, not qualification of a
new binary or producer. Evidence-boundary changes still need independent read-only review.

Use the full applicable Linux lane if producer code, workloads, client procedures, source identity
rules or saved formats change. Also use it when matching producer source or suitable completed
evidence is unavailable. Do not edit old evidence or its source manifest to make a new verifier
pass.

### Released-client modes

The fixture builds
[ripgrep 15.2.0](https://github.com/BurntSushi/ripgrep/tree/e89fff89ac9af12e8d4ce9d5fd07beb408ca730f)
with its checked lockfile, checksum-pinned
[sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) and Rust 1.98.0. It owns
`.build/client-fixture` and refuses a preexisting checkout there. `tests/setup-client.sh` downloads
the client and fetches dependencies once before the coordinator starts offline builds. The fixture
has its own Cargo workspace and temporary cache, targets and loopback listeners. It doesn't change
Kuna's Cargo files or install a service.

Trace mode puts a buffering/hash/log proxy between sccache and Kuna. Direct mode removes that proxy
and HTTP instrumentation. Both run uncached clean, population, warm, retained restart and empty
restart in order. Warm and retained restart require 33 eligible hits. Clean executables must have
equal hashes and pass an independent search-output check.

Trace mode also checks:

- Invalid compilation reports E0425 without cache hits or compiled outputs. Rustc may emit dep-info.
- An interrupted upload stays invisible, then permits repair and a later hit.
- Backend absence produces the expected runtime fallback and startup rejection.

Trace, Dufs comparison and reuse share the small compiler-probe procedure in `ClientSuite`.
Successful probe outputs must match a worker-local uncached reference, including dep-info. Each
caller keeps its backend-specific fault schedule.

Direct runs keep the build/output checks without those fault schedules. The `client` suite runs
trace mode, then three matched direct repetitions, each with a fresh cache.

To rerun in the prepared ripgrep checkout, retain `SCCACHE_BINARY` and `KUNA_BINARY`. Give
`KUNA_ARTIFACT_DIR` a new directory. Set `KUNA_SOURCE_MANIFEST` to the original run's absolute
`source-sha256.txt` path when it is not in that directory or its parent:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client --mode direct --repetitions 3
```

### Client reuse qualification

Run the released client with two worker roots and a new artifact directory:

```sh
cargo xtask qualify reuse --output .build/client-reuse
```

`kuna_tooling.client_reuse` uses `ClientSuite` to create independent `a/ripgrep` and `b/ripgrep`
roots under `.build/client-workers`. Targets, client configuration, sockets and statistics are
separate. Both roots get an uncached reference. A populates the shared cache before B attempts
reuse. Each root must retain 33 same-root warm hits. Every cached rlib, metadata and dependency-info
file must match its own worker's uncached artifact. Every executable passes an independent
search-output check. Valid population and warm probe controls precede invalid-source rejection. Full
Cargo artifact inventories are collected only here, where they are compared. Other client, history
and comparison runs retain executable hashes and search-output controls without those inventories.

The selected no-remapping profile records cross-root misses instead of imposing a hit-rate
threshold. sccache 0.18.0 hashes the compilation working directory and relevant Cargo path inputs.
Identical sources in different absolute roots do not establish reusable keys or equal executable
bytes. Do not infer portable Rust keys from general path-normalization settings.

Within the suite's `reuse/` directory, read `reuse/identity.json`, the derived `reuse/summary.json`,
and each worker's `results.json` and `http.jsonl`. Statistics belong to the result records. The
traces retain simultaneous startup probes without copying them into another record. The completion
record is `reuse/completed.json`. Require the passed lane summary, `direct/client-completed.json`,
retained-evidence check and actual command success too. Offline `test_client.py` checks worker
selection and artifact observers. Same-key conflict and publication checks belong to the native
executable tests, not ripgrep builds.

### Whole-build outage qualification gap

Direct sccache has not met the
[five-second additional whole-build outage allowance](DESIGN.md#provisional-operating-contract). A
relay-assisted experiment is not supported-build acceptance. Kuna does not provide a client
companion to make that experiment the ordinary build path.

In sccache 0.18.0, the
[compiler cache lookup](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/compiler.rs#L603-L610)
has a fixed 60-second timeout. The
[WebDAV configuration](https://github.com/mozilla/sccache/blob/v0.18.0/src/config.rs#L452-L463) has
no request-timeout or whole-build budget setting. `SCCACHE_SKIP_CACHE_CHECK` skips the startup
probe, not later remote lookups. `server_startup_timeout_ms` bounds local daemon startup, not the
build. `SCCACHE_IGNORE_SERVER_IO_ERROR` handles selected local-daemon response errors, not remote
cache waits or startup rejection. See the
[released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Configuration.md) and
[command handling](https://github.com/mozilla/sccache/blob/v0.18.0/src/commands.rs#L314-L350).

Qualification still needs direct-client trials for startup absence/stall, runtime absence/stall,
interrupted GET/PUT, overload and lost PUT reply. Include startup, remote attempts, retries, local
compilation and client retirement in each trial's cost against its matched uncached reference. A
renewable per-request timeout or proxy deadline is not a whole-build allowance. Supported client
configuration or an upstream client change remains unresolved. Do not kill and retry an in-flight
compiler against the same outputs, or treat a missing PUT reply as publication failure.

### Build-history experiment

Use `cargo xtask experiment history --output DIR` with a new output directory. It runs the gates and
trace conformance, then `client_history.py` reuses `ClientSuite` to build pinned ripgrep 15.0.0,
15.1.0 and 15.2.0 and revisit the oldest revision. Eight unused compiler-cfg variants separately
force key churn. Old/new inputs are revisited and the newest build repeated to observe warm reuse.

An untimed trace captures offered keys and sizes. Uncached builds supply each input's independent
executable hash and search-output check. Direct runs repeat the sequence twice at 1 GiB and 16 MiB,
reversing quota order in the second repetition. The server keeps its default 256 entries.

`history.json` records first-seen/reused keys, requested resident keys, namespace losses, retained
bytes, hits, write failures and build time. Store observations come from files, outside timing. They
read bodies and warm pages between steps. Offered keys include unsuccessful probes. Metadata counts
include the startup probe. Before/after namespace losses don't count every eviction during a build.
Synthetic churn doesn't estimate ordinary team activity.

Each build must match its own uncached control. Envelope validity alone doesn't establish a correct
compiler result. `history/history-completed.json` appears after all controls and runs pass. The
experiment separates retention loss from failed writes for that history, without estimating
arbitrary fresh-worker hit rates or production latency tails.

### Benchmark workloads and outcomes

`kuna_tooling.benchmark` submits closed-loop batches with at most one request per worker. The next
batch waits for all of the previous one, so a slow request also lowers the offered rate. Each key
has an independent expected value. The sequence repeats three times in fresh stores.
`KUNA_BENCH_REPETITIONS` accepts values from 1 through 5.

- **Transfer:** PUT/GET of 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8.
- **Hot set:** 128 operations over 16 keys, with repeated PUT/GET.
- **Cold-page advice:** GET after syncing owned files and requesting `POSIX_FADV_DONTNEED`.
- **Pressure:** 64 KiB objects beyond the 16 MiB quota and metadata capacity.
- **Inspection pair:** matched empty-store pressure in fresh servers, with and without inspection
  after every PUT.

Transfer windows share a store within a repetition. First offered doesn't necessarily mean newly
stored. Results retain cardinality, size distribution, unique payload bytes and offered reuse/
replacement counts.

A successful PUT returns HTTP 201. A successful GET returns HTTP 200 with the expected length and
digest. GET 404 misses and explicit rejections stay separate from successes. Errors and timeouts
have their own latency groups. Empty groups report null percentiles.

Every offered operation in a healthy window must succeed. Report offered, admitted and successful
work separately. Quick rejection isn't successful throughput.

Confirmed admission is a lower bound. Success establishes admission, explicit rejection establishes
rejection, and other responses can leave it unknown. A 507 can also be a later storage failure. Only
the exact `upload rejected` body establishes pre-admission rejection. Classify from responses, not
server counters. Offline `tests/test_benchmark.py` checks the status inventory, lengths, wrong
same-length bodies, swapped keys, streaming, hashing and outcome accounting in `ci`.

### Backend comparison

<a id="early-competitive-comparison"></a>

These fixtures compare successful service, latency under pressure, retention, recovery and resource
costs. Use the results to identify bottlenecks and assess changes against the declared workload and
resource budgets.

Run the baseline lane before selecting numerical objectives or opening candidate comparison results.
Like the other Linux lanes, it runs CI, native checks and exact-binary replay, then prepares the
pinned ripgrep checkout, compiler, dependencies and released sccache:

```sh
cargo xtask experiment comparison-baseline --output .build/comparison-baseline
```

For the matched candidate run, use a fresh owned checkout and artifact directory, replacing
`comparison-baseline` with `comparison-all`. Setup downloads tools locally, builds Redis with the
host C compiler and `make`, and never installs a service. The comparison requires local ext4
storage. Its temporary stores live in the prepared checkout, not `/tmp`, which can be tmpfs. Only
the sccache socket uses a short temporary runtime path to stay within Linux's Unix-socket name
limit. All listeners bind loopback. Dufs and Redis use generated temporary credentials that are
excluded from retained configuration and traces.

`kuna_tooling.comparison` reuses `ClientSuite`, the transfer observer and independent compiler
output controls. Its fixed references are released Dufs 0.47.0, Redis 8.10.2 with `maxmemory 64mb`,
`allkeys-lru`, the libc allocator and persistence disabled, worker-local sccache with a 1-GiB
budget, and no cache. The setup script pins archive digests and retains executable digests and
binaries. Stock nginx DAV is not this client's substitute: it lacks PROPFIND. A DAV extension would
need its own qualification. Rclone remains historical evidence, not a current matched result.

Before direct timing, the Dufs trace checks Basic authentication, probe/fanout paths, collection
requests, complete GET values against observed uploads, 33 warm compiler hits, restart, invalid
source and one-probe runtime fallback/startup absence. Separate interrupted uploads and stored-byte
corruption expose the baseline's integrity contract. These are not a whole-build outage bound.

The direct comparison uses two allowed CPUs and three repetitions, reversing backend build order in
the second repetition. Each repetition shares a single worker/target path across the uncached
control and population/warm builds. Every cached executable must match its own uncached hash and
search-output check. Redis configuration paths with whitespace, quotes, escapes and Unicode are
checked against the running server before timing. There is no trace proxy in direct timing.

HTTP exploration includes:

- 1,024 and 16,384 resident 4-KiB objects, with explicit Kuna entry capacity and a 1-GiB logical
  budget. These are exploratory counts, not a supported team-capacity claim.
- GET/PUT of 4 KiB, 1 MiB and 8 MiB at concurrency 1/8, plus owned-file DONTNEED advice. All offered
  healthy transfer operations must succeed with complete expected GET values.
- A 240-object, 64-KiB initial set followed by 128 new PUTs interleaved with 128 GETs in batches of
  eight. Kuna has a 16-MiB logical budget and 512 entry slots, so bytes rather than tiny metadata
  capacity cause pressure. Post-window GETs measure retention independently of server counters.
- Populated process RSS/high-water memory, server/client CPU, store bodies and allocated blocks, and
  killed-process restart time. Restart includes process stop/start and a verified retained GET, not
  cold pages. Scale/recovery observations allow 3,000 readiness polls, about 30 seconds plus I/O
  waits. This observer bound does not change the server deadline or a selected performance target.
  Completed windows are retained even if restart fails.

Dufs has no integrated quota or eviction. Its churn run can grow beyond 16 MiB and retain more data.
Do not call that equal-budget efficiency or silently supply a free cleanup process. Redis's memory
budget is not a file-cache disk budget, and its selected no-persistence profile loses data on
restart. Dufs serves files without Kuna's verification-before-200 pass. These differences stay with
any timing comparison. Future deployed costs include all required proxy and cleanup processes.

Under `comparison/`, read `identity.json`, `dufs-qualification/qualification.json`,
`build-N/*/results.json`, `dufs/repeat-N/resident-COUNT.json`, `dufs/repeat-N/churn.json` and the
corresponding Kuna paths. HTTP windows keep success, miss, rejection, error and timeout latency
separate. The completion record is `comparison/comparison-completed.json`, with the selected phase
and repetition count. Require command success as well as completion and a passed lane summary.
Passing the lane establishes completed measurements and value checks, not a comparative win. No
overall resource or speed advantage over existing backends has been demonstrated. The
retained-evidence verifier checks comparison completion and source/binary identity, but not these
measurement records. It reports `completion_and_identity_only` for that suite.

Fix the workload, resource budgets, numerical objectives and regression limits from baseline
observations before candidate judgment. Choose criteria for successful work, read/write tail
latency, useful retention, recovery and resource use. RSS excludes page cache and the client. The
identity records cgroup and mount conditions, not a per-server RAM cap. Closed-loop
Python/hash/thread overhead, only two allowed CPUs and short windows limit throughput and tail
interpretation. Neither HTTP hits nor a same-root compiler hit count establishes fresh-worker reuse
or seconds saved. Revisit material workload changes before reusing a scorecard.

The initial adoption target is first verified compiler reuse within five minutes on a prepared
machine. Start the clock before server download/configuration and client wiring. Include population,
then require a clean rebuild hit and independently correct output. Record existing
compiler/dependency provisioning and authorization waits separately. This source-built loopback
experiment does not time or qualify the exact installed first-run journey.

### Reading measurements

Client build timing includes Cargo/compiler work after sccache starts. It excludes target removal,
output checks, stats settlement and shutdown.

Transfer timing includes connection setup, HTTP, streaming, client hashing/validation and Python
threads. Payload/digest preparation and GET population happen before timing. Record preparation time
and retained bytes separately. The inspection pair measures extra client work and HTTP round trips,
not just serialization.

Resources include process CPU, RSS and lifetime high-water memory. Reaped compiler-child CPU is
separate from sccache CPU. Command/sccache process trees are sampled every 50 ms, even in direct
mode. Summed RSS can double-count shared pages, and sampling misses short peaks. `/proc` CPU uses
clock ticks, which can distort short windows. Client CPU and worker occupancy help interpret load,
but neither alone identifies a server bottleneck. Per-object traces exist only in trace mode.

Rust allocation deltas exclude libc, stacks, kernel buffers and page cache. Populated GETs are
likely warm. `DONTNEED` requests eviction without verifying it. There is no global page flush, and
restarting a server doesn't make pages cold. Short samples aren't production-tail measurements.

Keep configuration/executable digests with source identity and observations of CPU
affinity/governor, mounts, cache conditions, build jobs and target freshness. Compare repeated
matched workloads. Use direct mode for timing and trace mode for protocol/fault checks, accounting
for observation cost. Otherwise the client or proxy can become the bottleneck being measured.
Current loopback results apply to those conditions. The remote deployment needs its own run.

## Exact-artifact checks

Given an existing binary, test it directly:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record its SHA-256, source identity, compiler, OS and result. The Linux lane retains one executable
for native, client and benchmark checks. Installed artifacts need a separately authorized disposable
environment and must use that package rather than rebuild it during installation.

## Unqualified boundaries

The current implementation has no protected remote deployment or service installer. TLS, method
authorization, Unix-socket/storage permissions, protected inspection/readiness and the assembled
installed journey remain to be tested. Private-write coordination/settlement is implemented and
shared by serving and simulation. Owned setup/publication/read/eviction lifecycles, namespace
fences, real worker delivery/failure and shutdown remain ahead of the synchronous adapter. Direct
sccache has not met the unchanged five-second additional whole-build outage allowance.

The native adapter tests inject enumeration, initial-envelope and private-unlink faults. They
haven't been induced by the kernel in the ordinary executable. Failed eviction unlink and
post-verification transmission EOF do have executable fixtures. Power loss, network filesystems,
hostile local writers, general WebDAV clients, multihost/WAN effects and arbitrary fresh-worker
reuse remain outside the current evidence. The two-worker profile does not normalize Rust cache keys
or establish reuse at different compiler-visible paths. Report the relevant limits with a result. A
required lane that hasn't run is still incomplete.
