# Guarantees and test boundaries

Choose the smallest test boundary that can expose the defect. Each test family needs a clear
guarantee and an independent observation that would fail if it broke. Generated histories explore
combinations. Fixed fault schedules reach transitions that random exploration can miss. Test count
and code coverage alone do not establish correctness.

## Choose the smallest proof owner

| Boundary               | Location                                                | Purpose                                                                | Must not claim                                          |
| ---------------------- | ------------------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------- |
| Inline unit            | `unit_` tests beside implementation                     | Parsing, arithmetic, capacity/generation edges, encoding               | Filesystem or client correctness                        |
| Simulation integration | `src/simulation.rs`, `sim_` tests                       | Real core with modeled I/O and independent values/resources            | Kernel, HTTP client or power-loss qualification         |
| Native adapter         | Ignored `native_` tests in `src/server/native_tests.rs` | Real files, resource lifetimes and injected syscall outcomes           | HTTP behavior or faults in an uninstrumented artifact   |
| Native E2E             | `research/executable-design/test_server.py`             | Exact executable, socket and owned temporary filesystem                | Remote access or every filesystem fault                 |
| Released-client E2E    | `native_experiment.py`, reusing `cache-client/run.py`   | Startup, compilation, population/hits, fallback and independent output | Arbitrary worker layouts or general cache soundness     |
| Benchmark              | Explicit experiment lane                                | Matched workload and cost observations                                 | Correctness by speed or a general operational advantage |

Unit tests stay inline. The application is a binary package, not a public testing SDK. Identity
tests require distinct Rust types, literal slot/generation encodings, and stale rejection after
entry, upload and reader reuse. Inspection tests compare a complete capture to literal JSON at every
caller-buffer boundary. They check fixed page/transfer bounds and full core equality before and
after observation. These checks exercise the maintained schema, not an HTTP-specific copy.
`cargo xtask unit` and `cargo xtask sim` apply distinct filters. Verify that a focused filter
actually runs tests. `cargo test --workspace` runs each unit/simulation/tooling test once. Native
adapter tests are ignored there because they open files and loopback sockets. `cargo xtask native`
runs them explicitly in an optimized Rust test binary.

## Guarantee map

| Guarantee                                                                                                | Proof owner and independent expectation                                                                                                                                                                                                                   |
| -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Separate metadata/upload/byte admission limits, generation retirement and identity exhaustion            | `core.rs` table properties at capacities 1, 2 and 4, byte edges and all three pool-generation limits. Failed admission cannot partially claim records.                                                                                                    |
| Only selected paths/framing reach admission                                                              | `protocol.rs` accepted probe/prefix/fanout profile and independent negative path/header tables, including count/length bounds.                                                                                                                            |
| Bounded JSON output cannot become partial success                                                        | `diagnostic.rs`, every caller-buffer capacity below/at/above literal expected JSON bytes.                                                                                                                                                                 |
| Cancellation releases request reservation, not uncollected storage. Stale completion cannot modify reuse | Simulation debugging history, authoritative record comparisons, full core equality around inspection in core tests, and the unchanged reviewed semantic snapshot.                                                                                         |
| Whole values and reader/private-operation ownership survive interleaving                                 | One semantic model over the real core. 32 seeds, 1,000 events each, repeated exactly. All 13 operation classes and six consequential conditions must execute.                                                                                             |
| Readers retain the old value and charge during replacement                                               | Simulation table from zero bytes through the object limit, checking old pinned digest, new lookup and independent charges.                                                                                                                                |
| Restart admits a whole old/new value, never a private partial value                                      | Five publication crash boundaries against an independently modeled namespace.                                                                                                                                                                             |
| Real publication/restart/corruption follows policy                                                       | Native replacement, killed-process restart, interrupted upload, pressure, failed eviction unlink and EOF after verified HTTP headers. Check external bodies/files and retained charges.                                                                   |
| Envelope continuity and startup safety                                                                   | Native independently encoded `STUVA001` fixture, private-file removal, exclusive-lock rejection, and preservation of unknown/unowned data. Inline literal envelope/name tests.                                                                            |
| Storage failures do not erase physical ownership                                                         | Native adapter schedules inject enumeration errors before claiming a directory and during recovery, initial-envelope failure at 0/7 written bytes, and failed private unlink. Observe real files, retained charges, rejected admission and healthy retry. |
| Error responses retain pins until descriptor close                                                       | Native adapter table covers missing files, bad envelopes, metadata mismatch and body corruption. Replace while the error response owns its pin, then close and independently check retained charges and new file bytes.                                   |
| Diagnostics are redacted and bounded without steady buffer growth                                        | Native repeated PUT/GET/inspection window compares global allocation observations and excludes payload/key/path/credential markers. Core tests check nonmutation.                                                                                         |
| Released client benefits without bypassing compilation validation                                        | Linux fixture requires 33 warm/restarted hits, equal executable hashes, search-output checks, invalid-Rust rejection and interrupted-upload invisibility.                                                                                                 |

