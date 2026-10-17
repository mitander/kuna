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
| Native E2E             | `tests/test_server.py`                                  | Exact executable, socket and owned temporary filesystem                | Remote access or every filesystem fault                 |
| Released-client E2E    | `tests/client.py`                                       | Startup, compilation, population/hits, fallback and independent output | Arbitrary worker layouts or general cache soundness     |
| Benchmark              | `tests/benchmark.py`                                    | Matched workload and cost observations                                 | Correctness by speed or a general operational advantage |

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
pass. Use the Rust compiler, Clippy and the bounded serialization owner for mechanical checks.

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
formatting uses dprint's exec plugin with the dated nightly pin in `dprint.json` and
`rustfmt-nightly.toml` for import grouping. The application lockfile is independent of the
released-client fixture's compiler/lockfile. From the repository root:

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
Rustup selects the exact repository compiler. Dprint selects the pinned rustfmt and Ruff binaries
explicitly. Rustfmt runs directly, so ambient `RUSTFMT` does not affect it. Setup downloads the
checksum-pinned exec-plugin archive. Its local descriptor in `xtask/dprint-exec.json` contains no
remote references, so an empty dprint cache cannot trigger a download during checks. Missing tools
fail with a setup instruction, not a download.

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
redaction. It uses new owned temporary directories and loopback listeners only. The existing client
fixture remains the sole client harness. Cargo's artifact message selects the executable, including
custom target directories. `.build/binary-path` passes that identity to the Linux runner, which
never guesses another path.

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
semantic signature.

For deeper bounded exploration:

```sh
cargo xtask explore -- 19 100000 > replay-19.json
```

The CLI rejects more than one million events. Deeper exploration is not an ordinary mandatory gate.
There is no unbounded shared-host fuzzing, simulator-state restore or live process rollback.

`src/snapshots/cancel_reuse.json` is the manually reviewed semantic expectation for cancellation,
slot reuse and stale-completion rejection. There is no automatic update command. Any change needs an
explanation of the invariant, not private formatting or a new implementation that disagrees with the
oracle.

## Linux client and benchmark qualification

Use a fresh owned Kuna checkout on Linux x86-64. Required tools include rustup, a C linker, Python
3.10+, Git, curl, tar, unzip and SHA-256 tools. From the Kuna root:

```sh
KUNA_ARTIFACT_DIR="$PWD/.build/linux-results" bash tests/linux.sh
```

The runner requires a new or empty artifact directory. It provisions pinned tools, runs `ci` and
`native`, checks exact-binary replay twice, then runs the released-client suite and benchmark. It
saves the tested executable, source/tool identities and results in the artifact directory. Pass
`fast` to omit the released-client suite and benchmark. Pass `client` or `bench` to select one
expensive sublane. Every lane runs the ordinary gates and exact-binary replay first.

For faster Linux feedback, use `bash tests/linux.sh fast` with `KUNA_ARTIFACT_DIR` set as above.
This lane does not establish released-client or benchmark qualification.

`summary.json` records the lane, source-manifest digest, tested binary digest, and each phase's
status, elapsed seconds and log path. Callers can optionally supply `KUNA_RUN_ID` and
`KUNA_SOURCE_ID` as provenance labels. The runner records these labels without verifying them. Phase
progress also appears on stdout. Read the named log after a failure. Replay captures are separate
from stderr logs. A killed runner can leave `running` evidence. Only a `passed` summary and
successful command exit establish completion. This summary does not replace released-client or
benchmark completion checks. Runner regressions use fake commands in `tests/test_linux.py`, included
in `ci`. They do not qualify Linux execution or application behavior.

The client suite creates a disposable ripgrep 15.2.0 checkout under `.build/client-fixture`, pinned
at `e89fff89ac9af12e8d4ce9d5fd07beb408ca730f` with a checked lockfile. `tests/setup-client.sh`
downloads checksum-pinned sccache 0.18.0 and fetches the fixture's locked dependencies before
offline builds. The client uses Rust 1.98.0 in its own Cargo workspace. It does not overwrite Kuna's
Cargo files. A preexisting fixture path is refused. No host package or service is installed. All
listeners are temporary and loopback-only.

The client suite checks clean uncached/populate/warm/retained-restart/empty-restart builds,
independent search output and equal executable hashes. It requires 33 warm/restarted compiler hits,
invalid compilation with E0425 and no output artifact, interrupted-upload invisibility and repair,
runtime fallback and rejected startup against an unavailable backend. `client-completed.json` is
written only after all checks pass.

The benchmark uses 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8. It records statuses,
successful throughput, CPU seconds, RSS/high-water memory and p50/p99 latency. GET preparation is
untimed. Filesystem caches are not flushed. Short samples are not production-tail estimates.

A separate 64 KiB workload exceeds the server's 16 MiB quota and metadata capacity. Two fresh server
processes compare identical empty-store pressure workloads, with and without an inspection after
every PUT. This includes client work and HTTP round trips, not just serialization. Each window
checks allocation growth against its initial capture. Rust allocation counters exclude libc, stacks,
kernel buffers and page cache. `benchmark-completed.json` is written only after all windows pass.

## Exact-artifact checks

To qualify an existing binary without rebuilding:

```sh
python3 tests/test_server.py --binary /absolute/path/to/kuna
```

Record its SHA-256, source identity, compiler, OS and result. The Linux lane uses one built binary
for native, client and benchmark observations, and retains that exact artifact. This is artifact
protocol qualification, not installation or release evidence. An installed release needs a
separately authorized disposable service/artifact lane. No service installer or published release
exists.

## Unqualified boundaries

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
