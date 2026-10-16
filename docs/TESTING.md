# Guarantees and test boundaries

The test suite protects contracts, not a target test count.
A test must identify the invariant, the observer that can falsify it, and the boundary it actually executes.
Prefer a generated property or independent invariant checker when it replaces several examples without hiding the failure mechanism.

## Choose the smallest proof owner

| Boundary | Location | Purpose | Must not claim |
| --- | --- | --- | --- |
| Inline unit | `test "unit: ..."` in the implementation file | Pure parsing, arithmetic, capacity edges, generation policy, encoding, checker rules | Filesystem, client or scheduler correctness |
| Simulation integration | `simulation.zig`, `test "sim: ..."` | Actual core transitions with modeled I/O, independent values/resources, explicit fault schedules | Kernel, libc, HTTP-client or power-loss qualification |
| Native E2E | `test_server.py` | Actual executable, socket and temporary filesystem behavior | Remote authentication or every filesystem failure |
| Released-client E2E | `native_experiment.py`, reusing `cache-client/run.py` | Client startup, compilation, misses/population/hits, failure fallback and independent output | General build-cache soundness or arbitrary worker layouts |
| Benchmark | Explicit experiment lane | Matched workload observations and cost limits | Correctness by speed or a general operational advantage |

`unit_tests.zig` imports inline test owners. The build filters `unit:` and `sim:` separately,
so importing the core into simulation does not rerun its unit suite there.
`zig build unit --summary all` and `zig build sim --summary all` expose separate lane results.
The source test declarations below are the inventory, not a second test framework.

## Guarantee map and current inventory

| Guarantee | Proof owner and independent expectation |
| --- | --- |
| Admission respects separate metadata/upload/byte limits; generations never wrap | `core.zig`: **admission bounds and generation retirement across pool capacities**. Generated capacities 1, 2 and 4, fixed expected failures and resource sums. |
| Only selected paths/framing enter the core | `protocol.zig`: **probe, fanout, framing and traversal boundaries**. Accepted client profile and rejected aliases/framing are independently specified. |
| JSON never grows beyond caller storage or sends a partial success | `stdx.zig`: **bounded JSON output across every buffer boundary**. Every capacity below/at/above the independently written expected bytes. |
| Replacement policy cannot silently diverge from wrappers | `tidy.zig`: **replacement rules reject direct use and alias routes, not comments or strings**. Negative alias/import/reflection cases and positive fixtures. |
| Cancellation releases the request reservation but not uncollected storage; stale completion cannot touch a reused slot | `simulation.zig`: **cancel, inspect, stale completion and exact replay**. Full authoritative state comparison around inspection plus a reviewed semantic snapshot. |
| Complete-value results, private I/O and reader ownership stay coherent through interleaving | **interleaved I/O faults, lockstep values and independent ownership accounting**. 32 fixed seeds, 1,000 scheduled events each, repeated for exact replay. All 13 operation classes and six consequential failure/ownership conditions must execute across the seed set. |
| Replacement cannot reclaim a reader's old value early | **active reader pins replaced bytes and limits admission**. Old pinned value, new lookup value and resource charges are checked separately. |
| Restart observes a complete old/new value, never a private partial value | **restart between publication stages admits only complete files**. Crash at each of five publication boundaries against an independent modeled namespace. |
| The adapter implements the core's publication/corruption rules on a real filesystem | Native **publication/replacement/restart/corruption**, **interrupted replacement**, and **pressure remains bounded** scenarios. Observe HTTP bodies, files and charged bytes. Inject an eviction unlink failure and a post-verification read EOF in owned temporary files, then require visible failure metadata and retained accounting. |
| Protocol and diagnostic observations agree with external consumers | Native **probe/collections/inspection** and **malformed framing/oversize/traversal** scenarios. Parse XML independently and compare const captures. |
| The selected client really benefits and still validates compilation | One Linux released-client workflow. Require 33 warm/restarted hits, equal executable hashes, search-output checks, rejection of invalid Rust, and safe interrupted-upload publication. |