Keep a focused ordering schedule when random exploration cannot reliably reach a boundary. Do not
add another single-operation example when a property's inputs can cover the same defect. Do not copy
core pools, counters or eviction algorithms into the model, or regenerate snapshots to make a port
pass. The former Zig wrapper registry/lexical-checker tests are not runtime guarantees to port. The
Rust compiler, Clippy and the bounded serialization owner replace that mechanical seam.

Use targeted negative controls for important observers. For example, a same-length wrong body must
fail a value check, and an unapplied completion must not appear as an available credit. A control
must challenge the actual observer with a known wrong outcome, not ask the candidate to generate its
own expected value. Do not add a general mutation-testing framework or a numerical test quota.

## Simulation contract

The simulator owns its scheduler, RNG, modeled private I/O and complete namespace. Its oracle stores
complete values by key and pins values by version. It does not maintain a second metadata free list,
generation algorithm or eviction policy.

After every event, independent checks derive:

- Exactly one upload owner for each private entry.
- A bijection between pinned model values and active core readers, including generation and stable
  entry identity.
- At most one live value per key.
- Full reservations and live/retired/garbage charges, independently of production counters.
- The configured resource inequality.
- Lookup and pinned values against the independent complete-value map.

The scheduler separates issued writes from completions. It delivers partial/duplicate results,
cancels pending I/O, delivers stale completions after reuse, injects write/rename failures, holds
readers during replacement/eviction, and restarts from the modeled complete namespace. Two specified
initial complete values guarantee read/eviction exploration independently of new uploads.
Fault-heavy prefixes alternate with healthy windows. Two hot keys and longer-held reads promote
deliberate overlap. A four-entry pool forces metadata pressure. Separate byte properties force
reservation pressure.

Named operations retain scheduler version 3's choice order and coverage bits. Refactoring the runner
must preserve its RNG draw order. Negative controls require the real oracle to reject a same-length
wrong value and an active reader without a modeled pin owner.

Coverage requires cancellation with pending I/O, stale completion after reuse, failed publication,
replacement with a pinned reader, metadata exhaustion, and failed write after a partial write. Every
semantic counter must be nonzero across the fixed seed set. Operation-class coverage alone is
insufficient. Healthy windows must publish new values, not only reject unsafe work.

Healthy progress assumes issued I/O completes, cleanup retries continue, readers eventually release,
and the scheduler selects enabled operations. Permanent failures or indefinitely pinned readers can
legitimately prevent admission. These are bounded safety and observed-progress schedules, not
exhaustive state-space or universal-liveness proofs.

Filesystem behavior is modeled here. The OS adapter must preserve completion fences and the
rename/metadata boundary. Future coordinator integration must drive the production coordinator and
core, not create asynchronous cache semantics beside them. Keep the modeled environment separate
from the independent expected-value/resource oracle.

### Coordinator integration acceptance

The coordinator and threaded executor are not yet implemented. Their proof extends this runner and
the existing native/client fixtures. These requirements are not claims about the current tests:

| Invariant                                            | Independent observation and failure schedule                                                                                            | Execution boundary                                        |
| ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| Credits and buffers retain one owner                 | Derive preparing/queued/executing/unapplied ownership separately from production counters. Test rejection, exhaustion and healthy reuse | Production coordinator under controlled execution         |
| Cancellation cannot reclaim outstanding work         | Cancel, reuse the request slot, then deliver partial/error/late/duplicate outcomes. Check resource conservation and successor state     | Coordinator simulation, then native worker delivery       |
| Namespace effects precede fence release              | Hold a completion after its physical effect. Attempt read-open, replacement or eviction before and after application                    | Controlled disk adapter plus native integration           |
| Complete values and pinned reads survive replacement | Independent values/digests, old reader descriptor and retained charge. Inject failed publication and crash windows                      | Simulation, real files and exact executable               |
| Failed storage setup/cleanup is not success          | Fail enumeration, first-envelope write after creation, and private unlink. Observe owned files and retained charges                     | Actual local adapter sequencing, not a whole-backend mock |
| Inspection is bounded, compatible and nonmutating    | Literal schema observations, buffer/page boundaries, redaction markers and authoritative before/after equality                          | Schema units plus real HTTP/operator boundary             |

