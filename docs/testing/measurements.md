# Measurements and experiments

Fast GETs don't necessarily make a useful cache. These experiments look at both: HTTP serving costs
and reuse across changing build inputs. Matched uncached outputs keep a faster wrong answer from
counting as a win.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to choose checks. Its
[Linux preparation](../TESTING.md#run-linux-qualification) and
[run definitions](../TESTING.md#runs-suites-and-ci-lanes) apply throughout.

<a id="select-an-experiment"></a>

## Run an experiment

Use a fresh owned Linux x86-64 checkout and a new or empty output directory. Run commands from the
repository root. Each experiment runs the common checks once, then its full workload:

```sh
cargo xtask experiment history --output .build/history-results
cargo xtask experiment bench --output .build/bench-results
```

`history` includes trace conformance and the complete two-repetition build-history sweep. Allow more
than twenty minutes on a prepared machine. `bench` measures HTTP workloads.

Both remain recurring development measurements under the
[selected qualification scope](../TESTING.md#maintained-qualification-scope). Use history to decide
whether entry/byte limits and retention policy preserve reuse under changing inputs. Use bench to
compare transfer/worker, admission-pressure or inspection costs. State the changed policy and the
comparison before judging timings. Neither campaign has an automatic speed threshold or qualifies a
workload/release profile by itself. The existing full opt-in hosted request still runs both.

<a id="build-history-experiment"></a>
<a id="measure-retention-across-build-history"></a>

## Build-history retention

After the gates and trace conformance, `client_history.py` uses `ClientSuite` to build pinned
ripgrep 15.0.0, 15.1.0 and 15.2.0, then revisit the oldest revision. Eight unused compiler-cfg
variants create separate key churn. Revisiting old and new inputs and repeating the newest build
exposes retained and warm reuse.

<a id="run-matched-build-sequences"></a>

### Matched build sequences

An untimed trace records offered keys and sizes. Uncached builds provide each input's independent
executable hash and search-output reference. Direct runs repeat the sequence twice at 1 GiB and 16
MiB, reversing quota order on the second repetition. The server keeps its default 256 entries.

<a id="interpret-the-retention-records"></a>

### Retention records and limits

Read each run's `results.json` for build times, client statistics and executable hashes. Its
`history.json` links each build name to the independently observed store snapshot. Only the
reference trace retains a workload description for each step. Direct runs reuse that description in
the configured input order instead of saving another copy. Uncached output controls live in
`controls/results.json`.

The sweep derives first-seen/reused keys, requested resident keys, namespace losses and retained
bytes from these observations. It prints those summaries alongside cache hits, misses and write
errors. In an assembled run, they appear in `history-sweep.log`. The verifier reads the canonical
records, not the printed summaries. Build results, per-step inputs and cache statistics are not
embedded again in history records. Shared inputs remain in `history-identity.json`.

Filesystem observations run outside timing. Because they read bodies, they warm pages between steps.
Offered keys include unsuccessful probes, and metadata counts include the startup probe. A
before/after namespace comparison doesn't count every eviction that occurred during a build. The
synthetic churn isn't an estimate of ordinary team activity.

Every build must match its own uncached control. A valid envelope alone says nothing about compiler
correctness. `history/history-completed.json` appears only when all controls and runs pass. Its
`schema_version: 1` identifies this observation layout. Older history results need their matching
source revision's verifier, without converting the retained files. The experiment distinguishes
retention loss from failed writes for this history. It doesn't predict arbitrary fresh-worker hit
rates or production latency tails.

## Matching-path Myran pilot

This is a finite, pinned investigation, not recurring Myran compatibility qualification. Its
recorded result informs the paused build-profile decision. Retain the current reproducer and
historical observations, but do not chase Myran/compiler versions or larger capacities without
explicitly reopening that question and redeclaring inputs and acceptance. No standalone saved-file
verifier or Myran CI integration is selected.

This opt-in Linux experiment compares an uncached clean build, a fresh local sccache and a shared
Kuna store on successive workers. Supply a pristine Myran source export with its lockfile. The
current pilot requires Myran's Rust 1.96.1 compiler, sccache 0.18.0 with WebDAV, Node.js 22+ and
Python 3.10+. Prepare Kuna and the pinned client through the
[client/reuse run](client-qualification.md#released-client-modes), which also retains ripgrep as a
controlled reference. Myran's own setup prepares its contributor tools. The copied export gets
fresh, indexless Git metadata because Myran's CI discovers maintained Python with `git ls-files`. It
needs no source commit or shared repository configuration.

Choose one absent runner path on owned ext4 scratch and use that exact absolute path on both
workers. Check the backing SSD and available bytes/inodes first. `findmnt` is required for the
filesystem preflight. Do not put targets on tmpfs, where retained compiler outputs can consume the
runner's memory budget and turn a build timing into a reclaim-pressure measurement. The pilot
records initial physical availability in `filesystem.json`. This is not a physical quota or headroom
proof for a larger logical cache. Keep the supplied source and evidence outside the runner root.
After preparing the tools and setting `SCCACHE_BINARY` and `KUNA_BINARY`, run from the Kuna root:

```sh
PYTHONPATH=tests python3 -m kuna_tooling.myran_runner \
  --source /path/to/pristine-myran \
  --runner-root /path/to/owned-ext4/kuna-myran-pilot \
  --output /path/to/worker-a-results
```

Wait for successful worker A completion and retirement before starting worker B in a separate job.
Transfer only A's completed results, including `store-compile` and `store-ci`, to B. Repeat the
command with a new output directory and `--seed /path/to/worker-a-results`. Neither Cargo targets
nor sccache client state may cross workers. The runner path is exclusively created, removed on
success and retained on failure for retirement triage. Never delete or adopt an existing runner
directory to force a rerun.

The pilot disables incremental compilation in every control. Each worker builds the base debug
profile and a declared `-C debuginfo=1` variant. Every trial removes its target first and compares
its rlib, metadata, dep-info and Myran executable hashes with that worker's matching uncached
control. The executable also needs expected help output. Full CI trials run Myran's unchanged
formatting, Python, Clippy, documentation and Rust test gate. They use a different store from
compilation-only trials, so the latter cannot supply same-job hits to the CI timing.

Start with `identity.json`, the per-trial JSON/logs, shared-mode `http.jsonl` and `completed.json`.
Identity records the source inventory, compiler/client/server identities, flags, paths, worker ID,
limits and exploratory usefulness criteria before measurement. Trials retain command wall time and
startup/statistics/retirement-inclusive service time separately. Setup and dependency-fetch costs
live under `preparation/`. Compilation-only time includes linking and build scripts. It is not an
isolated cacheable-compiler or linker timer. The actual CI timer also includes checks and tests.

Successful completion establishes output controls and execution, not a performance win. Compare B's
cacheable requests and keys with A's successful uploads, not A's same-job warmth. Interpret object
counts and bytes from the observed store, not offered-key counts. The two variants are a declared
pilot useful set, not ordinary team demand. One worker pair is exploratory, not a tail-latency or
performance qualification.

The recorded pilot reused 108 of 108 eligible compilations per variant, with exploratory
compilation-only savings of 42–45%. Full CI showed no speedup at 256 entries and 1 GiB. Neither 512
entries at 1 GiB nor a larger capacity is qualified by that result.

This matching-path loopback reproduction establishes neither cross-host access, installed service,
whole-build outage behavior nor arbitrary checkout-root portability. The
[workflow feasibility decision](../DESIGN.md#workflow-feasibility-decision) explains why profile and
capacity qualification is paused. No Myran CI workflow or native gate is changed.

<a id="benchmark-workloads-and-outcomes"></a>
<a id="measure-http-workloads"></a>

## HTTP workloads

`kuna_tooling.benchmark` sends closed-loop batches, with at most one request per worker. The whole
batch must finish before the next starts. A slow request therefore reduces the offered rate too.
Each key has its own independently expected value. The sequence runs three times in fresh stores,
with `KUNA_BENCH_REPETITIONS` allowing 1 through 5 repetitions.

### Workload matrix

The workloads exercise different costs:

- **Transfer:** PUT/GET of 4 KiB, 1 MiB and 8 MiB values at concurrency 1 and 8.
- **Hot set:** 128 operations over 16 keys, including repeated PUT and GET.
- **Cold-page advice:** GET after syncing owned files and requesting `POSIX_FADV_DONTNEED`.
- **Pressure:** 64 KiB objects beyond the 16 MiB quota and metadata capacity.
- **Inspection pair:** matched empty-store pressure on fresh servers, with and without inspection
  after every PUT.

Transfer windows share a store within a repetition. A first offered value isn't necessarily newly
stored. Records keep cardinality, size distribution, unique payload bytes and offered reuse/
replacement counts so that distinction remains visible.

<a id="separate-successes-misses-and-rejections"></a>

### Outcome classification

Count a PUT as successful only on HTTP 201. A successful GET requires HTTP 200 and the expected
length and digest. Keep GET 404 misses and explicit rejections separate. Errors and timeouts have
their own latency groups, with null percentiles for empty groups.

Every offered operation in a healthy window must succeed. Report offered, admitted and successful
work separately. Rejecting quickly is not successful throughput.

Confirmed admission is only a lower bound. Success proves admission, and an explicit rejection
proves rejection. Other responses can leave admission unknown. A 507 may also report a later storage
failure. Only the exact `upload rejected` body establishes pre-admission rejection. Use responses,
not server counters, to classify the outcome.

Offline `tests/test_benchmark.py` checks the status inventory, lengths, same-length wrong bodies,
swapped keys, streaming, hashing and outcome accounting as part of `ci`.

<a id="backend-comparison"></a>
<a id="early-competitive-comparison"></a>
<a id="compare-cache-backends"></a>

<a id="prepare-matched-runs"></a>
<a id="prepare-the-baseline-and-candidate"></a>
<a id="understand-the-reference-backends"></a>
<a id="run-the-measured-workloads"></a>
<a id="keep-budgets-and-guarantees-attached-to-results"></a>
<a id="read-the-result-files"></a>
<a id="comparison-results"></a>
<a id="reference-backends-and-integrity-checks"></a>
<a id="comparison-workloads"></a>
<a id="budget-and-guarantee-differences"></a>
<a id="comparison-criteria-and-limits"></a>
<a id="choose-criteria-before-judging-a-candidate"></a>

## Backend comparisons

Backend-comparison commands and qualification are retired. Maintaining the Dufs and Redis profiles,
including their provisioning, authentication and lifecycle checks, is outside the current tooling
scope. HTTP and build-history measurements remain maintained development tools. They do not replace
the comparison's exploratory large-resident, mixed-churn or restart measurements.

Historical results retain their original meaning. Use their matching source revision's commands and
verifier without converting the saved files. A completed comparison established that its
measurements and value checks ran, not an overall speed or resource advantage for Kuna. Future
comparisons need current backend profiles and explicitly chosen workloads, budgets and acceptance
criteria.

<a id="reading-measurements"></a>
<a id="interpret-timing-and-memory-measurements"></a>

## Measurement interpretation

<a id="read-the-timing-boundaries"></a>

### Timing boundaries

Each timing group covers different work:

- **Client build time** includes Cargo/compiler work after sccache starts. It excludes target
  removal, output checks, stats settlement and shutdown. That timer cannot establish the whole-build
  outage allowance, which also counts startup and the other costs described above.
- **Transfer time** includes connection setup, HTTP, streaming, client hashing/validation and Python
  threads.
- **Preparation** happens before transfer timing: payloads, expected digests and GET population.
  Report preparation time and retained bytes separately.
- **Inspection pair** measures extra client work and HTTP round trips, not serialization alone.

<a id="interpret-sampled-process-metrics"></a>

### Sampled process metrics

Resource records include process CPU, RSS and lifetime high-water memory. Reaped compiler-child CPU
is separate from sccache CPU. Command/sccache process trees are sampled every 50 ms, including in
direct mode. Adding their RSS can double-count shared pages, while sampling can miss short peaks.
`/proc` CPU uses clock ticks that distort short windows.

Client CPU and worker occupancy help explain load, but neither identifies a server bottleneck on its
own. Per-object traces are available only in trace mode.

<a id="separate-allocation-counts-and-page-cache-state"></a>

### Allocation counts and page-cache state

Rust allocation deltas omit libc, stacks, kernel buffers and page cache. Populated GETs are likely
warm. `DONTNEED` asks the kernel to evict pages without checking that it did. There is no global
page flush, and restarting the process doesn't make the files cold. Short samples don't establish
production-tail latency.

<a id="record-the-conditions-behind-a-measurement"></a>

### Measurement conditions

Keep configuration and executable digests with source identity, CPU affinity/governor, mounts, cache
conditions, build jobs and target freshness. Compare repeated, matched workloads. Time direct mode
and use trace mode for protocol and fault checks, accounting for observation cost. Otherwise the
apparent server limit may be the client or proxy.

Loopback results apply to those recorded conditions. A remote deployment needs its own run.
