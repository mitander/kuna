# Executable design results

The prototype demonstrates bounded application memory, complete-value publication and useful failure inspection.
It is not uniformly faster than rclone. Its serial verification/read path is substantially slower for large downloads.
That tradeoff is visible before worker integration or optimization.

## What ran

Qualification date: **2026-10-16**. Linux x86-64, Debian 13.5, kernel `6.12.48+deb13-amd64`, eight logical CPUs.
Zig 0.16.0 `ReleaseSafe`, Rust 1.98.0, sccache 0.18.0, rclone 1.75.2 and Python 3.13.5.
The fixture is ripgrep 15.2.0 at `e89fff89ac9af12e8d4ce9d5fd07beb408ca730f`.

The final Linux run passed deterministic checks, real-socket/filesystem tests, released-client conformance and matched benchmarks.
The native tests include an actual failed eviction unlink and an EOF after a verified GET header.
They require retained accounting and visible failure metadata, not merely an unsuccessful request.
macOS arm64 also executed the deterministic and native lanes. It did not execute the released-client experiment.
For seed 7 and 1,000 events, the semantic simulation result matched between these two platforms.
That observation is not a general cross-compiler replay guarantee.

Source and artifact identities:

- Replay source SHA-256: `dbc98f90955a6599854fffdf9445e7c4105d0157f83dc7272084b7688794beed`.
- Linux candidate binary SHA-256: `cfb5daf53aeb3311f3c6bca5388cc0ae46adb5337a0b82a12064d1237279fb98`.
- [Per-file source hashes](evidence/source-sha256.txt) include the shared client harness and match the current executable/test sources.
- [Structured summary](evidence/summary.json), [complete benchmark matrix](evidence/benchmark.json), and [replay capture](evidence/replay.json).