Do not add another single-operation example when an existing property's input space can cover the new case.
Keep a focused boundary schedule when random exploration does not reliably reach it, especially publication crash windows.
A snapshot is appropriate for a small stable semantic observation, not the full metadata layout or every HTTP byte.

## Simulation contract

The simulator runs `Core`, not a toy cache. It owns the scheduler, RNG, modeled private I/O and filesystem namespace.
Its oracle stores complete values by key and pins values by version. It does not copy the core's free list or eviction algorithm.

After each event, independent checks derive:

- Exactly one upload owner for each private entry.
- A bijection between independent pinned values and active production readers, including read generation and stable entry identity.
- At most one live value per key.
- Full reservations and live/retired/garbage charges, independently of production counters.
- The configured resource inequality.
- Lookup results and pinned values against the independent complete-value map.

The scheduler separates issuing a write from completing it. It delivers partial and duplicate completions,
cancels with pending I/O, delivers stale completions after slot reuse, injects write/rename failures,
holds readers across replacement/eviction, and restarts from the modeled complete namespace.
The initial store contains two specified 32-byte values. This makes read/eviction exploration independent of successful new uploads.
Fault-heavy prefixes alternate with healthy windows. Hot keys and longer-lived reads make replacement overlap deliberate.
The four-entry model pool forces metadata pressure. A separate generated size property forces byte-capacity pressure.
Coverage requires cancellation with pending I/O, stale completion after slot reuse, failed publication,
replacement with a pinned reader, metadata exhaustion and a failed write after a completed partial write.
Operation-class coverage alone is insufficient. Each semantic counter must be nonzero across the seed set.

Healthy progress assumes that issued I/O eventually completes, cleanup is retried, readers eventually release their handles,
and the scheduler continues selecting enabled operations. Permanent disk failures or indefinitely pinned readers can legitimately reject admission.
The suite proves bounded safety and observed progress for its schedules, not universal liveness or an exhaustive state-space proof.

Filesystem operations remain modeled assumptions here. The real adapter must preserve its completion fences and rename/metadata boundary.
A future worker adapter must run through this same core and extend pending-job/buffer ownership checks.
Do not maintain separate synchronous and asynchronous cache semantics.

## Ordinary completion and targeted lanes

Use Zig 0.16.0 from `.zigversion`:

```sh
zig build check
zig build unit
zig build sim
zig build tidy
zig build native
```

`check` includes formatting, policy, inline units, bounded simulation and compilation.
It does not open sockets, download tools, install services, run benchmarks or contact a client backend.
`native` is a separate real-OS lane. Run it for HTTP, file-adapter or executable changes.
It also runs the two existing client-proxy tests, which verify partial transfer injection and credential redaction.
The build graph owns compilation and caching. Shell scripts do not maintain a second compiler command graph.

For an ordinary change, run its focused lane while iterating and `check` before completion.
For cross-cutting runtime changes, run `check` plus `native`. Changes to the client boundary also require the Linux client lane.
Changes to recovery, publication, access or hostile-input handling require independent read-only review.
A source review is evidence about code, not proof that an unrun OS fault path works.

## Replay, debug control and snapshots

```sh
zig build explore -- 7 1000 reservation_released > capture.json
zig build explore -- 7 1000 slot_reused > reused.json
zig build explore -- 7 1000 stale_rejected > stale.json
zig build explore -- 7 1000 complete > complete.json
```

These are named stop predicates in one fixed cancellation/late-completion schedule.
The reservation-released capture still charges 58 bytes of garbage.
The slot-reused capture uses the next generation. The stale event must not advance the new upload.
The completed capture has zero reservations, 68 stored bytes and one rejected stale completion.

