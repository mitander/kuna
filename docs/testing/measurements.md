# Measure sustained capacity

Can a full cache keep up without losing recent results? Offer one operation every half second,
regardless of how long the last one took. Measure successful GETs and PUTs separately. A server that
rejects uploads quickly hasn't improved PUT latency.

## Run the sustained capacity trial

Use a fresh [Linux checkout](../TESTING.md#run-linux-qualification) on the
[specified Debian guest](artifact-qualification.md#standalone-final-qualification-criteria). Record
the backing SSD and the guest's actual 2-GiB RAM limit. CPU affinity on a larger host isn't the same
experiment. Run unprivileged so the fixture can temporarily deny unlink in its own store. Provision
2.25 GiB free and 2,000 inodes before population. Steady samples reserve a 256-MiB margin above the
1-GiB floor for writes between samples. This assumes no unrelated writers.

Prepare the [protected tools](service-qualification.md#exercise-protected-tls-and-unix-access),
substituting the guest's actual apt source-list path. From the repository root:

```sh
mkdir -p .build
bash tests/setup-protected.sh "$PWD/.build/protected-tools" /etc/apt/sources.list
set -a
. .build/protected-tools/tools.env
set +a
cargo fetch --locked
cargo xtask qualify capacity --output .build/capacity-results
```

The command runs the common checks, replay and the complete
[transport suite](service-qualification.md#check-transport-and-roles) before the sustained trial.
Budget 90 minutes for the trial itself. Check the command exit and `summary.json`. The runner
matches the Kuna and nginx executables and both nginx templates across transport and capacity.
Transport covers absent upstream, incomplete delivery and lost replies. No compiler workload or
installed service is involved.

The [trial](../../tests/kuna_tooling/capacity/trial.py) starts with admission requiring several
victims. In each of three repetitions it fills one store with 124 × 8 MiB plus one value each of 1
MiB, 64 KiB and 4 KiB. That puts pressure on bytes. For entry pressure it fills all 256 slots of
another store with 64-KiB values. Each of the six windows schedules 1,200 requests. A late offer,
wrong body or missing round sample fails the trial. Slowing the offered rate would change the
question.

Under `capacity/`, compare `capacity-workload.json` with the observations for the failed phase, for
example `capacity-multi-victim.json` or `capacity-0-byte.json`. These files record partial attempts
too. In a failed window, `submitted: null` means the scheduler didn't receive a future. An existing
worker can still run a queued PUT if starting another worker fails. Check the offer's `result`. A
missing result doesn't prove that the server received nothing.

The trial checks the multi-victim case and six distinct windows after their fixtures retire. Each
byte window must complete the fault histories and two crash restarts. Each entry window needs one
restart. `restart_seconds` measures time to protected readiness. A restart counts toward `completed`
only after the recovered index and files agree, every settled value reads back, a fresh PUT and GET
succeed and temporary owners settle. Only then can the campaign write `capacity-completed.json`. A
file alone doesn't establish [completion](evidence.md#read-completed-results).

Count Kuna, the gateway and the password verifier separately. Check distinct live PIDs, working
directories for the two nginx roles and stable PID/start-time pairs through each steady window. Sum
all three lifetime RSS high-water marks against 256 MiB and their CPU deltas against 900 CPU seconds
per ten-minute window. A replacement process or a regressing counter invalidates the delta.

### Repeat the trial in a prepared checkout

To repeat only the workload, keep the same guest, checkout and exported tools. Use the retained
executable and source manifest from a successful `qualify transport` or `qualify capacity` run.
Choose a fresh results directory:

```sh
prepared="$PWD/.build/capacity-results"
KUNA_BINARY="$prepared/kuna" KUNA_SOURCE_MANIFEST="$prepared/source-sha256.txt" \
KUNA_ARTIFACT_DIR="$PWD/.build/repeat" PYTHONPATH=tests python3 -m kuna_tooling.capacity
```

This checks the checkout against the manifest. It doesn't rerun native checks, replay or transport.
Require a successful exit and `capacity-completed.json`. Match `binary_sha256` in
`capacity-identity.json` to the prepared run and `configuration.nginx_sha256` to `proxy_sha256` in
its transport records. Match `config_sha256` and `verifier_config_sha256` in that configuration to
the same fields in the transport records. Don't combine results from different inputs.

### Outcome classification

A PUT needs HTTP 201 and an empty response. A GET needs HTTP 200 and the expected length and digest.
Keep GET 404 misses, explicit rejections, errors and timeouts separate. None counts as successful
service. A 507 can also report a later storage failure. Only the exact `upload rejected` response
with its trailing newline establishes pre-admission rejection for that status.

### How a storage stall produced two PUT 504s

In an [instrumented run](earlier-results.md#two-puts-outlived-their-504s), the driver stopped
reading each socket during a private setup or write. Once the socket filled, nginx couldn't forward
more bytes. The workers finished **more than four seconds after** the 504s. Neither upload reached
publication.

With [delayed read-ahead](../disk-jobs.md#why-wait-before-reading-ahead), the driver can keep
reading from the socket during a short stall. Once the allowance runs out, the same backpressure can
return. The trial doesn't distinguish a timeout forwarding the body from one waiting for response
headers. A 504 fails required work but doesn't tell you whether the value was published.

### Sustained trial result

The [earlier standalone run](earlier-results.md#standalone-capacity-before-the-separate-verifier)
met the offered load under byte and entry pressure. It predates the separate verifier and doesn't
qualify the current profile or an installed archive.

## Compare releases

Use the [0.1.0 installed results](../releases/0.1.0.md#performance-measurements) as the first
reference for the standalone profile. They describe what that archive served at two offered
operations per second, not its maximum throughput. Compare loopback with loopback. Historical
measurements over a private network describe only that route.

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
These comparisons don't change the
[standalone criteria](artifact-qualification.md#standalone-final-qualification-criteria).

## Measurement conditions

Keep configuration and executable digests with source identity, CPU affinity/governor, mounts, cache
conditions, build jobs and target freshness. Compare repeated, matched measurement workloads and
account for observation cost. Loopback results apply to those recorded conditions. A remote
deployment needs its own run.

[Client qualification](client-qualification.md) reports command times, not HTTP traces or
process-tree CPU/RSS. Its build timer covers Cargo/compiler work after sccache starts. It excludes
target removal, output checks, stats settlement and shutdown. It can't establish uninstrumented
build performance or the [whole-build allowance](../DESIGN.md#whole-build-outage-allowance).
