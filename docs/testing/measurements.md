# Measurements and experiments

What do the workloads measure, and which comparisons are justified by their results? This reference
covers build history, HTTP workloads, backend comparisons and measurement interpretation. Use the
[testing guide](../TESTING.md#required-checks-for-a-change) to choose checks. Its
[Linux preparation](../TESTING.md#run-linux-qualification) and
[run definitions](../TESTING.md#runs-suites-and-ci-lanes) apply throughout.

<a id="select-an-experiment"></a>

## Run an experiment

Use a fresh owned Linux x86-64 checkout and a new or empty output directory. Run commands from the
repository root. Each experiment runs the common checks once, then its full workload:

```sh
cargo xtask experiment history --output .build/history-results
cargo xtask experiment bench --output .build/bench-results
cargo xtask experiment comparison-baseline --output .build/baseline-results
```

`history` includes trace conformance and the complete two-repetition build-history sweep. Allow more
than twenty minutes on a prepared machine. `bench` measures HTTP workloads. `comparison-all` adds
Kuna to the backend comparison. For comparison, retained-evidence verification checks only
completion and source/binary identity, not measurement contents. Its report states that limit.

<a id="build-history-experiment"></a>
<a id="measure-retention-across-build-history"></a>

## Build-history retention

Run `cargo xtask experiment history --output DIR` with a new output directory to see how retention
changes across builds. After the gates and trace conformance, `client_history.py` uses `ClientSuite`
to build pinned ripgrep 15.0.0, 15.1.0 and 15.2.0, then revisit the oldest revision. Eight unused
compiler-cfg variants create separate key churn. Revisiting old and new inputs and repeating the
newest build exposes retained and warm reuse.

<a id="run-matched-build-sequences"></a>

### Matched build sequences

An untimed trace records offered keys and sizes. Uncached builds provide each input's independent
executable hash and search-output reference. Direct runs repeat the sequence twice at 1 GiB and 16
MiB, reversing quota order on the second repetition. The server keeps its default 256 entries.

<a id="interpret-the-retention-records"></a>

### Retention records and limits

`history.json` follows first-seen/reused keys, requested resident keys, namespace losses, retained
bytes, hits, write failures and build time. Filesystem observations run outside timing. Because they
read bodies, they warm pages between steps.

Offered keys include unsuccessful probes, and metadata counts include the startup probe. A
before/after namespace comparison doesn't count every eviction that occurred during a build. The
synthetic churn isn't an estimate of ordinary team activity.

Every build must match its own uncached control. A valid envelope alone says nothing about compiler
correctness. `history/history-completed.json` appears only when all controls and runs pass. The
experiment distinguishes retention loss from failed writes for this history. It doesn't predict
arbitrary fresh-worker hit rates or production latency tails.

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

## Backend comparisons

The comparison measures successful work, latency under pressure, retention, recovery and resource
costs against stated workloads and budgets. Use it to identify where server resources go and whether
those costs provide useful cache service. Compare complete workloads rather than isolated latency or
memory figures.

<a id="prepare-matched-runs"></a>

### Prepare the baseline and candidate

Run the baseline before choosing numerical objectives or inspecting candidate results. As in other
Linux experiments, preparation runs CI, native checks and exact-binary replay, then prepares pinned
ripgrep, its compiler/dependencies and released sccache:

```sh
cargo xtask experiment comparison-baseline --output .build/comparison-baseline
```

For the matched candidate run, use a fresh owned checkout and artifact directory and replace
`comparison-baseline` with `comparison-all`. Setup downloads tools locally and builds Redis with the
host C compiler and `make`. It never installs a service.

Use local ext4 storage. Temporary stores live in the prepared checkout, not `/tmp`, which may be
tmpfs. Only the sccache socket uses a short temporary runtime path to fit Linux's Unix-socket name
limit. Every listener binds loopback. Generated Dufs and Redis credentials stay out of retained
configuration and traces.

<a id="understand-the-reference-backends"></a>

### Reference backends and integrity checks

`kuna_tooling.comparison` shares `ClientSuite`, the transfer observer and independent compiler
output controls. The reference profiles are:

- Released Dufs 0.47.0.
- Redis 8.10.2 with `maxmemory 64mb`, `allkeys-lru`, the libc allocator and persistence disabled.
- Worker-local sccache with a 1-GiB budget.
- No cache.

Setup pins archive digests and keeps executable digests and binaries. Stock nginx DAV lacks
PROPFIND, so it cannot substitute for this client. A DAV extension would need separate
qualification. Rclone supplies historical evidence, not a current matched result.

Before direct timing, the Dufs trace checks Basic authentication, probe/fanout paths, collection
requests and complete GET values against observed uploads. It also requires 33 warm compiler hits,
restart, invalid-source rejection and one-probe runtime fallback/startup absence. Separate
interrupted-upload and stored-byte-corruption checks expose the baseline's integrity contract. They
don't establish a whole-build outage bound.

<a id="run-the-measured-workloads"></a>

### Comparison workloads

Direct comparison uses two allowed CPUs and three repetitions. The second reverses backend build
order. Within each repetition, uncached control and population/warm builds share one worker/target
path. Every cached executable must match its own uncached hash and search-output check. Before
timing, the fixture checks Redis configuration paths containing whitespace, quotes, escapes and
Unicode against the running server. Direct timing has no trace proxy.

HTTP exploration measures:

- 1,024 and 16,384 resident 4-KiB objects, with explicit Kuna entry capacity and a 1-GiB logical
  budget. These are exploratory counts, not a supported team-capacity claim.
- GET/PUT of 4 KiB, 1 MiB and 8 MiB at concurrency 1/8, with owned-file DONTNEED advice. Every
  offered healthy transfer operation must succeed, including complete expected GET values.
- A 240-object, 64-KiB initial set, then 128 new PUTs interleaved with 128 GETs in batches of eight.
  Kuna has a 16-MiB logical budget and 512 entry slots, making bytes rather than tiny metadata
  capacity the source of pressure. Post-window GETs measure retention without server counters.
- Populated process RSS and high-water memory, server/client CPU, body bytes and allocated blocks.
- Killed-process restart time through process stop/start and a verified retained GET. This isn't a
  cold-page measurement.

Scale/recovery observers allow 3,000 readiness polls, about 30 seconds plus I/O waits. That is an
observer bound, not a change to the server deadline or a selected performance target. Completed
windows stay recorded even if restart fails.

<a id="keep-budgets-and-guarantees-attached-to-results"></a>

### Budget and guarantee differences

Dufs has no integrated quota or eviction, so churn can grow its store beyond 16 MiB and retain more
values. That isn't equal-budget efficiency. A cleanup process would have costs of its own. Redis's
memory budget isn't a file-cache disk budget, and this no-persistence profile loses data on restart.
Dufs also lacks Kuna's verification-before-200 pass.

Keep those differences beside the timings. Any future deployed comparison must include the required
proxy and cleanup processes.

<a id="read-the-result-files"></a>

### Comparison results

Look under `comparison/` for `identity.json`, `dufs-qualification/qualification.json`,
`build-N/*/results.json`, `dufs/repeat-N/resident-COUNT.json`, `dufs/repeat-N/churn.json` and the
corresponding Kuna paths. Windows retain separate success, miss, rejection, error and timeout
latencies. `comparison/comparison-completed.json` records selected phase and repetition counts.
Require actual command success, the completion record and a passed run summary.

A passing run means the measurements and value checks completed. It doesn't establish a comparative
win. No overall speed or resource advantage over existing backends has been demonstrated. For this
suite, the retained-evidence verifier checks completion and source/binary identity only. It reports
`completion_and_identity_only`, not verification of the retained measurement records.

<a id="choose-criteria-before-judging-a-candidate"></a>

### Comparison criteria and limits

Choose workloads, resource budgets, numerical objectives and regression limits from baseline
observations before judging a candidate. Include successful work, read/write tail latency, useful
retention, recovery and resource use. Reconsider the scorecard when the workload changes materially.

RSS excludes page cache and the client. Identity records describe cgroup and mount conditions, not a
per-server RAM cap. Closed-loop Python, hashing and thread costs, two allowed CPUs and short windows
limit throughput and tail interpretation. HTTP hits and same-root compiler hit counts prove neither
fresh-worker reuse nor seconds saved.

These source-built loopback runs don't time or qualify the installed first-run journey. The
[adoption target](../TESTING.md#first-verified-reuse) includes downloading and configuring the
service.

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
