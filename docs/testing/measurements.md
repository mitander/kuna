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

To repeat the trial without rerunning preparation, use a matching prepared executable and source
manifest in the same guest:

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

Run the [protected transport suite](service-qualification.md#check-transport-and-roles) with the
same Kuna binary, nginx binary and both templates for absent upstream, incomplete delivery and lost
replies. Match its `kuna_sha256`, `proxy_sha256`, `config_sha256` and `verifier_config_sha256` to
the executable, nginx, gateway and verifier template hashes in `capacity-identity.json`. The
benchmark marker does not cover that separate suite. The small retention regression alone does not
qualify sustained capacity.

Count Kuna, the gateway and the password verifier separately. Check distinct live PIDs, working
directories for the two nginx roles and stable PID/start-time pairs through each steady window. Sum
all three lifetime RSS high-water marks against 256 MiB and their CPU deltas against 900 CPU seconds
per ten-minute window. A replacement process or a regressing counter invalidates the delta.

### Diagnose a PUT timeout

Two PUTs can both return 504 after two seconds, even if nginx was still sending the first body and
had already sent the second. The ordinary trial can't tell you which wait expired. To capture the
phase on a new run, set `KUNA_BENCH_STANDALONE=capacity-diagnostic` in the prepared command above
and choose a new results directory. A rerun can't recover the phase of an earlier failure.

This changes only logging in the private nginx fixture, from the first multi-victim PUT through all
six windows. Retries, buffering and deadlines stay the same. Use `capacity` for qualification. An
instrumented run isn't a baseline, and neither command changes an installed service.

On failure, open `capacity-multi-victim.json` or the failed window's file, such as
`capacity-0-byte.json`. Find the PUT in `operations`, `auxiliary` or `offered[].result`. The
multi-victim PUT that pauses after seven bytes records its HTTP response in `split_put`. Compare the
key and status with `proxy_puts`. Keys can repeat. Don't assign a row to a client operation if more
than one match is possible. Only the gateway's main request contributes byte counts. Exclude
`/verify` subrequest errors from the timeout join. A failed authentication check doesn't tell you
whether the backend received any PUT bytes.

- `sending request to upstream` means nginx timed out forwarding the request. `upstream_sent_bytes`
  includes HTTP framing. It doesn't measure how many bytes the server read or wrote to disk.
- `reading response header from upstream` means nginx timed out waiting for response headers. The
  value may already have been published. Both timeouts measure inactivity, not total request
  duration.
- `unknown` means a 504 lacked a unique recognized timeout action for that nginx process, connection
  and key. A `null` byte count is unavailable, not zero.

A client timeout without an HTTP status isn't a 504. Treat `proxy_capture_error` or missing
`proxy_puts` as incomplete evidence. The fixture collects those rows only after both nginx processes
exit. Raw logs stay private. If retirement fails,
[keep the retained roots private](evidence.md#fixture-retirement). Neither the timeout phase nor
proxy shutdown tells you which worker stalled or whether its disk operation finished.

### How a storage stall produced two PUT 504s

The experiment predates [PUT read-ahead](../DESIGN.md#http-continuations-and-passive-maintenance).
While a setup or body write was pending, the HTTP driver stopped reading that upload. Once the
upstream socket filled, nginx couldn't forward more bytes. Delayed read-ahead can give nginx room to
send during a short stall. Once that allowance runs out, the same backpressure can return.

The experiment instrumented Kuna and nginx on a Debian 13 guest with two vCPUs, 2 GiB RAM, no swap
and an ext4 store. It sent four 4,194,256-byte PUTs at a time. Every ten seconds another process
started rewriting a separate 768 MiB file and called `fdatasync` after the last write. Diagnostic
logs stayed on tmpfs. The worker and timer traces below aren't part of `capacity-diagnostic`.

The verifier accepted all four requests in one batch. Two returned 201. For the other two, the HTTP
driver observed queued input while these disk operations were still running:

| Pending operation                      | Body bytes Kuna had read | Time in worker | Time from nginx expiry to worker completion |
| -------------------------------------- | -----------------------: | -------------: | ------------------------------------------: |
| Write an 8 KiB chunk                   |                2,179,072 |        6.642 s |                                     4.686 s |
| Create and initialize the private file |                    8,037 |        6.484 s |                                     4.484 s |

Repeated samples showed two disk workers waiting in the filesystem journal routine
`do_get_write_access`. For each failed PUT, nginx returned from `epoll_wait` with no ready events,
checked the still-active two-second send timer just past its deadline and returned 504. The
coordinator applied both results within 0.032 ms of worker completion. Neither upload reached
publication. Measuring only until disconnect would miss most of the time the workers spent on these
jobs.

The inline-authentication run completed 256 PUTs. The separate-verifier run stopped after 74
successes and two 504s. The write schedule matched, but the longest `fdatasync` took 1.889 s in the
first run and 7.420 s in the second. The same four keys didn't encounter a burst in the first run.
This explains the two observed failures. It doesn't rank the profiles, identify the cause of earlier
504s without timer traces or qualify either profile.

### Sustained trial result

This result predates the separate verifier. It does not qualify the two-process nginx profile.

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

## Compare releases

Use the [0.1.0 installed results](../releases/0.1.0.md#performance-measurements) as the first
reference for the standalone profile. They describe what that archive served at two offered
operations per second, not its maximum throughput. Compare loopback with loopback and the two-host
route with the same network path. Don't compare the closed-loop HTTP benchmark with either one.

For a 0.x change that could affect service cost, name the question before testing. For example:
**does replacement raise PUT latency under byte pressure?** Run the reference archive and the
candidate on the same host with the same limits, proxy, workload and fresh-store procedure. Repeat
both and alternate their order. Compare successful PUT p99 in the byte-pressure windows, alongside
missed offers, errors and retention. A faster p99 with failed writes is not an improvement. If the
difference is within the spread between repeats, report it as inconclusive.

Keep the numbers in the release notes with the archive digest, route, workload and host conditions.
If the workload or environment changes, start a new series or rerun the reference under the new
conditions. For 1.0, use the
[fixed acceptance criteria](artifact-qualification.md#standalone-final-qualification-criteria) on
the exact distribution. Passing that gate and getting faster than a previous release are two
different results.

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
[DESIGN's runtime allowance](../DESIGN.md#memory-accounting): at most four cached worker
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
