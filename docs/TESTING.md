# Testing Kuna

For a normal change, run this from the repository root:

```sh
cargo xtask ci
```

Need a different boundary? Use the [completion lanes](#ordinary-completion-and-targeted-lanes). For
a late completion, start with the [cancellation replay](#replay-debug-control-and-snapshots). For
client behavior and costs, use the [Linux lane](#linux-client-and-benchmark-qualification).

A correct body is not enough: a cache must also retain ownership of open files and charged storage.
Tests therefore check values and resources independently of candidate counters. Choose the smallest
boundary that can expose the defect. Coverage and speed alone do not establish correctness.

## Choose the smallest proof owner

| Boundary        | Owner                                                                                        | Establishes / limit                                                                                             |
| --------------- | -------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| Inline unit     | `unit_` tests beside implementation                                                          | Parsing, arithmetic, capacity/generation edges and encoding, not filesystems or clients                         |
| Simulation      | [simulation.rs](../crates/kuna-server/src/simulation.rs), `sim_` tests                       | Real Core with modeled I/O, not kernel, HTTP-client or power-loss qualification                                 |
| Native adapter  | [native_tests.rs](../crates/kuna-server/src/server/native_tests.rs), ignored `native_` tests | Real files/resources and injected syscall outcomes, not faults in the ordinary executable or HTTP qualification |
| Native E2E      | `tests/test_server.py`                                                                       | Exact executable, socket and owned storage, not remote access or every filesystem fault                         |
| Released client | `tests/client.py`                                                                            | Compilation, cache use, fallback and independent output, not arbitrary workers or general cache soundness       |
| Benchmark       | `tests/benchmark.py`                                                                         | Matched workloads and costs, not correctness by speed or a general operational advantage                        |

Units stay inline with their package owner. Core is an unpublished library, not a public testing
SDK. The application remains a binary package. `cargo test --locked -p kuna-core` runs
policy/observation tests without compiling the server. `cargo tree --locked -p kuna-core` shows its
serialization-only dependency direction.

Core identity tests check distinct Rust types and stale rejection after entry/upload/reader reuse.
Core inspection tests own page/transfer bounds and full-state nonmutation. Application capture tests
own the literal JSON schema, including identity encodings, redaction and the fixed HTTP budget. The
generic diagnostic encoder owns every caller-buffer boundary. These tests exercise maintained
records, not an HTTP-specific schema copy.

## Guarantee map

### Policy and modeled lifecycles

| Guarantee                                                                           | Independent proof                                                                                                                                     |
| ----------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Separate metadata/upload/byte limits, generation retirement and identity exhaustion | `kuna-core/src/lib.rs`: capacities 1, 2 and 4, byte edges and all three pool-generation limits. Failed admission cannot partially claim records.      |
| Selected paths/framing only                                                         | `protocol.rs`: probe/prefix/fanout profile and negative path/header tables, including count/length bounds                                             |
| No partial JSON success                                                             | `diagnostic.rs`: every buffer capacity below/at/above literal expected JSON                                                                           |
| Response declarations and framing                                                   | `server/response.rs`: finite status/body inventory and literal buffered/streamed wire forms at every output capacity                                  |
| Admission failure classification                                                    | `server.rs`: finite Core-failure inventory distinguishes expected HTTP rejections from unchanged propagated invariant failures                        |
| Cancellation retains storage; stale completion cannot modify reuse                  | Debugging history, authoritative record comparisons, Core equality around inspection and reviewed semantic snapshot                                   |
| Whole values and ownership across interleaving                                      | Real Core with one semantic model, 32 seeds × 1,000 events, repeated exactly. All 13 operation classes and six consequential conditions must execute. |
| Replacement preserves old readers and charges                                       | Simulation table from zero bytes through the object limit: old pinned digest, new lookup and independent charges                                      |
| Restart yields a whole old/new value, never private partial bytes                   | Five publication crash boundaries against an independently modeled namespace                                                                          |

### Native storage and diagnostics

- **Startup configuration:** Core tests compare calculated pool bytes with actual slice payloads.
  `configuration.rs` tests defaults, legacy/named arguments, exact budget boundaries and invalid
  values without allocating large pools. Native tests exercise independent entry/byte limits, 300
  retained objects under a raised 512-entry limit, restart, and rejected settings preserving storage
  before recovery or binding. Inspection keeps schema version 1 and fixed page bounds.
- **Publication/restart/corruption:** replacement, killed-process restart, interrupted upload,
  pressure, failed eviction unlink and EOF after verified headers. Check external bodies/files and
  charges.
- **Startup safety:** independently encoded `KUNA0001` fixture, private-file removal, exclusive-lock
  rejection and preservation of unknown/unowned data. Inline literal envelope tests and canonical
  private-name round trips/rejection tables.
- **Storage failure ownership:** inject enumeration errors before directory claim and during
  recovery, initial-envelope failure at 0/7 written bytes and failed private unlink. Observe real
  files, retained charges, rejected admission and healthy retry.
- **Error-response pins:** cover missing files, bad envelopes including unrepresentable body
  lengths, metadata mismatch and corruption. Replace while the response owns its pin, then close and
  check charges and new file bytes.
- **Collection discovery:** the existing native E2E collection request parses XML independently and
  checks its namespace, target, properties and status. Core captures before and after discovery also
  check that PROPFIND and rejected MKCOL leave metadata unchanged. Encoder units own capacity
  rejection, not a second XML schema or whitespace snapshot.
- **Bounded/redacted diagnostics:** repeated PUT/GET/inspection compares allocations and excludes
  payload/key/path/credential markers. Core tests check nonmutation.

### Client checks and observer controls

The Linux fixture requires 33 warm/restarted hits, equal executable hashes, independent search
output, invalid-Rust rejection and interrupted-upload invisibility. Hits must not bypass compilation
validation.

Keep fixed ordering/crash schedules when random exploration cannot reliably reach a boundary. Prefer
properties over single-operation examples when they cover the same defect. Never copy Core
pools/counters/eviction algorithms into the model or regenerate snapshots just to make code pass.
[Sharing facts](../STYLE.md#share-facts-not-expected-results) distinguishes declared fixture inputs
from independent expected results.

Challenge important observers with known wrong outcomes, such as a same-length wrong body. The
candidate must not generate its own expected value. Do not add a general mutation framework or
numerical test quota. Use compiler, Clippy and bounded-serialization checks for mechanical
properties.

## Simulation contract

The simulator owns scheduling, RNG, modeled private I/O and the complete namespace. The oracle
stores complete values by key and pins by version, not a second metadata free list, generation
algorithm or eviction policy. The runner exercises the real Core.

After every event, independent checks derive:

- One upload owner per private entry and at most one live value per key.
- A bijection between model pins and active Core readers, including generation/stable entry
  identity.
- Full reservations and live/retired/garbage charges, independently of production counters.
- The configured resource inequality and expected lookup/pinned values.

The scheduler separates issued writes from completions. It delivers partial/duplicate outcomes,
cancels pending I/O, delivers stale completions after reuse, fails writes/renames, holds readers
through replacement/eviction and restarts from the modeled complete namespace.

| Workload choice                                       | Purpose                                              |
| ----------------------------------------------------- | ---------------------------------------------------- |
| Two specified initial complete values                 | Read/eviction exploration independent of new uploads |
| Fault-heavy prefixes alternating with healthy windows | Safety under faults and observed progress afterward  |
| Two hot keys and longer-held reads                    | Deliberate overlap                                   |
| Four-entry pool                                       | Metadata pressure                                    |
| Separate byte properties                              | Reservation pressure                                 |

All six consequential conditions must execute:

1. Cancellation with pending I/O.
2. Stale completion after reuse.
3. Failed publication.
4. Replacement with a pinned reader.
5. Metadata exhaustion.
6. Failed write after a partial write.

Every semantic counter must be nonzero across the fixed seeds. Operation coverage alone is
insufficient. Healthy-window publications are counted separately from total publications. The seeded
test requires healthy progress and checks a fault-only interval containing actual publications:
those must not advance the healthy count. This internal observation does not change replay JSON.
Negative controls also require the actual oracle to reject a same-length wrong value and an active
reader without a model pin.

Preserve scheduler version 3's named-operation choice order, coverage bits and RNG draw order when
refactoring. Healthy progress assumes I/O completes, cleanup retries continue, readers eventually
release and enabled operations are selected. Permanent faults/pins can prevent admission.

These are bounded safety and observed-progress schedules, not exhaustive state-space or universal
liveness proofs. Filesystem behavior is modeled. The OS adapter must preserve rename/metadata,
reader and cleanup ownership. Keep that environment separate from the expected-value/resource
oracle.

## Ordinary completion and targeted lanes

### Setup and commands

On a fresh checkout:

```sh
cargo fetch --locked
cargo xtask setup
```

Use the exact compiler in `rust-toolchain.toml` and one workspace lockfile. Root profiles/lints are
shared. The released-client fixture has its own compiler/lockfile.
[STYLE](../STYLE.md#use-the-canonical-formatter) owns formatter pins and selection.

Setup explicitly provisions tools/dependencies and checks identities without changing the default
toolchain, shell or hooks. The xtask launcher and checks use locked offline resolution. Missing
tools fail with a setup instruction. The checksum-pinned exec archive uses `xtask/dprint-exec.json`,
a local descriptor without remote references, so an empty dprint cache cannot download plugins
during checks.

| Change                                                  | Required lane                            |
| ------------------------------------------------------- | ---------------------------------------- |
| Normal completion                                       | `cargo xtask ci`                         |
| Cross-cutting runtime                                   | `ci` plus `cargo xtask native`           |
| Client boundary                                         | Also run the Linux released-client lane  |
| Recovery, publication, access or hostile-input handling | Also obtain independent read-only review |

During iteration, choose the focused owner. These already run in `ci`, so do not repeat them all
immediately before it:

```sh
cargo xtask fmt-check
cargo xtask docs-check
cargo xtask unit
cargo xtask sim
```

`unit` and `sim` use distinct filters. Check that a focused filter actually ran tests.
`cargo test --workspace` runs units/simulation/tooling once, ignoring the socket/filesystem adapter
tests that `native` explicitly runs in an optimized Rust test binary.

### What each lane proves

- **`ci`:** formatting, strict workspace/all-target Clippy, shared-interface docs, warning-denying
  private-item rustdoc, units, Linux runner/benchmark observer regressions, bounded simulation and
  release compilation. No sockets, downloads, service installation, client backend or benchmark
  execution.
- **`docs-check`:** explicit shared Rust declarations and private-item rustdoc. Presence/links are
  not truthful prose. [STYLE](../STYLE.md#documentation-and-checks) owns that contract.
- **`native`:** optimized binary, real sockets/filesystems, ignored adapter schedules and two proxy
  tests for partial transfer/credential redaction. Only new owned temporary storage and loopback
  listeners.

The CI workflow uses these commands, but a workflow file is not an executed hosted result. Review
cannot replace an unrun native path. The existing client fixture remains the sole client harness.

### Artifacts and injected faults

Cargo's artifact message selects `kuna` from `kuna-server`, including custom target directories.
`.build/binary-path` carries that identity to the Linux runner. Direct Python launches use
`KUNA_BINARY` or that file, never a guessed `target/release` path.

Replay source identity covers every product package's source, manifest and build script, plus the
workspace manifest, lockfile, Cargo configuration and pinned tool configuration. Linux evidence also
covers maintained fixtures and xtask, including the local exec-plugin descriptor. Workspace-relative
paths make identity independent of checkout location and Cargo target directory.

Native adapter tests inject directory-iteration, initial-envelope-write and private-unlink failures
under `cfg(test)`. Thread-local guards scope faults to one test using the real adapter/server, not a
replacement backend. The ordinary executable has no fault controls. Injected outcomes do not prove
the kernel produced those errors in the application binary.

## Replay, debug control and snapshots

### Stop a cancellation history

Stop the fixed history before and after a cancelled upload's slot is reused:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

| Stop at                | What to observe                                                    |
| ---------------------- | ------------------------------------------------------------------ |
| `reservation_released` | Reservation released, but 58 garbage bytes remain charged          |
| `slot_reused`          | Reused slot has a new upload generation                            |
| `stale_rejected`       | Old completion cannot advance the new upload                       |
| `complete`             | Zero reservation, 68 stored bytes, one rejected stale notification |

Cancellation releases a reservation, not storage awaiting cleanup. Slot reuse gives old completions
no permission to change the new upload.

### Preserve a replay

The random scheduler separately stops at the requested prefix. N+1 advances one event beyond N.
Results bind source SHA-256, compiler, target, configuration, initial-state identity, scheduler
version, seed and prefix. Version 3 uses source-owned SplitMix64 and an FNV semantic signature.

Failures emit the bookmark and exit nonzero. Invalid arguments or output failure can prevent a
complete capture. **Preserve stdout and stderr, not only the seed.** For deeper optional
exploration:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

| CLI rule       | Bound                                                                |
| -------------- | -------------------------------------------------------------------- |
| Defaults       | `--seed 1 --events 1000 --debug-stage complete`                      |
| Flag order     | Any                                                                  |
| Rejected input | Repeated/unknown flags, missing values, more than one million events |

There is no unbounded shared-host fuzzing, simulator-state restore or live process rollback.
`crates/kuna-server/src/snapshots/cancel_reuse.json` is the reviewed
cancellation/reuse/stale-completion expectation. It has no automatic update command. Explain changes
by the invariant, not private layout or an implementation that disagrees with the oracle.

## Linux client and benchmark qualification

### Run and read the result

Use a fresh owned Linux x86-64 checkout with rustup, a C linker, Python 3.10+, Git, curl, tar, unzip
and SHA-256 tools. From the Kuna root, choose a new or empty artifact directory:

```sh
KUNA_ARTIFACT_DIR="$PWD/.build/linux-results" bash tests/linux.sh
```

Every lane provisions pinned tools, runs `ci`/`native` and checks exact-binary replay twice:

| Argument to `tests/linux.sh` | Released client       | Benchmark |
| ---------------------------- | --------------------- | --------- |
| Omitted / `all`              | Yes                   | Yes       |
| `client`                     | Yes                   | No        |
| `bench`                      | No                    | Yes       |
| `history`                    | Trace + build history | No        |
| `fast`                       | No                    | No        |

For faster feedback use `bash tests/linux.sh fast` with the same artifact-directory setup. That lane
does not establish client or benchmark qualification.

| Evidence                                | Read for                                                                                   |
| --------------------------------------- | ------------------------------------------------------------------------------------------ |
| `summary.json`                          | Lane, source-manifest/binary digests, phase status, elapsed seconds and log paths          |
| Phase logs                              | Failure detail. Progress also appears on stdout. Replay captures are separate from stderr. |
| `client-completed.json`                 | All trace/fault checks passed                                                              |
| `direct/repeat-N/client-completed.json` | That direct repetition passed                                                              |
| `benchmark-completed.json`              | All benchmark repetitions/windows passed                                                   |
| `history/history-completed.json`        | All build-history controls and matched runs passed                                         |
| `KUNA_RUN_ID`, `KUNA_SOURCE_ID`         | Optional caller labels, recorded without verification                                      |

**Completion requires a `passed` summary, successful command exit and the selected client/benchmark
completion checks.** A killed runner can leave `running` evidence. The directory retains the tested
executable, identities and results. `tests/test_linux.py` uses fake commands in CI, not Linux or
application qualification.

### Verify retained evidence

Check a completed lane's directory against the tested source contents:

```sh
python3 tests/verify_evidence.py /path/to/linux-results --lane all
```

The required `--lane` prevents a smaller lane from satisfying a larger request. The verifier is
read-only. It never executes the retained binary, invokes the queue, downloads tools or reruns a
client. Exit zero means the retained evidence is internally consistent with the selected source. It
does **not** establish successful queue or command exit. Verify that outcome separately. JSON output
states `evidence: consistent` and `queue_outcome: not_verified`.

The verifier checks:

- The exact selected phase inventory, passed phase records and regular phase-log files.
- The complete source-path inventory and actual SHA-256 of each local input, not Git HEAD equality.
- The retained executable against both recorded digests, and equal successful bounded replays.
  Replay checks require the supported bookmark/result schemas, the selected product-source identity,
  matching event prefixes and the reviewed fixed-history semantic expectation.
- Selected client completion markers, measurement identities/configuration digests, uncached output
  controls, warm hits, invalid compilation and recorded interruption/repair/fallback controls.
- Benchmark repetition/window inventories, workload controls, outcome accounting, healthy progress,
  page advice and the matched inspection pair.
- History completion, uncached controls, matched step inputs/workloads/outputs, recorded store
  bounds and enough distinct offered keys to exercise metadata pressure. Each output must match its
  own input's control, not merely one of the retained control hashes.

These are consistency checks on saved observations, not authentication or a second client harness.
The verifier cannot reconstruct unretained compiler executables, replay historical HTTP responses,
prove the producer was honest or turn a missing platform lane into qualification. Pressure-window
errors remain distinct from successful operations and do not invalidate healthy progress by
themselves. Saved windows omit response bodies, so a 507 error/rejection split can be checked only
for consistency, not independent rejection proof.

`--source-root /path/to/tested-checkout` selects a different trusted source checkout. Use this for
older evidence after local code changes. Added, missing or changed qualification inputs are errors.
A different Git HEAD with identical input contents is acceptable. `--run-id` and `--source-id` can
check expected caller labels, but those labels do not supply content or execution proof.

Use stationary, completed evidence and a trusted stationary source checkout. Paths are relative to
these selected roots. Reads reject traversal, symlinks, hard links and nonregular files using
component-relative descriptors. Detected size/timestamp changes fail verification, but this is not
an atomic snapshot or support for hostile concurrent writers. Each root has a 4,000-file and 512-MiB
cumulative read budget. JSON and source files are limited to 4 MiB each, the executable to 128 MiB,
and phase logs to the remaining budget without parsing their contents. Filesystem calls have no hard
wall-clock deadline. Malformed, missing, mismatched or incomplete evidence exits nonzero without
changing the directory. `tests/test_evidence.py` supplies offline negative controls in
`cargo xtask ci`.

### Released-client modes

| Component       | Identity / isolation                                                                                                                        |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| Source          | ripgrep 15.2.0, `e89fff89ac9af12e8d4ce9d5fd07beb408ca730f`, checked lockfile                                                                |
| Checkout        | Disposable `.build/client-fixture`; preexisting path refused                                                                                |
| Client/compiler | Checksum-pinned sccache 0.18.0 and Rust 1.98.0                                                                                              |
| Setup           | `tests/setup-client.sh` downloads the client and fetches dependencies before offline builds                                                 |
| Isolation       | Own Cargo workspace, no changes to Kuna's Cargo files, no host package/service installation, temporary loopback listeners and owned storage |

```text
Trace:   sccache ──> buffering/hash/log proxy ──> Kuna
Direct:  sccache ──────────────────────────────> Kuna
```

| Mode                  | Checks                                                                                       | Extra HTTP-path cost                 |
| --------------------- | -------------------------------------------------------------------------------------------- | ------------------------------------ |
| Trace/fault (default) | Five build phases plus invalid compilation, interruption/repair and outage checks            | Proxy buffering, hashing and logging |
| Direct                | Same build phases, hit expectations, executable hashes and search output; no fault schedules | No proxy or HTTP instrumentation     |

The build phases are uncached clean, population, warm, retained restart and empty restart. Warm and
retained restart require 33 compiler hits. Clean-build executables must have equal hashes and
independent search output. Trace conformance also requires:

- Invalid compilation with E0425 and no output artifact.
- Interrupted-upload invisibility, repair and a subsequent hit.
- Runtime fallback and rejected startup against an unavailable backend.

By default, `setup-client.sh` runs trace conformance, then three matched direct repetitions under
`direct/`, each with a fresh owned cache. Direct mode does not replace trace conformance.

To rerun inside the prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` set. Point
`KUNA_ARTIFACT_DIR` to a new child of the Linux evidence directory, with `source-sha256.txt` in its
parent. Replace the Kuna checkout path below:

```sh
python3 /path/to/kuna/tests/client.py --mode direct --repetitions 3
```

### Build-history experiment

Run `bash tests/linux.sh history` with a new `KUNA_ARTIFACT_DIR` as above. It runs the ordinary
gates and trace conformance, then reuses `ClientSuite` through `tests/client_history.py`:

- Build pinned ripgrep 15.0.0, 15.1.0 and 15.2.0, then revisit the oldest revision.
- Separately force key churn with eight unused compiler-cfg variants. This is synthetic pressure,
  not an estimate of normal team activity.
- Revisit old/new inputs and repeat the newest build to observe whether warm hits return.

An untimed trace records offered keys and upload sizes. Uncached builds supply independent
executable hashes and search-output checks. Direct runs repeat the same sequence twice at 1 GiB and
16 MiB quotas, reversing quota order on the second repetition. Product defaults, including 256
metadata entries, remain unchanged.

Each run's `history.json` records first-seen/reused keys, resident keys requested, namespace losses,
retained bytes, client hits/write failures and build time. Per-step store files record external file
observations, not candidate counters. Offered keys include unsuccessful client probes, so they are
not counts of stored objects. Metadata counts include the stored startup probe. Namespace losses are
before/after differences, not every eviction within a build. Envelope checks alone do not establish
correct compiler output: each build must also match its uncached control. File scans happen outside
timing but read the bodies, warming uncontrolled filesystem caches between builds.

The top-level `history/history-completed.json` appears only after all controls and matched runs
pass. Use the observations to distinguish retention loss from failed writes, not to infer production
tails or arbitrary fresh-worker reuse.

### Benchmark workloads and outcomes

`tests/benchmark.py` uses bounded, closed-loop worker batches, not an offered-rate capacity test.
Each key has its own expected value. The matched scenario sequence repeats three times with fresh
owned stores. `KUNA_BENCH_REPETITIONS` accepts 1–5.

| Window           | Workload                                                                                         |
| ---------------- | ------------------------------------------------------------------------------------------------ |
| Transfer         | 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8, for PUT and GET                           |
| Hot set          | 128 operations over 16 keys, for repeated PUTs and GETs                                          |
| Cold-page advice | GET after syncing owned files and requesting `POSIX_FADV_DONTNEED`                               |
| Pressure         | 64 KiB objects exceeding the server's 16 MiB quota and metadata capacity                         |
| Inspection pair  | Same empty-store pressure workload in two fresh servers, with/without inspection after every PUT |

Transfer windows within a repetition share a store: first offered does not mean newly stored.
Results record cardinality, size distribution, unique payload bytes and offered reuse/replacement
counts.

| Outcome             | Rule                                                 |
| ------------------- | ---------------------------------------------------- |
| Successful PUT      | HTTP 201                                             |
| Successful GET      | HTTP 200, exact length and expected digest           |
| Miss                | GET 404, separate from success                       |
| Rejection           | Explicit rejection, not successful service           |
| Error / timeout     | Separate latency groups, never successful throughput |
| Empty latency group | Null percentiles                                     |
| Healthy window      | Every offered operation must succeed                 |

Each method reports offered work, verified successes and outcome-specific latency. Admission is a
**confirmed lower bound**: successes prove admission, explicit rejection proves rejection, other
outcomes remain unknown. HTTP 507 also covers later storage failures. Only the exact
`upload rejected` body proves pre-admission rejection. Candidate counters do not supply these
expectations.

Socket-free `tests/test_benchmark.py` checks the response policy directly with a finite status
inventory, bounded length variations and a wrong same-length digest. `response_outcome` cannot
return GET success before validating both length and value. Workload tests retain per-key
swapped-value controls, streaming/hash checks and outcome accounting. They run in `ci`, not a second
harness. Status-and-length-only runs do not establish correct-value qualification.

### What measurements include

| Timing          | Included / excluded                                                                                                     |
| --------------- | ----------------------------------------------------------------------------------------------------------------------- |
| Client build    | Cargo/compiler work after sccache startup. Excludes target removal, executable checks, stats settlement and shutdown.   |
| Transfer        | Connection setup, HTTP, response streaming, client-side SHA-256, response validation and Python threading               |
| Preparation     | Payloads, expected digests and GET population before timing. Record preparation time and retained payload/digest bytes. |
| Inspection pair | Extra client work and HTTP round trips, not just serialization                                                          |

| Observation             | Scope                                                                                                                        |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| Server/client resources | CPU, RSS and process-lifetime high-water memory. Reaped compiler-child CPU is separate from sccache CPU.                     |
| Client process tree     | 50 ms samples of command/sccache trees: peak summed RSS and process count. Sampling adds cost even in direct mode.           |
| Saturation              | Client CPU cores used and benchmark worker occupancy. Neither alone identifies a server bottleneck.                          |
| Trace workload          | Object sizes, cardinality, repeated PUTs and GET misses, independent of server counters. No per-object trace in direct mode. |
| Allocations             | Compare captures before/after each allocation window. Rust counters exclude libc, stacks, kernel buffers and page cache.     |

Interpretation limits:

- Process-tree RSS can count shared pages twice, and sampling can miss short peaks.
- `/proc` CPU is quantized to clock ticks. Short windows can report zero or distorted ratios.
- Low throughput alone does not identify a server bottleneck. Short samples are not production-tail
  estimates.

Populated GET windows are likely warm. `DONTNEED` is cold-page advice, not verified eviction. There
is no global flush, and restart does not establish cold filesystem pages.

Both fixtures bind configuration/executable digests to the runner's source manifest, covering every
product package. They record CPU affinity/governor, mounts, page-cache limits and explicit build job
counts/fresh-target state. These observations qualify direct loopback, not future deployed
boundaries.

## Measurement discipline

Before comparing results:

- Separate direct timing from trace/fault conformance. Match workloads and repeat runs.
- Separate offered, admitted and successful work and their outcomes. Fast rejection is not useful
  throughput.
- Keep source/artifact/configuration and host/cache conditions with the results. Observe client
  CPU/memory and saturation alongside server, worker and proxy costs, not just the candidate
  process.

## Exact-artifact checks

Already have a binary? Test it rather than rebuilding a different artifact:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record SHA-256, source identity, compiler, OS and result. The Linux lane retains one exact binary
for native, client and benchmark observations. This is protocol qualification, not installation or
release evidence. Installed artifacts need a separately authorized disposable service/artifact lane.
No service installer or published release exists.

## Unqualified boundaries

- **Remote access:** TLS, method authorization, Unix-socket permissions and protected inspection.
- **Coordinator/workers:** asynchronous outcome application, worker failure and shutdown. A blocked
  syscall can stall the current synchronous adapter.
- **Kernel-induced faults in the ordinary executable:** enumeration, private-unlink and
  initial-envelope failures. Native adapter tests cover injected outcomes/real ownership in the Rust
  test binary. Failed eviction unlink and post-verification transmission EOF do have
  exact-executable fixtures.
- **Storage/client scope:** power loss, network filesystems, hostile local writers and general
  WebDAV clients.
- **Deployment scope:** multihost networking, WAN effects, packaged releases and arbitrary
  fresh-worker hit rates.

Keep these limits attached to claims. Missing required evidence means incomplete, not probably fine.
