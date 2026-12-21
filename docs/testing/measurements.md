# Measurements and experiments

Measure successful requests separately from failures. A server that rejects uploads quickly can
otherwise appear to have lower PUT latency. The arrival schedule matters too. If the client waits
for each batch to finish, a slower server receives fewer requests per second.

| Question                                                | Run                                                  | How requests arrive                               |
| ------------------------------------------------------- | ---------------------------------------------------- | ------------------------------------------------- |
| What does a transfer, eviction or inspection cost?      | [HTTP benchmark](#run-an-experiment)                 | The next batch waits for the slowest request.     |
| Can a full cache keep up without losing recent results? | [Sustained trial](#run-the-sustained-capacity-trial) | One operation is due every half second.           |
| Did startup or a lookup miss get cheaper?               | [Recovery comparison](#compare-recovery-and-misses)  | Two executables alternate on the same warm files. |

For published numbers, [compare releases](#compare-releases). For a stuck upload,
[diagnose a PUT timeout](#diagnose-a-put-timeout). These experiments don't run a compiler.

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

## Compare recovery and misses

On one Linux host, keep the `kuna` executable and matching `source-sha256.txt` from each
[qualification run](../TESTING.md#run-linux-qualification). Use
[stationary, standalone regular files](evidence.md#read-retained-files-safely) with no symlinks in
either path and no `..` components. The executable limit is 128 MiB and the manifest limit is 4 MiB.
The comparison hashes each file but can't prove which source produced a binary.

From the candidate checkout, set `ref` and `new` to the two result directories. Use a new output
directory each time. First measure noise with the same build on both sides, then change just the
candidate:

```sh
ref=.build/reference
new=.build/candidate
PYTHONPATH=tests python3 -B -m kuna_tooling.benchmark.recovery \
  --reference "$ref/kuna" "$ref/source-sha256.txt" \
  --candidate "$ref/kuna" "$ref/source-sha256.txt" --output .build/recovery-aa
PYTHONPATH=tests python3 -B -m kuna_tooling.benchmark.recovery \
  --reference "$ref/kuna" "$ref/source-sha256.txt" \
  --candidate "$new/kuna" "$new/source-sha256.txt" --output .build/recovery-ab
```

The [comparison](../../tests/kuna_tooling/benchmark/recovery.py) creates disposable stores and
private Unix sockets under `/tmp`. It holds bodies at 16 MiB across four file/slot counts: 256/256,
256/4096, 1024/4096 and 4096/4096. The first object is always 4 KiB. The others split the remaining
bytes as evenly as possible. Reading and hashing every file before each spawn favors warm pages but
doesn't guarantee residency.

- **Startup** spans process creation through the first verified GET, triggered by the listening
  line. It includes recovery, worker startup, HTTP and client verification, not just admission.
- **Misses** start after the first read settles. Each request opens a new connection for the same
  absent key. Block zero warms both builds and calibrates one request count for all seven measured
  blocks. The fastest warmup sets the count, targeting 80 process CPU ticks up to 262,144 requests.
  The builds swap order each block.

Check the exit status first. Every object must match the expected bytes, every miss must return an
empty 404 and the owned process must report `16 MiB + 48 × files` stored bytes with no reservations.
`identity.json` records the inputs and host. `samples.json` keeps execution order, CPU ticks, client
elapsed times and Core pool sizes. For a failed sample, inspect `failure.json` and the command error
before retrying. To interrupt a run, send SIGTERM to the runner and let it reap the child before
removing any [retained directories](evidence.md#fixture-retirement).

After retirement, read `comparison.json` for each range, median and paired difference (candidate
minus reference). `inconclusive` flags differences that change sign or fall within clock resolution.
The comparison checks the median CPU difference in ticks before converting to seconds. Differences
of at most two ticks for startup or four ticks for a miss window are inconclusive. So are startup
samples below two ticks and miss windows below 50 ticks. Treat differences within the repeat spread
or A/A noise as inconclusive too. These timings don't gate a release or replace the ordinary HTTP
benchmark.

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

In an [instrumented run](earlier-results.md#two-puts-outlived-their-504s), the driver stopped
reading each socket during a private setup or write. Once the socket filled, nginx couldn't forward
more bytes. The workers finished **more than four seconds after** the 504s. Neither upload reached
publication.

With [delayed read-ahead](../disk-jobs.md#why-wait-before-reading-ahead), the driver can keep
reading from the socket during a short stall. Once the allowance runs out, the same backpressure can
return. A 504 without a trace doesn't identify the cause.

### Sustained trial result

The [earlier standalone run](earlier-results.md#standalone-capacity-before-the-separate-verifier)
met the offered load under byte and entry pressure. It predates the separate verifier and doesn't
qualify the current profile or an installed archive.

## HTTP workloads

`kuna_tooling.benchmark` sends closed-loop batches, with at most one request per worker. The whole
batch must finish before the next starts. A slow request therefore reduces the offered rate too.
Each key has its own independently expected value. The sequence runs three times in fresh stores,
with `KUNA_BENCH_REPETITIONS` allowing 1 through 5 repetitions.

After the servers exit, a [separate checker](../../tests/kuna_tooling/benchmark/evidence.py)
verifies that every expected repetition and window ran. It checks key counts, sizes, reuse and
request outcomes before the command records completion. The outer runner doesn't use the
measurements in `benchmark.json` to decide whether the run passed.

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

<a id="backend-comparisons"></a>

## Compare useful work at capacity

Replay worker demand rather than a fixed HTTP trace. Specify the requested artifacts, expected
versions and sizes independently of the cache. If workers publish on a miss, generate PUTs from each
run's own misses. Otherwise a miss in one run can force both caches to process an upload, even when
the other cache served a hit.

For example, mix a set of frequently reused results with a burst of one-off writes. Then switch
which set gets reused. Count correct reads during both phases, not just the files left at the end.
Include repeat uploads, bytes transferred, failed and missed work, delays to small reads during
large writes and time to reclaim space. A workload replay can expose a bad eviction choice. Use the
[actual client](artifact-qualification.md#qualify-a-selected-artifact-client) to measure work
skipped and elapsed time, including population, validation and fallback.

Separate [entry and byte pressure](../configuration.md#which-limit-evicted-my-file). Try changing
one limit or reducing concurrent writers before changing policy. Report extra resources and any lost
concurrency. Compare policies or backends at matched budgets, including metadata, verification and
cleanup costs. Name differences in guarantees and decide in advance what improvement would matter.
The HTTP benchmark doesn't run a competing backend. These comparisons don't change the
[standalone criteria](artifact-qualification.md#standalone-final-qualification-criteria).

## Measurement interpretation

### Timing boundaries

Each timing group covers different work:

- **Transfer time** includes connection setup, HTTP, streaming, client hashing/validation and Python
  threads.
- **Preparation** happens before transfer timing: payloads, expected digests and GET population.
  Report preparation time and retained bytes separately.
- **Inspection pair** measures extra client work and HTTP round trips, not serialization alone.

### Sampled process metrics

The HTTP benchmark retains process CPU, RSS and lifetime high-water observations. `/proc` CPU uses
clock ticks that distort short windows. These measurements and worker occupancy can help explain
load, but do not identify a server bottleneck on their own.

[Client qualification](client-qualification.md) reports command times and HTTP traces, not
process-tree CPU/RSS. Its build timer covers Cargo/compiler work after sccache starts. It excludes
target removal, output checks, stats settlement and shutdown. It can't establish the
[whole-build allowance](../DESIGN.md#whole-build-outage-allowance).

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