Require semantic interleaving coverage and healthy windows, not only rejected operations. Preserve
source/configuration replay identity and reviewed semantic snapshots. Native worker tests must
exercise wakeups, failure and shutdown assumptions. Neither deterministic scheduling nor a
finding-free review proves behavior of an unexecuted native path.

## Ordinary completion and targeted lanes

Use the exact Rust compiler in `rust-toolchain.toml` for compilation and Clippy. Canonical
formatting uses the separate dated nightly pin in `xtask/src/tools.rs` and `rustfmt-nightly.toml`
for import grouping. The application lockfile is independent of the released-client fixture's
compiler/lockfile. From the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask fmt-check
cargo xtask docs-check
cargo xtask unit
cargo xtask sim
cargo xtask ci
cargo xtask native
```

The initial `cargo fetch --locked` bootstraps the tooling package. The xtask alias itself uses
locked offline resolution, so even its launcher cannot download dependencies during a check. `setup`
is explicit network provisioning. It installs the dated formatter toolchain through rustup, plus
checksum-pinned Ruff/dprint and local plugins in `.dev-tools/`, checks their identities, and fetches
Cargo dependencies. It does not change the user's default toolchain, shell configuration or hooks.
Rustup selects the exact repository compiler. Formatter checks select the pinned binary explicitly,
override ambient `RUSTFMT`, and use only local plugins. Missing tools fail with a setup instruction,
not a download. Historical research reports/evidence remain outside automatic reformatting.

`ci` includes formatting, strict workspace/all-target Clippy (which compiles compiler checks),
explicit shared-interface documentation coverage, warning-denying rustdoc with private-item
rendering, units, bounded simulation and release compilation. It uses locked offline Cargo
resolution. It opens no sockets and runs no downloads, service installation, client backend or
benchmark. The CI workflow uses these same commands. This page records executed checks, not hosted
CI results inferred from the workflow file.

`docs-check` runs the source declaration check and rustdoc portion separately. Its inline xtask
fixtures cover nested visibility, private helpers, traits, cfg branches, doc attributes and
misleading comment/string contents. These fixtures test contributor tooling, not cache behavior.
[Style](../STYLE.md#documentation-and-checks) owns the required prose and the limits of automatic
enforcement.

`native` builds the optimized binary, executes real socket/filesystem tests, runs the ignored native
adapter schedules, and executes the two existing proxy tests for partial transfer and credential
redaction. It uses new owned temporary directories and loopback listeners only. The existing
candidate/client fixture remains the sole client harness. Cargo's artifact message selects the
executable, including custom target directories. `.build/candidate-path` passes that identity to
research wrappers, which never guess another path.

The native adapter tests inject failures at three syscall boundaries under `cfg(test)`: directory
iteration, the initial private-envelope write, and private unlink. Thread-local guards scope faults
to one test. These tests use the real local adapter and server sequencing, not a replacement
backend. The ordinary executable has no fault controls. Passing an injected failure test does not
establish that the kernel produced that error in the application binary.

Run a focused owner lane while iterating and `ci` before completion. Cross-cutting runtime changes
require `ci` plus `native`. Client-boundary changes also require the Linux released-client lane.
Recovery, publication, access or hostile-input changes require an independent read-only review.
Review is not proof that an unrun native fault path works.

## Replay, debug control and snapshots

```sh
cargo xtask explore -- 7 1000 reservation_released > capture.json
cargo xtask explore -- 7 1000 slot_reused > reused.json
cargo xtask explore -- 7 1000 stale_rejected > stale.json
cargo xtask explore -- 7 1000 complete > complete.json
```

These predicates stop one fixed cancellation history. Released reservation still leaves 58 garbage
bytes charged. Reuse advances the upload generation. The stale event cannot advance that new upload.
Completion leaves zero reservation, 68 stored bytes and one rejected stale notification.

The random scheduler separately stops at the requested prefix. Prefix N+1 advances one scheduler
event beyond N. Results bind source SHA-256, compiler, target, configuration, initial-state
identity, scheduler version, seed and prefix. Simulation failures emit that bookmark and exit
nonzero. Invalid arguments or failed output can prevent a complete capture. Preserve stdout/stderr,
not only the seed. The Rust scheduler is version 3, with a source-owned SplitMix64 stream and FNV
semantic signature. It is not the Zig scheduler's RNG/hash sequence.

For deeper bounded exploration:

```sh
cargo xtask explore -- 19 100000 > replay-19.json
```

The CLI rejects more than one million events. Deeper exploration is not an ordinary mandatory gate.
There is no unbounded shared-host fuzzing, simulator-state restore or live process rollback.

`src/snapshots/cancel_reuse.json` is the byte-identical, manually reviewed Zig-foundation semantic
expectation. There is no automatic update command. Any change needs an explanation of the invariant,
not private formatting or a new implementation that disagrees with the oracle.

## Linux client and benchmark reproduction

Use a fresh owned Stuva checkout on Linux x86-64. Required tools include rustup, a C linker, Python
3.10+, Git, curl, tar, unzip and SHA-256 tools. From the Stuva root:

```sh
INFRA_ARTIFACT_DIR="$PWD/stuva-evidence" bash research/executable-design/linux.sh
```

The lane runs explicit setup, cold/warm ordinary-check wrappers and native tests, then copies the
exact candidate binary and source/tool/artifact identities into the evidence directory. The initial
gate has a fresh application target after setup has compiled xtask. Host dependency and download
caches may already be warm. The warm gate uses unchanged source and project caches. The wrapper adds
two identical exact-binary replay commands and shell syntax checks to `ci`.

A separate disposable ripgrep 15.2.0 checkout is created under `.build/client-fixture`, pinned at
`e89fff89ac9af12e8d4ce9d5fd07beb408ca730f` with its checked lockfile. The existing
`cache-client/setup.sh` owns checksum-pinned sccache 0.18.0/rclone 1.75.2 downloads and Rust 1.98.0
client builds. It does not overwrite Stuva's Cargo files or use the daemon lockfile. A preexisting
fixture path is refused. Use a fresh owned checkout rather than overwrite another tree. No host
package/service is installed. Listeners are temporary and loopback-only. Set
`STUVA_EXPERIMENT=client` or `STUVA_EXPERIMENT=bench` to select an expensive sublane.

The client lane checks clean uncached/populate/warm/retained-restart/empty-restart builds,
independent search output and equal executable hashes. It requires 33 warm/restarted compiler hits,
invalid compilation with E0425 and no output artifact, interrupted-upload invisibility/repair,
runtime fallback and expected unavailable-backend startup failure.

The benchmark uses 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8. It records statuses,
successful throughput, CPU seconds, RSS/high-water memory and p50/p99 latency. Rclone's parent
directories are prepared outside timed work. GET preparation is also untimed. Filesystem caches are
not flushed. Short samples are baselines, not production-tail estimates.

A separate 64 KiB workload exceeds the candidate's 16 MiB quota and metadata capacity. Rclone has no
equivalent quota. Equal offered work is not equal capacity policy. Two fresh candidate processes
compare identical empty-store pressure workloads, with and without an inspection after every PUT.
This includes client work and HTTP round trips, not just serialization. Candidate allocation growth
is compared against each process's initial capture, not the Zig-specific four-allocation startup
count. Rust global allocator observations exclude libc/kernel allocation. No Go heap instrumentation
or Zig-versus-Rust performance conclusion follows from these runs.

The original `cache-client/verify.py` preserves the incumbent result, including exposed partial
data. It must never define candidate conformance. Candidate interruption must remain invisible.

## Exact-artifact checks

To qualify an existing binary without rebuilding:

```sh
python3 research/executable-design/test_server.py --binary /absolute/path/to/stuva
```

Record its SHA-256, source identity, compiler, OS and result. The Linux lane uses one built binary
for native, client and benchmark observations, and retains that exact artifact. This is artifact
protocol qualification, not installation or release evidence. An installed release needs a
separately authorized disposable service/artifact lane. No service installer or published release
exists.

## Observed Rust qualification

Qualification date: **2026-10-16**. Rust 1.98.0, release profile with debug level 1, overflow checks
and Cargo's default `lto=false` setting. Linux x86-64 ran on Debian 13, kernel
`6.12.48+deb13-amd64`, with eight logical CPUs and Python 3.13.5. macOS arm64 ran on macOS 27.0.1
with Python 3.15.0.

Both platforms passed the deterministic gate, seven native scenarios and two proxy tests. The fixed
seed set exercised all 13 operation classes and six required semantic conditions, with exact replay.
Seed 7 at 1,000 events produced equal semantic results on both platforms. macOS also passed a
100,000-event prefix and the native lane with a custom Cargo target directory. These observations do
not establish general cross-compiler replay or hosted CI success.

Source-bound records:

- Replay source SHA-256: `48ad2de66c3b97415a8f575a72a11b095e6eb4d5740971f607c6425703b2c8a4`.
- Linux binary SHA-256: `39940024c2b534b54b9bcd21a8f077cbabd4d61e5ef34d7f76b27690b155a077`.
- [Structured summary](../research/executable-design/evidence/rust/summary.json),
  [source hashes](../research/executable-design/evidence/rust/source-sha256.txt),
  [full benchmark matrix](../research/executable-design/evidence/rust/benchmark.json) and
  [replay capture](../research/executable-design/evidence/rust/replay.json).

The source manifest identifies the qualified foundation snapshot, not every later checkout change.
The Linux native, client and benchmark lanes used the same binary. Independent source review covered
publication, recovery, protocol input and allocator forwarding. It found overly broad private-name
recognition. The fixed native fixture rejected the old binary, then passed on the fix. A focused
read-only follow-up cleared that finding. Review did not execute tests or cover every
simulation/native test.

| Gate                   | Cold seconds | Warm seconds | Cache conditions                                                                                             |
| ---------------------- | -----------: | -----------: | ------------------------------------------------------------------------------------------------------------ |
| macOS `cargo xtask ci` |        16.49 |         1.14 | Fresh target for application and xtask, populated dependency-download and formatter caches                   |
| Linux check wrapper    |        23.75 |         1.00 | Fresh application target after setup compiled xtask, populated host caches, includes replay and shell syntax |

The Linux native scenarios took 10.66 seconds, including deliberately backpressured transmission
EOF. Proxy tests took 1.01 seconds. These stay outside the deterministic gate.

All five client clean builds produced equal executable hashes and correct search output. Population
took 14.52 seconds with 33 misses. Warm and retained-storage restart builds took 4.75 and 4.79
seconds, each with 33 hits and 33 independently observed successful GETs. Invalid Rust produced
E0425, exit 1 and no output artifact. Interrupted upload remained invisible, repair produced a
subsequent hit, runtime loss fell back to compilation, and absent-backend startup exited 2. These
are stable-path observations, not arbitrary fresh-worker hit-rate claims.

Four Linux benchmark windows observed zero additional global allocator calls or requested bytes.
Their first captures reported 52 cumulative calls and 1,217,294–1,217,297 requested bytes. This
includes Rust startup/library allocation, not only core pools. It excludes libc, stacks, kernel
buffers and page cache. It is sampled full-service behavior, not a universal zero-allocation
promise. Candidate resident high-water memory was 3,477,504–3,624,960 bytes across these workloads.
The Linux binary was 6,566,560 bytes. The exact macOS native-tested binary was 685,256 bytes.
Different platform artifacts/debug formats are not a language or cross-platform size comparison.

Selected candidate transfer observations at concurrency 8:

| Workload                                   | MiB/s | Process CPU seconds | p99 ms |
| ------------------------------------------ | ----: | ------------------: | -----: |
| 4 KiB PUT                                  |  18.7 |                0.01 |   2.47 |
| 1 MiB PUT                                  | 191.4 |                0.16 |  45.98 |
| 8 MiB GET                                  | 206.3 |                0.62 | 312.31 |
| 64 KiB PUT, 384 objects under 16 MiB quota | 168.3 |                0.14 |   3.62 |

All offered benchmark operations succeeded. Filesystem caches were not flushed. CPU counters have
tick granularity, and short p99 samples are near observed maxima, not production-tail estimates. The
full matrix retains the same-run rclone baseline, which has no equivalent quota or feature set. The
serial file/verification path remains a visible cost. No Zig-versus-Rust performance claim follows.

Adding an inspection after each pressure PUT increased total workload time from 0.1487 to 0.1813
seconds, about 22%. Inspection-response p99 was 3.65 ms. This includes added client work and round
trips, not serialization alone. Allocation counters stayed unchanged in both processes.

Original Zig reports and identities remain unchanged in `research/executable-design/evidence/`, its
preserved source archive, and `zig-foundation:a3f184d`. They do not qualify the Rust executable.

## Evidence outside this foundation

- Remote TLS, method authorization, Unix-socket permissions and protected operator inspection.
- Actual worker scheduling, namespace-result application before fence release, wakeups,
  panic/disconnect/startup failure handling, stalled I/O and explicit shutdown policy.
- Kernel-induced enumeration, private-cleanup unlink and initial-envelope write failures in the
  uninstrumented executable. The native adapter schedules cover injected outcomes and real ownership
  sequencing in the Rust test binary. Failed eviction unlink and post-verification transmission EOF
  have exact-executable fixtures.
- Power-loss durability, network filesystems, hostile local storage writers and general WebDAV
  clients.
- Multihost networking, WAN effects, packaged releases and arbitrary fresh-worker hit rates.

Keep these limits attached to claims. Missing required evidence means incomplete, not probably fine.
