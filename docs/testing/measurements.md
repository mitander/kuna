# Measurements and experiments

The maintained HTTP benchmark measures transfer, pressure and inspection costs with independently
expected bytes. Earlier compiler-key retention and backend comparisons remain source-bound
historical evidence, not current qualification campaigns.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to choose checks. Its
[Linux preparation](../TESTING.md#run-linux-qualification) and
[run definitions](../TESTING.md#runs-suites-and-ci-lanes) apply throughout.

<a id="select-an-experiment"></a>

## Run an experiment

Use a fresh owned Linux x86-64 checkout and a new or empty output directory. Run commands from the
repository root. The HTTP experiment runs the common checks once, then its full workload:

```sh
cargo xtask experiment bench --output .build/bench-results
```

`bench` remains a recurring development measurement under the
[selected qualification scope](../TESTING.md#maintained-qualification-scope). Use it to compare
transfer/worker, admission-pressure or inspection costs. State the changed policy and comparison
before judging timings. It has no automatic speed threshold and does not qualify a workload/release
profile by itself. A full opt-in hosted request runs the client journey and this benchmark.

<a id="build-history-experiment"></a>
<a id="measure-retention-across-build-history"></a>

<a id="build-history-retention"></a>
<a id="run-matched-build-sequences"></a>
<a id="interpret-the-retention-records"></a>
<a id="retention-records-and-limits"></a>

## Retired build-history campaign

The pinned ripgrep sweep, its producer, history-specific saved-file verifier and hosted lane are
retired. There is no current `experiment history` command or replacement wrapper. The sweep used
ripgrep 15.0.0, 15.1.0 and 15.2.0, revisits and eight unused cfg variants at fixed byte and entry
limits. That answered a particular compiler-key retention question, not universal cache correctness
or representative team activity. Retirement withdraws ongoing reproduction across those releases.
Native retention checks, generated churn and the HTTP benchmark do not reproduce that finding.
Future useful-capacity or retention claims still need an explicitly selected representative workload
with matched controls and declared budgets and acceptance.

Keep original results, source identities and command outcomes unchanged. The final observation
layout kept each build once in `results.json`, linked ordered history steps to independent store
snapshots and shared the reference trace's workload descriptions. Its history completion record used
schema version 1. Use the producing revision's instructions and verifier for those records, not the
current command. Do not convert old records or revive a decoder merely to keep historical evidence
current. Source inspection of that canonical layout does not establish that a historical
qualification command completed. Retirement does not turn missing evidence into a pass.

Client and protected-route qualification retain their output, trace and store observers and
client/backend retirement. A future client/profile change no longer needs the multi-release pins and
revision switching, synthetic history inputs, history serialization/acceptance fixtures or history
hosted-lane dispatch. Server publication, recovery and physical settlement checks remain unchanged.

## Matching-path Myran pilot

The completed matching-path Myran pilot is retired. Its paired-worker export/seed workflow,
commands, provisioning, trial/identity/completion producers and exclusive cleanup controls are no
longer maintained. This deliberately withdraws ongoing reproduction against changed environments.
Reopening needs a selected question, inputs and acceptance, not an automatic Myran/compiler upgrade.

Historical results remain tied to their producing source and raw observations. Use that source's
instructions for reproduction without converting evidence or rewriting its source manifest. No
standalone saved-file verifier existed for this pilot, and no new one replaces its executing
observers. Keep the recorded command outcome with identities, trial logs, traces and store
inventories. The shared client fixtures, output controls and process retirement remain with retained
client/access/measurement consumers.

The pinned Linux pilot used Myran's Rust 1.96.1 compiler, sccache 0.18.0, owned ext4 scratch and the
same absolute runner path on successive workers. Only a settled cache store crossed workers, not
Cargo targets or client state. Each worker's base and `-C debuginfo=1` trials disabled incremental
compilation and compared fresh compiler artifacts and executable output with its own uncached
control. Compilation-only and full-CI trials had separate stores. Timings included client startup,
statistics and retirement, but excluded independent store/artifact inspection. These controls do not
establish arbitrary checkout-root portability or a performance win from mere completion.

The recorded pilot reused 108 of 108 eligible compilations per variant, with exploratory
compilation-only savings of 42–45%. Full CI showed no speedup at 256 entries and 1 GiB. Neither 512
entries at 1 GiB nor a larger capacity is qualified by that result.

This historical matching-path loopback result establishes neither cross-host access, installed
service, whole-build outage behavior nor arbitrary checkout-root portability. The
[workflow feasibility decision](../DESIGN.md#workflow-feasibility-decision) explains why profile and
capacity qualification is paused. Myran's own CI and native gates are unchanged.

<a id="benchmark-workloads-and-outcomes"></a>
<a id="measure-http-workloads"></a>

## HTTP workloads

`kuna_tooling.benchmark` sends closed-loop batches, with at most one request per worker. The whole
batch must finish before the next starts. A slow request therefore reduces the offered rate too.
Each key has its own independently expected value. The sequence runs three times in fresh stores,
with `KUNA_BENCH_REPETITIONS` allowing 1 through 5 repetitions. After daemon retirement, the
command's independent observer checks the actual repetition and window inventories, cardinalities,
accounting and healthy progress before writing completion. `benchmark.json` remains structured
measurement output, not a second acceptance input for the outer runner.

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

Offline `tests/offline/test_benchmark.py` checks the status inventory, lengths, same-length wrong
bodies, swapped keys, streaming, hashing and outcome accounting as part of `ci`.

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
scope. HTTP measurements remain a maintained development tool. They do not replace the comparison's
exploratory large-resident, mixed-churn or restart measurements.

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

The HTTP benchmark retains process CPU, RSS and lifetime high-water observations. `/proc` CPU uses
clock ticks that distort short windows. These measurements and worker occupancy can help explain
load, but do not identify a server bottleneck on their own.

Client qualification no longer samples command/sccache process trees or attributes compiler-child
CPU. Its command elapsed times and HTTP traces remain diagnostic observations, not a maintained
client-performance comparison. A new client-performance claim needs a selected experiment with
matched inputs and explicit observation costs.

<a id="separate-allocation-counts-and-page-cache-state"></a>

### Allocation counts and page-cache state

Rust allocation deltas omit libc, stacks, kernel buffers and page cache. Each fresh benchmark daemon
retains its initial and final captures, including on allocation-check failure. The check uses
[DESIGN's runtime allowance](../DESIGN.md#current-memory-accounting): at most four cached worker
channel-wait allocations and 256 requested bytes across the daemon's entire workload, not per
operation or window. Growth beyond either bound fails the run.

Populated GETs are likely warm. `DONTNEED` asks the kernel to evict pages without checking that it
did. There is no global page flush, and restarting the process doesn't make the files cold. Short
samples don't establish production-tail latency.

<a id="record-the-conditions-behind-a-measurement"></a>

### Measurement conditions

Keep configuration and executable digests with source identity, CPU affinity/governor, mounts, cache
conditions, build jobs and target freshness. Compare repeated, matched measurement workloads and
account for observation cost. Client qualification uses an instrumented route and does not establish
uninstrumented build performance. Otherwise the apparent server limit may be the client or proxy.

Loopback results apply to those recorded conditions. A remote deployment needs its own run.