The random scheduler independently stops at the requested event prefix.
Rerun the same bookmark with prefix N+1 to advance one scheduler event from prefix N.
Every result includes source SHA-256, compiler, target, configuration, initial-state identifier,
scheduler version, seed and prefix. Failures emit the bookmark and return a nonzero exit status.
Save stdout/stderr for a failure. Do not retain only its seed.

For deeper local exploration, choose more events explicitly:

```sh
zig build explore -- 19 100000 > replay-19.json
```

The CLI rejects more than one million events in a run. This lane is not a mandatory pre-commit check.
Do not submit unbounded fuzzing to a shared host. No full state checkpoint restore or live process rollback exists.

`snapshots/cancel_reuse.json` is a manually reviewed semantic expectation.
There is no automatic snapshot-update command. A snapshot change needs an explanation of the changed invariant.
Reformatting private records is not a reason to change it.

## Linux client and benchmark reproduction

Use a disposable Linux x86-64 checkout of ripgrep 15.2.0 at
`e89fff89ac9af12e8d4ce9d5fd07beb408ca730f`. Required tools include an installed Rust 1.98.0 toolchain,
a C linker, Python 3.10+, Git, curl, tar, unzip and SHA-256 tools.
Copy this repository's `build.zig`, `.zigversion`, and both research directories into the fixture checkout.
Do not overwrite an unrelated working tree.

From that disposable fixture root:

```sh
INFRA_ARTIFACT_DIR="$PWD/stuva-evidence" bash research/executable-design/linux.sh
```

The script downloads checksum-pinned Zig, sccache and rclone binaries into the owned checkout.
It builds once, executes deterministic/native gates, and runs the released client and matched benchmark against that candidate binary.
No host package or service is installed. Listeners are temporary and loopback-only.
Set `STUVA_EXPERIMENT=client` or `STUVA_EXPERIMENT=bench` to select only that expensive experiment.
Tool setup remains shared with the original client fixture.

The benchmark uses 4 KiB, 1 MiB and 8 MiB objects at concurrency 1 and 8.
It records successful throughput, CPU seconds, RSS/high-water memory, response statuses and p50/p99 latency.
A separate 64 KiB workload exceeds the candidate's 16 MiB logical quota and metadata capacity.
The incumbent has no equivalent cache quota. Equal offered work is not equal capacity policy.
The inspection comparison starts two new processes with identical empty stores and upload workloads.
One run adds an inspection request after every upload. It reports response latency, CPU and total workload time.
The measured overhead includes extra client work and HTTP round trips, not just serialization. It is not zero.
No instrumentation measures Go heap allocations in rclone. Candidate allocator counts cover application-owned allocations only.

The original `cache-client/verify.py` preserves the incumbent experiment, including its exposed partial object.
It must not define candidate conformance. The candidate runner instead requires that interrupted data remain invisible.

## Exact-artifact checks

To qualify an already-built binary without rebuilding it:

```sh
python3 research/executable-design/test_server.py --binary /absolute/path/to/stuva-prototype
```

Record the binary SHA-256, source identity, compiler, OS and result alongside the evidence.
The Linux experiment records these identities and uses the same binary for native/client/benchmark observations.
This is an implemented artifact protocol check, not installation or release qualification.
A release needs a separately authorized disposable installation/service lane for the exact packaged artifact.
No service installer or published release exists yet.

## Evidence that remains outside this prototype

- Remote TLS, method-specific authorization, Unix-socket permissions and operator inspection access.
- Bounded worker scheduling, pending-buffer lifetime and responsiveness during a truly stalled file syscall.
- Injected native `readdir`, private-cleanup unlink and initial-envelope write errors. Their source fixes have independent review, but current native tests do not inject those paths. Eviction unlink failure and transmission EOF are covered.
- Power-loss durability, network filesystems, hostile local storage writers and general WebDAV clients.
- Multi-host networking, WAN effects, release/LTO builds and arbitrary fresh-worker cache-hit rates.

These limits must remain attached to claims. Neither simulator replay nor a clean review closes a missing native or deployment lane.