The build graph compiled one candidate artifact for native checks, the client and benchmarks.
The [reproduction procedure](../../docs/TESTING.md#linux-client-and-benchmark-reproduction) pins downloads and fixture identity.
The summary intentionally omits machine-local command paths. Full execution logs are retained outside the source tree.

## Released-client result

All five clean builds produced the same executable SHA-256:
`f3a86c57c1ec925b4bb0e147f235b7088d417cdae7b9269c84d77e89943c96a9`.
The shared harness also checked the executable's search output.

| Phase | Seconds | Rust hits | Rust misses |
| --- | ---: | ---: | ---: |
| Cache disabled | 15.16 | 0 | 0 |
| Empty candidate, populate | 14.63 | 0 | 33 |
| Stable-path clean rebuild | 4.95 | 33 | 0 |
| Kill/restart with retained storage | 4.92 | 33 | 0 |
| Restart with empty storage | 14.75 | 0 | 33 |

An interrupted upload remained invisible. The compiler still produced its output, a repaired upload succeeded,
and the next probe hit with the same artifact hash. Changed invalid Rust produced compiler diagnostic `E0425`,
no cache hit and no output artifact. Runtime backend loss fell back to local compilation.
Starting sccache against an absent backend failed with exit code 2, consistent with the original client study.

The candidate needed `getlastmodified` in its collection PROPFIND response for the released OpenDAL client.
A generic HTTP 207 was not sufficient. XML-property assertions and real-client hit/write-error assertions now protect that boundary.

These are stable-path clean-build results. They do not establish hit rates for incremental editing, arbitrary fresh workers,
other compilers, multiple hosts or a protected remote deployment.

## Memory and allocation observations

The candidate reported **four application allocations, totaling 1,216,560 requested bytes**, after population,
interruption, pressure and repeated inspection. There was no observed application-allocator growth in these workloads.
This excludes libc/runtime bookkeeping, stacks, kernel buffers and filesystem page cache.

Candidate resident high-water memory was about **4.6–4.7 MiB** across the matrix.
rclone's was about **79–133 MiB** in the healthy sequence and **111 MiB** in its separate pressure process.
This is a measured process comparison, not a claim about rclone heap allocations or equivalent feature sets.

Under a 16 MiB logical quota, 384 uploads of 64 KiB all returned 201.
The final candidate capture held 16,723,920 charged bytes and zero reservations.
Its 129 admission rejections were internal attempts followed by successful eviction/retry, not 129 failed HTTP requests.
Physical filesystem allocation remains outside this logical quota.

## Matched server workloads

Both servers ran on the same host over loopback, without TLS or authentication, against new local temporary stores.
Object sizes were 4 KiB, 1 MiB and 8 MiB at concurrency 1 and 8.
The benchmark materialized rclone's parent directories before starting its directory cache, outside timed work.
GET preparation and directory setup were not timed. Filesystem caches were not flushed.

Selected observations below are approximate. The JSON retains all sizes, concurrency levels, methods, statuses,
CPU seconds, RSS/high-water memory and p50/p99 latency. It does not retain individual request timings.

| Workload | Candidate / rclone MiB/s | Candidate / rclone CPU seconds | Candidate / rclone p99 ms |
| --- | ---: | ---: | ---: |
| 4 KiB PUT, concurrency 8 | 19 / 14 | 0.01 / 0.04 | 2.46 / 4.74 |
| 1 MiB PUT, concurrency 8 | 233 / 708 | 0.14 / 0.18 | 38.02 / 20.37 |
| 8 MiB GET, concurrency 8 | 264 / 1,129 | 0.49 / 0.15 | 242.04 / 88.71 |
| 64 KiB PUT, concurrency 8, pressure | 176 / 112 | 0.13 / 0.30 | 3.43 / 60.20 |

The pressure row offers the same 384-object workload. Only the candidate enforces the 16 MiB cache quota.
The incumbent is therefore a matched offered-work baseline, not an equivalent eviction implementation.
Healthy rows all succeeded. CPU counters have clock-tick granularity, so small workloads can report zero CPU seconds.
The larger-object rows have only 16 or 32 operations. Their p99 is near the maximum, not a production tail estimate.
CPU model, clock policy and background host activity were not controlled. These short runs establish a baseline, not a capacity promise.

The candidate's bounded memory and pressure behavior justify retaining the design.
Its verification pass, reread and synchronous disk scheduling explain a concrete cost to address or consciously accept.
Do not infer an across-the-board performance advantage from small-object or pressure results.

## Inspection cost

Two fresh candidate processes received identical 384-object, 64 KiB upload workloads at concurrency 8.
One added an inspection request after every upload:

| Variant | Total seconds | MiB/s | CPU seconds | PUT p99 ms |
| --- | ---: | ---: | ---: | ---: |
| Without inspection | 0.1316 | 182 | 0.12 | 3.14 |
| Inspection after each upload | 0.1676 | 143 | 0.14 | 7.10 |

All uploads and inspections succeeded. Inspection response p99 was **2.52 ms**.
The extra requests increased total workload time by about **27%**. This includes client work and network round trips,
not just serialization. Application allocations remained at four. A const capture is not free of timing impact.

## Gate cost and review disposition

The Linux ordinary-check wrapper took **33.01 seconds with a fresh project cache** and **0.453 seconds warm**.
It runs `zig build check`, two identical replay commands and shell syntax checks.
The native candidate scenarios took 11.45 seconds on Linux, including the deliberately backpressured EOF injection.
The existing proxy checks took 1.01 seconds. These OS tests remain outside the ordinary pure gate.

Independent source reviews found and prompted fixes for cleanup ownership, directory enumeration errors,
reader-oracle correspondence, missing semantic schedule coverage, concealed stdlib aliases and missing I/O diagnostics.
The final source review confirmed the substantive fixes and the bounded encoder/replay contract.
Its remaining stale eviction-bound comment was corrected before final Linux qualification.
Review is separate from runtime evidence. Native `readdir`, private-cleanup unlink and initial-envelope-write fault injection remain unqualified.

## Bootstrap disposition

Retain the core, protocol profile, independent model, semantic snapshot, inline properties, stdx/tidy registry,
build lanes and existing client fixture. Do not start a second cache implementation or client harness.
Promote accepted code into the maintained source layout during bootstrap.
Replace the synchronous scheduling seam with the selected bounded worker/fence adapter during daemon integration,
then remove the superseded adapter from the maintained runtime.

The [design](../../docs/DESIGN.md) owns worker budgets, publication ordering and the selected Caddy/TLS/access boundary.
None of this evidence qualifies service installation, remote authorization, Unix-socket deployment, power-loss persistence,
network filesystems, hostile local storage writers or a packaged release. Those remain explicit integration outcomes, not implicit successes.
