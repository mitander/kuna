# Testing Kuna

A cache can return the right bytes and still lose track of the file a reader has open. Tests need to
check both what the caller received and what still owns the resources. That is why Kuna uses
independent value and ownership checks, not just the cache's own counters.

For a normal change, start with the [check commands](#ordinary-completion-and-targeted-lanes). To
investigate an interleaving, try the [cancellation replay](#replay-debug-control-and-snapshots). The
[guarantee map](#guarantee-map) explains which test boundary can establish each claim.

Choose the smallest boundary that can expose the defect. Each test family needs a clear guarantee
and an independent observation that would fail if it broke. Generated histories explore
combinations. Fixed fault schedules reach transitions that random exploration can miss. Test count
and code coverage alone do not establish correctness.

## Choose the smallest proof owner

| Boundary               | Location                                                                   | Purpose                                                                | Must not claim                                          |
| ---------------------- | -------------------------------------------------------------------------- | ---------------------------------------------------------------------- | ------------------------------------------------------- |
| Inline unit            | `unit_` tests beside implementation                                        | Parsing, arithmetic, capacity/generation edges, encoding               | Filesystem or client correctness                        |
| Simulation integration | `crates/kuna-server/src/simulation.rs`, `sim_` tests                       | Real core with modeled I/O and independent values/resources            | Kernel, HTTP client or power-loss qualification         |
| Native adapter         | Ignored `native_` tests in `crates/kuna-server/src/server/native_tests.rs` | Real files, resource lifetimes and injected syscall outcomes           | HTTP behavior or faults in an uninstrumented artifact   |
| Native E2E             | `tests/test_server.py`                                                     | Exact executable, socket and owned temporary filesystem                | Remote access or every filesystem fault                 |
| Released-client E2E    | `tests/client.py`                                                          | Startup, compilation, population/hits, fallback and independent output | Arbitrary worker layouts or general cache soundness     |
| Benchmark              | `tests/benchmark.py`                                                       | Matched workload and cost observations                                 | Correctness by speed or a general operational advantage |

Unit tests stay inline with their package owner. Core is an unpublished library, not a public
testing SDK. The application remains a binary package. `cargo test --locked -p kuna-core` runs
policy and bounded-observation tests without compiling HTTP, storage or server code. Core depends
only on serialization traits. Inspect its direction with `cargo tree --locked -p kuna-core`.
Identity tests require distinct Rust types, literal slot/generation encodings, and stale rejection
after entry, upload and reader reuse. Inspection tests compare a complete capture to literal JSON at
every caller-buffer boundary. They check fixed page/transfer bounds and full core equality before
and after observation. These checks exercise the maintained schema, not an HTTP-specific copy.
`cargo xtask unit` and `cargo xtask sim` apply distinct filters. Verify that a focused filter
actually runs tests. `cargo test --workspace` runs each unit/simulation/tooling test once. Native
adapter tests are ignored there because they open files and loopback sockets. `cargo xtask native`
runs them explicitly in an optimized Rust test binary.

## Guarantee map

| Guarantee                                                                                                | Proof owner and independent expectation                                                                                                                                                                                                                   |
| -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Separate metadata/upload/byte admission limits, generation retirement and identity exhaustion            | `kuna-core/src/lib.rs` table properties at capacities 1, 2 and 4, byte edges and all three pool-generation limits. Failed admission cannot partially claim records.                                                                                       |
| Only selected paths/framing reach admission                                                              | `protocol.rs` accepted probe/prefix/fanout profile and independent negative path/header tables, including count/length bounds.                                                                                                                            |
| Bounded JSON output cannot become partial success                                                        | `diagnostic.rs`, every caller-buffer capacity below/at/above literal expected JSON bytes.                                                                                                                                                                 |
| Cancellation releases request reservation, not uncollected storage. Stale completion cannot modify reuse | Simulation debugging history, authoritative record comparisons, full core equality around inspection in core tests, and the unchanged reviewed semantic snapshot.                                                                                         |
| Whole values and reader/private-operation ownership survive interleaving                                 | One semantic model over the real core. 32 seeds, 1,000 events each, repeated exactly. All 13 operation classes and six consequential conditions must execute.                                                                                             |
| Readers retain the old value and charge during replacement                                               | Simulation table from zero bytes through the object limit, checking old pinned digest, new lookup and independent charges.                                                                                                                                |
| Restart admits a whole old/new value, never a private partial value                                      | Five publication crash boundaries against an independently modeled namespace.                                                                                                                                                                             |
| Real publication/restart/corruption follows policy                                                       | Native replacement, killed-process restart, interrupted upload, pressure, failed eviction unlink and EOF after verified HTTP headers. Check external bodies/files and retained charges.                                                                   |
| Envelope continuity and startup safety                                                                   | Native independently encoded `KUNA0001` fixture, private-file removal, exclusive-lock rejection, and preservation of unknown/unowned data. Inline literal envelope/name tests.                                                                            |
| Storage failures do not erase physical ownership                                                         | Native adapter schedules inject enumeration errors before claiming a directory and during recovery, initial-envelope failure at 0/7 written bytes, and failed private unlink. Observe real files, retained charges, rejected admission and healthy retry. |
| Error responses retain pins until descriptor close                                                       | Native adapter table covers missing files, bad envelopes, metadata mismatch and body corruption. Replace while the error response owns its pin, then close and independently check retained charges and new file bytes.                                   |
| Diagnostics are redacted and bounded without steady buffer growth                                        | Native repeated PUT/GET/inspection window compares global allocation observations and excludes payload/key/path/credential markers. Core tests check nonmutation.                                                                                         |
| Released client benefits without bypassing compilation validation                                        | Linux fixture requires 33 warm/restarted hits, equal executable hashes, search-output checks, invalid-Rust rejection and interrupted-upload invisibility.                                                                                                 |

Keep a focused ordering schedule when random exploration cannot reliably reach a boundary. Do not
add another single-operation example when a property's inputs can cover the same defect. Do not copy
core pools, counters or eviction algorithms into the model, or regenerate snapshots to make a port
pass. Use the Rust compiler, Clippy and the bounded serialization owner for mechanical checks.

Use targeted negative controls for important observers. For example, a same-length wrong body must
fail a value check. A control must challenge the actual observer with a known wrong outcome, not ask
the candidate to generate its own expected value. Do not add a general mutation-testing framework or
a numerical test quota.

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

Filesystem behavior is modeled here. The OS adapter must preserve the rename/metadata boundary and
reader/cleanup ownership. Keep the modeled environment separate from the independent
expected-value/resource oracle.

## Ordinary completion and targeted lanes

Use the exact Rust compiler in `rust-toolchain.toml` for compilation and Clippy. Canonical
formatting uses dprint's exec plugin with the dated nightly pin in `dprint.json` and
`rustfmt-nightly.toml` for import grouping. One workspace lockfile covers Core, server and xtask.
Root profiles and lints are shared explicitly. The released-client fixture keeps its independent
compiler/lockfile.

On a fresh checkout, provision the tools explicitly. Run from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
```

The normal completion gate is:

```sh
cargo xtask ci
```

For cross-cutting runtime changes, also run the real socket/filesystem lane:

```sh
cargo xtask native
```

While editing, choose the focused command that owns the change. `ci` already includes these checks,
so there is no need to run all four immediately before it:

```sh
cargo xtask fmt-check
cargo xtask docs-check
cargo xtask unit
cargo xtask sim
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

`ci` includes formatting, strict workspace/all-target Clippy, explicit shared-interface
documentation coverage, warning-denying rustdoc with private-item rendering, units, Linux runner and
benchmark observer regressions, bounded simulation and release compilation. It uses locked offline
Cargo resolution. It opens no sockets and runs no downloads, service installation, client backend or
benchmark. The CI workflow uses these same commands. A workflow file is not an executed hosted CI
result.

`docs-check` checks explicit shared Rust declarations, then builds warning-denying rustdoc with
private items. It checks whether a contract is present and whether rustdoc links work, not whether
the prose is true. [Style](../STYLE.md#documentation-and-checks) owns the required prose and the
limits of automatic enforcement.

`native` builds the optimized binary, executes real socket/filesystem tests, runs the ignored native
adapter schedules, and executes the two existing proxy tests for partial transfer and credential
redaction. It uses new owned temporary directories and loopback listeners only. The existing client
fixture remains the sole client harness. Cargo's artifact message selects the executable, including
custom target directories. `.build/binary-path` passes that identity to the Linux runner, which
never guesses another path. Direct Python fixture launches use `KUNA_BINARY` or the same discovery
file, not a hard-coded `target/release` path. The executable is named `kuna` in the `kuna-server`
package.

Replay source identity includes every product package's source, manifest and build script, plus the
workspace manifest, lockfile, Cargo configuration and pinned tool configuration. The Linux evidence
manifest also covers maintained fixtures and xtask. Paths are workspace-relative, so relocating the
checkout or changing Cargo's target directory does not alter source identity.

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

What happens if an upload is cancelled, its slot is reused, and the old completion arrives late? You
can stop that history at each step and inspect the result:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage reservation_released > capture.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage slot_reused > reused.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected > stale.json
cargo xtask explore -- --seed 7 --events 1000 --debug-stage complete > complete.json
```

These predicates stop one fixed cancellation history:

| Stop at                | What to observe                                                        |
| ---------------------- | ---------------------------------------------------------------------- |
| `reservation_released` | The reservation is released, but 58 garbage bytes remain charged.      |
| `slot_reused`          | The reused upload slot has a new generation.                           |
| `stale_rejected`       | The old completion cannot advance that new upload.                     |
| `complete`             | Zero reservation, 68 stored bytes and one rejected stale notification. |

The important part is what did not disappear: cancellation released a request reservation, not the
private bytes awaiting cleanup. Slot reuse did not turn the old completion into permission to change
the new upload.

The random scheduler separately stops at the requested prefix. Prefix N+1 advances one scheduler
event beyond N. Results bind source SHA-256, compiler, target, configuration, initial-state
identity, scheduler version, seed and prefix. Simulation failures emit that bookmark and exit
nonzero. Invalid arguments or failed output can prevent a complete capture. Preserve stdout/stderr,
not only the seed. The Rust scheduler is version 3, with a source-owned SplitMix64 stream and FNV
semantic signature.

For deeper bounded exploration:

```sh
cargo xtask explore -- --seed 19 --events 100000 > replay-19.json
```

Flags may appear in any order. Defaults are `--seed 1 --events 1000 --debug-stage complete`. The CLI
rejects repeated or unknown flags, missing values and more than one million events. Deeper
exploration is not an ordinary mandatory gate. There is no unbounded shared-host fuzzing,
simulator-state restore or live process rollback.

`crates/kuna-server/src/snapshots/cancel_reuse.json` is the manually reviewed semantic expectation
for cancellation, slot reuse and stale-completion rejection. There is no automatic update command.
Any change needs an explanation of the invariant, not private formatting or a new implementation
that disagrees with the oracle.

## Linux client and benchmark qualification

This is the lane for checking Kuna with the released client, not just sending hand-written HTTP
requests. It also measures transfer costs. Use a fresh owned checkout on Linux x86-64. Required
tools include rustup, a C linker, Python 3.10+, Git, curl, tar, unzip and SHA-256 tools. From the
Kuna root:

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

The default trace/fault client suite checks clean
uncached/populate/warm/retained-restart/empty-restart builds, independent search output and equal
executable hashes. It requires 33 warm/restarted compiler hits, invalid compilation with E0425 and
no output artifact, interrupted-upload invisibility and repair, runtime fallback and rejected
startup against an unavailable backend. `client-completed.json` is written only after all checks
pass.

`setup-client.sh` then runs three matched direct-mode repetitions under `direct/`. Each uses a fresh
owned cache and repeats the five build phases, requiring the same hit expectations, executable
hashes and search output. Direct mode creates no proxy and sends sccache straight to Kuna. It does
not run fault schedules and does not replace trace conformance. To rerun manually inside the
prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` set. Point `KUNA_ARTIFACT_DIR` to
a new child of the Linux evidence directory, with `source-sha256.txt` in its parent, then run
`python3 /path/to/kuna/tests/client.py --mode direct --repetitions 3`, replacing the Kuna checkout
path.

Build timers cover Cargo/compiler execution after sccache startup, excluding target removal,
executable verification, stats settlement and shutdown. Trace mode additionally buffers, hashes and
logs HTTP bodies in the Python proxy. Direct mode excludes that work, not normal sccache or compiler
costs. Both modes record server, sccache and fixture CPU/memory. CPU spent in reaped compiler
children is separate from sccache CPU. A 50 ms `/proc` sampler records peak summed RSS and process
count for the command and sccache trees. Shared pages can be counted twice and short-lived peaks can
be missed. High-water marks are process-lifetime observations, not per-build allocations. The
sampler itself adds observer cost, but direct mode has no HTTP instrumentation. Trace records also
describe observed object sizes, cardinality, repeated PUTs and GET misses independently of server
counters. Direct mode intentionally has no per-object trace.

Both fixtures bind configuration and executable digests to the Linux runner's source manifest, which
covers every product package. They record CPU affinity/governor, mounts and page-cache limits. Build
job counts and fresh-target state are explicit. Restart never establishes cold filesystem pages.
These observations qualify the direct loopback fixture, not future workers, systemd or a deployed
proxy.

The benchmark uses 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8. Each key has its own
expected value. Payloads and expected SHA-256 digests are prepared before timing, as are the PUTs
that populate GET workloads. A successful PUT requires 201. A successful GET requires 200, the exact
length and the expected digest. Pressure failures are recorded, not counted as successful
throughput.

Transfer timings include connection setup, HTTP work, response streaming and client-side SHA-256.
Payload generation, expected digests and GET population happen before timing. Results record their
preparation time and retained payload/digest bytes, rather than hiding that memory cost. Requests
run in bounded worker batches. This is closed-loop service observation, not an offered-rate capacity
test.

Each method reports offered work, verified successes and separate
success/miss/rejection/error/timeout latency distributions. Empty distributions have null
percentiles. Admission is a confirmed lower bound: verified successes prove admission, explicit
rejection responses prove rejection, and other outcomes remain unknown. In particular, 507 can mean
either rejection or a later storage failure. Only its exact `upload rejected` body identifies
pre-admission rejection. Candidate inspection counters do not supply these expectations. Healthy
windows require every offered operation to succeed.

Server and client CPU, RSS and lifetime high-water memory are captured around each window. Client
CPU cores used and worker occupancy help identify a saturated load generator. Response hashing and
Python's threading costs remain in the transfer timing. `/proc` CPU accounting is quantized to clock
ticks, so short windows can report zero or distorted CPU ratios. Neither low throughput nor full
worker occupancy alone identifies the server as the bottleneck. Short samples are not
production-tail estimates.

The benchmark repeats the matched scenario sequence three times with fresh owned stores. Set
`KUNA_BENCH_REPETITIONS` to 1–5 to change that bound. Each repetition retains per-window key
cardinality, size distribution, offered reuse/replacement counts and unique payload bytes. Transfer
windows share a store, so a first PUT in a window is not necessarily a new stored key. Hot-set
windows repeat 128 operations over 16 keys. A separate GET window syncs the owned files and requests
`POSIX_FADV_DONTNEED` before timing. This is cold-page advice, not verified eviction. Other GET
windows immediately follow population and are likely warm. No global page-cache flush is performed.

`tests/test_benchmark.py` challenges the actual observer with wrong same-length values, swapped
keys, short/long bodies and invalid success statuses. These socket-free tests run in `ci`, not a
second client harness. Status-and-length-only runs do not establish correct-value benchmark
qualification.

A separate 64 KiB workload exceeds the server's 16 MiB quota and metadata capacity. Two fresh server
processes compare identical empty-store pressure workloads, with and without an inspection after
every PUT. This includes client work and HTTP round trips, not just serialization. Each window
checks allocation growth against its initial capture. Rust allocation counters exclude libc, stacks,
kernel buffers and page cache. `benchmark-completed.json` is written only after all repetitions and
windows pass.

## Measurement discipline

Keep direct timing separate from trace/fault conformance. Report offered, admitted and successful
work separately, with distinct success, rejection, error and timeout latency. Fast rejection is not
successful throughput. Match workloads and repeat comparisons before drawing conclusions.

Record source, artifact and configuration identities, CPU policy, filesystem and page-cache state. A
process restart is not a cold filesystem cache. Measure client CPU/memory and saturation alongside
server, worker and proxy costs so a client bottleneck does not masquerade as server capacity.

## Exact-artifact checks

Already have a binary to check? Test that binary. Rebuilding would test a different artifact:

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
- The selected coordinator and worker design, including asynchronous result application, worker
  failure handling and shutdown. The current adapter makes synchronous file calls and cannot
  guarantee progress during a permanently blocked syscall.
- Kernel-induced enumeration, private-cleanup unlink and initial-envelope write failures in the
  uninstrumented executable. The native adapter schedules cover injected outcomes and real ownership
  sequencing in the Rust test binary. Failed eviction unlink and post-verification transmission EOF
  have exact-executable fixtures.
- Power-loss durability, network filesystems, hostile local storage writers and general WebDAV
  clients.
- Multihost networking, WAN effects, packaged releases and arbitrary fresh-worker hit rates.

Keep these limits attached to claims. Missing required evidence means incomplete, not probably fine.
