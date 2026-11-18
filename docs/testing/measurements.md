# Measurements and experiments

The HTTP benchmark measures transfer, pressure and inspection costs with independently expected
bytes.

Use the [testing guide](../TESTING.md#required-checks-for-a-change) to choose checks. Follow its
[Linux preparation](../TESTING.md#run-linux-qualification) before running an experiment.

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

## Run the sustained capacity trial

Use the
[fixed qualification criteria](artifact-qualification.md#standalone-final-qualification-criteria)
for this run, not the exploratory baseline below. On the selected Debian guest, prepare the
protected tools as below and use a fresh results directory:

```sh
KUNA_BENCH_STANDALONE=capacity cargo xtask experiment bench --output .build/capacity-results
```

The extension runs after the ordinary benchmark. Allow the full 90 minutes **in addition** to
preparation and ordinary checks. Retain host evidence for the SSD backing and the guest's exact
2-GiB RAM limit. An ordinary Linux benchmark host does not establish those conditions.

To diagnose a failing candidate without rerunning preparation, use a matching prepared executable
and source manifest in the same guest:

```sh
KUNA_BINARY=/absolute/prepared/kuna KUNA_SOURCE_MANIFEST=/absolute/prepared/source-sha256.txt \
KUNA_ARTIFACT_DIR=/absolute/new-results KUNA_BENCH_STANDALONE=capacity \
PYTHONPATH=tests python3 -m kuna_tooling.benchmark
```

This is not a substitute for a passing native gate. Run unprivileged so the fixture can temporarily
deny unlink in its own store. Provision 2.25 GiB free and 2,000 inodes before population. Steady
samples reserve a 256-MiB margin above the 1-GiB floor for writes between samples. This assumes no
unrelated writers.

The [runner](../../tests/kuna_tooling/benchmark_capacity.py) uses the baseline's fixture and byte
checks. Its byte-pressure seed is 124 × 8 MiB plus one value each of 1 MiB, 64 KiB and 4 KiB. Its
entry-pressure seed is 256 × 64 KiB. These are separate from the exploratory baseline's 240-object
mixed population. Each of the six windows offers its declared PUTs and GETs on half-second slots.
Late offers, wrong bytes and missing round samples fail rather than reducing the load. Each
`capacity-*.json` records the attempted trial, including work up to failure. A per-trial file isn't
a pass: require a successful exit and benchmark completion after all fixtures retire.

Run the [protected transport suite](service-qualification.md#transport-and-roles) with the same Kuna
binary, nginx binary and template for absent upstream, incomplete delivery and lost replies. Match
its `kuna_sha256`, `proxy_sha256` and `config_sha256` to the executable, nginx and template hashes
in `capacity-identity.json`. The benchmark marker does not cover that separate suite. Neither the
small retention regression nor the exploratory baseline qualifies sustained capacity.

### Sustained trial result

With publication-order eviction, the tested standalone profile passed on a Debian 13 x86-64 guest
with two vCPUs, 2 GiB RAM, no swap and SSD-backed ext4. All 7,200 steady operations and all 96 final
retention reads returned the expected outcomes and bytes. Nine process-crash restarts preserved the
settled files and index. Before any fresh write, all 1,752 reads of recovered values returned their
expected bytes. The protected transport suite also passed all 13 cases on matching inputs.

Across the six windows, the highest successful GET p99 was 1.049 s and PUT p99 was 0.456 s. The
slowest successful steady operation took 1.303 s. Peak window-average CPU was 0.745 cores and summed
RSS high-water stayed below 15 MiB. The slowest protected inspection took 0.503 s. This result
covers this workload on this guest, not a host minimum, installed service or application
integration.

Qualification source manifest SHA-256:
`e00c6acee130dacd3164b20ff04162903a84f3c884e297478da704e7681e81f6`. Tested executable SHA-256:
`ecff7c8ccb4d3a1dfafad14051b9fbeb688024a689e420de91f28bdfd01907b5`.

## Standalone operating-envelope baseline

The proposed v0.1 profile starts at the current defaults: 256 entries, 1 GiB of logical storage and
a 64 MiB Core-pool ceiling. The service route is nginx 1.26.3 with TLS, bcrypt cost 12 and separate
reader, writer and operator credentials, over private data/operator Unix sockets. All writers are
trusted for the whole cache. The candidate host has two x86-64 CPUs, 2 GiB RAM and local ext4 SSD
storage without external writers. This baseline selected inputs for the
[sustained trial](#sustained-trial-result), not host minimums. The larger 32-GiB/65,536-entry
candidate is not selected.

Provision the existing unprivileged protected tools with
`bash tests/setup-protected.sh NEW_TOOL_DIR` and export its `tools.env`. The default source list is
Ubuntu's `/etc/apt/sources.list.d/ubuntu.sources`. On Debian, pass the distribution source-list file
explicitly as the second argument, for example `/etc/apt/sources.list`. Indexes, extracted packages
and builds stay in the owned tool directory. No system packages or services are installed. Then run
the maintained command with this explicit workload extension:

```sh
KUNA_BENCH_STANDALONE=1 cargo xtask experiment bench --output .build/standalone-results
```

The ordinary three-repetition HTTP workload still runs completely. The extension retains
`standalone-identity.json`, per-operation/physical observations in `standalone-baseline.json` and
post-acceptance/retirement completion in `standalone-completed.json`. No installed service is
started.

### Declare the study before execution

The baseline asks whether the existing implementation can serve successful mixed-size work near
these limits without an immediate resource, cleanup or eager-recovery obstacle. It does not measure
application demand, avoided derivation, superiority or sustained capacity. The comparison is the
existing direct-loopback HTTP benchmark, not another proposed release profile. It exposes proxy and
authentication costs, but its different workload prevents attributing the difference solely to TLS.
No larger resident-object diagnostic is selected.

Use two fresh stores and two repetitions of this fixed protected-route sequence:

| Phase              | Required work per repetition                                                                                                                                   | Independent observation                                                                                                         |
| ------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------- |
| Populate           | 240 successful PUTs: 112 × 8 MiB, 96 × 1 MiB, 16 × 64 KiB, 16 × 4 KiB                                                                                          | Deterministic key/version-specific bytes, then read and hash every stored file                                                  |
| Near-full service  | 32 rounds at concurrency 1, then 32 at concurrency 4. Each round offers two GETs, one new PUT and one replacement PUT, followed by GETs of both written values | All 384 operations succeed with exact bytes. Read and write latency groups remain separate                                      |
| Retention          | Read the last 16 newly inserted keys after arrivals stop                                                                                                       | 16/16 exact values, with no intervening writes                                                                                  |
| Pinned replacement | Hold an 8-MiB old reader, replace it, finish that reader, then GET the replacement                                                                             | Old descriptor returns old bytes. New GET returns new bytes. Pin/charge observations supplement, not replace, byte observations |
| Interrupted upload | Disconnect after a partial body, then stop arrivals                                                                                                            | Physical private files disappear and reservations/read/operation owners settle within 5 seconds                                 |
| Recovery           | Kill and restart the same daemon once, retaining its settled store                                                                                             | Readiness within 30 seconds, identical independently hashed retained inventory, then 16 successful retained GETs                |

Population starts at 993.0625 MiB plus 240 independently specified 48-byte envelopes, about 97% of
the logical limit. Payloads are generated one operation at a time, not retained as a GiB-sized
client buffer. Required GETs name recent writes, not arbitrary old values that eviction may discard.
Retention is a workload-specific observation, not an LRU promise. The native pinned-reader and
unknown-outcome histories remain the owners of controlled execution/application intervals. The
baseline must not claim to inject those hidden intervals through HTTP.

Before execution, retain the exact source manifest, binary/configuration/proxy digests, compiler,
OS, CPU affinity and actual store filesystem. Restrict the workload and its children to two
available CPUs. Record host RAM and cgroup limits. An unconstrained host is not a demonstrated 2-GiB
host. Capture Kuna and nginx CPU/RSS/high-water separately at phase boundaries, plus physical
allocated bytes, available filesystem bytes/inodes and inspection latency. The single-process nginx
fixture has no unobserved worker process. Neither logical charges nor Rust allocation counts
establish these physical costs. Page cache is uncontrolled. File hashing is outside timed request
windows and can warm subsequent reads. Closed-loop batches are not an open-loop capacity or
production-tail test.

The study budget is two repetitions, at most 1,500 protected requests and 20 minutes of measured
work including setup, observation and retirement. The ordinary benchmark and build/check gates are
separate. Stop on the first wrong byte, unexpected operation result, missing required observation,
resource-limit breach or elapsed budget. A failed run retains raw observations and never writes
completion. A timer does not settle work. Process/fixture retirement remains mandatory, with roots
retained when retirement is unresolved. Do not add cases or optimize a discovered bottleneck here.

Existing `native` checks supply corruption-before-200, interrupted publication, multi-victim
admission, physical descriptors, lost outcomes and passive cleanup fault schedules. Existing HTTP
windows supply direct transfer/pressure timings. The minimal extension needed here is the selected
near-full protected sequence, process-pair/physical snapshots and timed restart, dispatched by the
existing benchmark command. It does not replace the complete ordinary HTTP workload or introduce a
second qualification runner.

### Baseline observations and decision

The bounded Linux study completed both repetitions. Each made all 659 required data operations
successful, plus one protected operator request. The ordinary three-repetition HTTP workload and the
complete protected transport/writer/reader journey also passed their executing observers.

| Observation                                                         | Repetition 1 | Repetition 2 |
| ------------------------------------------------------------------- | -----------: | -----------: |
| Mixed C1 successful operations/s                                    |        4.474 |        4.422 |
| Mixed C4 successful operations/s                                    |        4.525 |        4.520 |
| Mixed C4 GET p99                                                    |     884.3 ms |     884.7 ms |
| Mixed C4 PUT p99                                                    |     863.8 ms |     862.4 ms |
| Largest successful GET latency, including retention/recovery probes |   2,517.3 ms |   3,188.6 ms |
| Kuna + nginx lifetime high-water sum                                |    14.51 MiB |    14.46 MiB |
| Mixed C4 Kuna/nginx CPU seconds                                     | 1.74 / 39.68 | 1.74 / 39.70 |
| Mixed C4 wall time                                                  |      42.43 s |      42.48 s |
| Interrupted-upload settlement                                       |      43.1 ms |      53.0 ms |
| Eager retained-store readiness                                      |      3.321 s |      3.326 s |
| Protected operator request, otherwise idle                          |     209.3 ms |     210.8 ms |

The measured source inventory SHA-256 is
`f8dc2554c328697bfa72e78b9009ea26bb104a87b95a441da45a0879f7d0353a`, based on revision
`856297c304536003b4236f56923f234e5cad0b97` plus the baseline-tooling/documentation delta. The exact
Linux executable SHA-256 is `5a0eee442850111cfdd43c86380ad1110b1c17679d7e450f04e28921fe46f072`. The
standalone configuration SHA-256 is
`a136741c50bef2a2e2961041d20659b7e3614602f82da1375921fc106592eaac` and nginx executable SHA-256 is
`b83988533e668d51ae1a7c54bd9dfb7e77f75da9736559b4ea6ee29f76896413`. Retain the original manifest,
executable, configuration identity, raw operations/captures and command outcome together. These
measurements do not automatically qualify later source changes.

The actual environment was Debian 13's Linux 6.12.48 x86-64, with affinity restricted to CPUs 0 and
1, about 23.4 GiB host RAM and loop-backed ext4 mounted with `rw,nosuid,nodev,relatime`. The receipt
did not establish the backing device's SSD identity or effective cgroup memory/CPU limits. The page
cache and other host activity were uncontrolled. This is not evidence of a 2-GiB machine, cold
storage, remote-network performance or installed service cost. Phase-boundary `VmHWM` captures
observe process lifetime RSS peaks, not page-cache/kernel memory. Summing individual peaks is
conservative, not proof that they occurred simultaneously.

Population occupied 1,041,313,024 logical bytes and about 994 MiB of allocated file blocks. Churn
eventually filled 255 entry slots but reduced allocated file bytes to about 747 MiB. Thus the study
starts near the byte limit and reaches entry pressure, but does not establish sustained byte-full
operation. Directory block counts also omit unlinked pinned descriptors. The pinned reader
independently returned all old bytes while protected GET returned the replacement. Recovery
preserved the entire independently checked settled inventory, not merely its count.

Keep the smaller profile as the proposed qualification envelope. The baseline shows no immediate
reason to expand metadata capacity or replace eager recovery. Authentication dominated observed
process CPU, but this is not an optimization mandate. The longer retention/recovery GET samples
remain part of the evidence rather than being pooled away into the mixed-window percentiles. The
[final criteria](artifact-qualification.md#standalone-final-qualification-criteria) deliberately
require separate byte-full and entry-full sustained windows and the actual constrained/installed
environment. No sustained or application-usefulness claim follows from this study.

Compiler-key retention needs its own representative workload, matched controls, declared budgets and
acceptance. The [client workflow decision](../DESIGN.md#workflow-feasibility-decision) explains why
build-profile qualification remains paused.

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

## Backend comparisons

A backend comparison needs current backend profiles, matched workloads, explicit budgets and
predeclared acceptance criteria. Completing the HTTP benchmark establishes neither an overall speed
or resource advantage for Kuna nor compiler-key retention.

## Measurement interpretation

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

### Sampled process metrics

The HTTP benchmark retains process CPU, RSS and lifetime high-water observations. `/proc` CPU uses
clock ticks that distort short windows. These measurements and worker occupancy can help explain
load, but do not identify a server bottleneck on their own.

Client qualification reports command elapsed times and HTTP traces, not process-tree CPU/RSS. These
are diagnostic observations, not a client-performance comparison. A client-performance claim needs a
selected experiment with matched inputs and explicit observation costs.

### Allocation counts and page-cache state

Rust allocation deltas omit libc, stacks, kernel buffers and page cache. Each fresh benchmark daemon
retains its initial and final captures, including on allocation-check failure. The check uses
[DESIGN's runtime allowance](../DESIGN.md#current-memory-accounting): at most four cached worker
channel-wait allocations and 256 requested bytes across the daemon's entire workload, not per
operation or window. Growth beyond either bound fails the run.

Populated GETs are likely warm. `DONTNEED` asks the kernel to evict pages without checking that it
did. There is no global page flush, and restarting the process doesn't make the files cold. Short
samples don't establish production-tail latency.

### Measurement conditions

Keep configuration and executable digests with source identity, CPU affinity/governor, mounts, cache
conditions, build jobs and target freshness. Compare repeated, matched measurement workloads and
account for observation cost. Client qualification uses an instrumented route and does not establish
uninstrumented build performance. Otherwise the apparent server limit may be the client or proxy.

Loopback results apply to those recorded conditions. A remote deployment needs its own run.
