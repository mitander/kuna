# Measurements and experiments

Two runs are useful for different reasons. The ordinary HTTP benchmark measures transfer, eviction
pressure and inspection overhead. The sustained trial asks whether a full cache can keep serving the
_scheduled_ reads and writes without losing recent results. A fast 507 looks good in a latency
histogram unless you count the failures separately.

## Run an experiment

Use a fresh owned Linux x86-64 checkout and a new or empty output directory. Run commands from the
repository root. The HTTP experiment runs the common checks once, then its full workload:

```sh
cargo xtask experiment bench --output .build/bench-results
```

Run the full experiment when changing its workload, measurements or acceptance checks. For a
comparison, such as measuring what inspection after each PUT costs, specify the change and baseline
before looking at timings. The ordinary benchmark has no speed threshold. It doesn't qualify a
release. Run it on [prepared Linux](../TESTING.md#run-linux-qualification) or manually dispatch
[Checks](../TESTING.md#hosted-ci) and read the benchmark job’s result.

## Run the sustained capacity trial

Use the
[fixed qualification criteria](artifact-qualification.md#standalone-final-qualification-criteria)
for this run. On the selected Debian guest, prepare the unprivileged protected tools with
`bash tests/setup-protected.sh NEW_TOOL_DIR /etc/apt/sources.list`, substituting the guest's actual
apt source-list path. Export the generated `tools.env` and use a fresh results directory:

```sh
KUNA_BENCH_STANDALONE=capacity cargo xtask experiment bench --output .build/capacity-results
```

Budget 90 minutes for the capacity trial **after** preparation and the ordinary benchmark. Record
the backing SSD and the guest's actual 2-GiB RAM limit. CPU affinity on a larger host isn't the same
experiment.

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

The [runner](../../tests/kuna_tooling/benchmark/capacity/trial.py) fills one store with 124 × 8 MiB
plus one value each of 1 MiB, 64 KiB and 4 KiB. That puts pressure on bytes. For entry pressure it
fills all 256 slots with 64-KiB values. Across six windows, each scheduled GET or PUT has a
half-second slot. A late offer, wrong body or missing round sample fails the trial. Slowing the
offered rate would change the question. `capacity-*.json` records partial attempts too: require a
successful exit and benchmark completion after the fixtures retire.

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

## Historical standalone operating-envelope baseline

The retired closed-loop study selected inputs for the [sustained trial](#sustained-trial-result). It
asked whether the server could return correct mixed-size values near its limits, clean up after a
disconnect and restart a populated store in time. It didn't measure sustained demand. A slow request
delayed the next batch. The ordinary HTTP benchmark also used a different workload, so the whole
timing difference can't be attributed to TLS.

The candidate profile used 256 entries, 1 GiB logical storage and a 64 MiB Core-pool ceiling.
Readers, trusted writers and operators used separate credentials over nginx 1.26.3 with TLS, cost-12
bcrypt and private data/operator Unix sockets. The target was two x86-64 CPUs, 2 GiB RAM and local
ext4 SSD storage. See the actual host conditions below. The larger 32-GiB/65,536-entry candidate
wasn't selected.

Each of two fresh stores received 112 × 8 MiB, 96 × 1 MiB, 16 × 64 KiB and 16 × 4 KiB values, plus
one 48-byte envelope per value. After hashing all 240 files, the client ran 32 rounds at concurrency
one, then 32 at concurrency four. Each round read two recent values, inserted and replaced one value
each and read both writes. After arrivals stopped it read the last 16 inserts, held an 8-MiB reader
across replacement, checked both versions and interrupted a partial upload. After one crash restart
it compared the whole settled file inventory and read the 16 inserts again. The study allowed five
seconds for each request and for cleanup, 30 seconds for readiness and 20 minutes and 1,500
protected requests across both repetitions. File hashing outside the timed windows could warm later
reads.

### Baseline observations and decision

Both repetitions completed all 659 data operations and one protected operator request each. The
ordinary three-repetition HTTP benchmark and the full protected transport and writer/reader builds
passed too.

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

The sustained trial retained 256 entries and eager recovery. The restart took about 3.3 seconds. At
concurrency four, nginx used roughly 40 CPU seconds to Kuna's 1.74. That makes proxy and
authentication cost worth measuring alongside server cost. The slowest GETs were in the retention
and recovery probes, outside the mixed windows. Don't pool them into a single percentile. The
[final criteria](artifact-qualification.md#standalone-final-qualification-criteria) call for
separate byte-full and entry-full windows on a genuinely constrained guest. Installed checks still
need their own run.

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
- **Pressure and inspection pair:** 64 KiB objects beyond the 16 MiB quota and metadata capacity.
  Run on two fresh servers, with and without inspection after every PUT. The no-inspection arm also
  supplies the ordinary pressure result.

Transfer windows share a store within a repetition. A first offered value isn't necessarily newly
stored. Cardinality and reuse count the paths passed to timed data requests, even on failed
attempts. They exclude GET preparation and inspection.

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

To recommend Kuna over another backend, run both on matched workloads with the same budgets and
decide in advance what difference would matter. This HTTP benchmark has no competing backend or
compiler in it.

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
