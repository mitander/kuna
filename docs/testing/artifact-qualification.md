# Artifact qualification

A byte-for-byte match proves the cache returned the stored artifact. It doesn't prove the client
should use that artifact instead of recomputing it. Use a GET/PUT consumer with known bytes for the
storage test. Use the application and its own uncached reference for the reuse test.

## Qualify the standalone artifact API

Specify expected bytes for every key and version before the run. Exercise the existing object route,
including replacement with an open reader, near-full churn, cleanup, corruption rejection and
process-crash recovery. Observe physical disk headroom as well as logical charges. Time successful
GETs and PUTs separately from misses and failures.

Give the consumer five seconds per request, end to end, with no retries. Test backend absence, a
stalled response and incomplete delivery. When an optional PUT times out, the consumer must keep its
already available result. Only the server can settle the disk operation.

> [!NOTE]
> The [earlier capacity result](measurements.md#sustained-trial-result) predates the separate nginx
> verifier. Test the current configuration against the criteria below. An
> [installed archive](service-qualification.md#check-an-installed-archive) also needs its own access
> and lifecycle checks.

### Standalone final qualification criteria

The
[earlier closed-loop trial](https://github.com/mitander/kuna/blob/v0.1.0/docs/testing/measurements.md#baseline-observations-and-decision)
waited for each batch to finish, so a slow server received less work. This trial schedules arrivals
independently and tests byte and entry pressure separately. Keep the pass criteria for the
[standalone service profile](../DESIGN.md#estimating-memory-with-workers-and-buffers) fixed during a
run. If the profile is untenable, report the failure and change the profile explicitly.

Use Debian 13 x86-64, two CPUs and a demonstrated 2-GiB service memory envelope without swap, local
ext4 SSD storage and the
[protected nginx 1.26.3/cost-12 profile](../DESIGN.md#protected-cache-and-operator-access). The
configured limits remain 256 entries, 1 GiB logical storage and 64 MiB Core pools. The qualified
consumer body range is 0 through 8 MiB. The protocol's existing 64-MiB acceptance ceiling is not a
qualified latency promise for larger bodies. Use the existing native/executable boundary cases for
empty and maximum framing. Four simultaneous data operations are the claimed workload, not an
arbitrary-client saturation guarantee.

Run three fresh-store repetitions, with two distinct ten-minute steady windows per repetition:

- **Byte pressure:** populate the declared mixed resident set near 97% of the byte budget. Churn new
  values with three 8-MiB bodies for each 1-MiB body, alongside replacements and recent reads.
  Require at least 90% logical byte occupancy at every steady round boundary.
- **Entry pressure:** fill the entry pool with 64-KiB values, then churn 4-KiB, 64-KiB and 1-MiB
  values. Require at least 95% live-entry occupancy at every steady round boundary. This isolates
  metadata capacity rather than disguising it as full-byte service.

Each window schedules exactly 1,200 independently named operations at two offered operations/s, with
at most four in flight and no unbounded waiting queue. Its required inventory is 800 GETs, 200 new
PUTs and 200 replacement PUTs. Required GETs observe recent published values. Give each operation a
five-second absolute deadline and no retry. Record any inability to issue scheduled work as failure,
not reduced offered load. All 1,200 must finish correctly by 605 seconds after the first scheduled
operation. Declare the exact key/version/size schedule before execution, independent of results, and
retain every offered operation. This is a selected service load, not maximum capacity.

| Acceptance owner     | Required numerical result in every repetition/window                                                                                                                                                                                                                            |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Successful service   | 1,200/1,200 required operations succeed with independently expected bytes. No miss, rejection, error or timeout substitutes for success                                                                                                                                         |
| Separate tails       | Successful GET p99 ≤ 4 s, PUT p99 ≤ 2 s, and every successful operation ≤ 5 s. Use sorted sample index `min(N - 1, floor(0.99 * N))` for p99 and retain per-size outcomes separately                                                                                            |
| Retention            | After arrivals stop, 16/16 most recently inserted values survive and return exact bytes, with no intervening writes. No general LRU or hot-set promise                                                                                                                          |
| Resource cost        | Kuna + all nginx processes ≤ 256 MiB summed lifetime RSS high-water and ≤ 1.5 CPU cores averaged over each steady window. Record each process separately                                                                                                                        |
| Physical headroom    | At least 1 GiB free filesystem space and 1,000 free inodes throughout the campaign, independently of logical counters. Observe blocks held by unlinked pinned descriptors too                                                                                                   |
| Cleanup and recovery | Temporary obligations settle within 5 s after arrivals/faults stop and readers retire under returning-I/O/successful-unlink assumptions. Three settled-store process-crash restarts per repetition each reach readiness within 30 s and preserve the settled expected inventory |
| Operator             | Complete protected inspection within 2 s at the claimed data load and in the separately controlled full-slot/credit/drain histories, while owner and proxy remain runnable                                                                                                      |

Keep outcome groups separate for successful GET, successful PUT, miss, rejection, error and timeout.
Expected-fault trials have their own explicit outcomes and do not enter healthy percentiles. Include
partial GET/PUT, pinned replacement, temporary cleanup failure, several-victim admission,
corruption-before-200, unknown outcomes and fresh useful work after settlement. Reuse controlled
native histories for hidden physical intervals, but repeat the externally observable behavior
through the selected route. Do not inject a permanently blocked syscall and then claim its resources
settled because a deadline passed.

The final campaign budget is these six 1,200-operation windows, their declared population and
fault/recovery schedules, and 90 minutes of execution excluding build/tool preparation. Stop at a
wrong byte, missing required work, resource breach or execution budget. Preserve failed evidence and
unresolved cleanup owners. Do not optimize or extend the matrix inside qualification.

For an installed-service claim, run the same workload and thresholds on the exact archive, without
rebuilding. Test service identities, local bypass protection, start/stop and replacement, credential
rotation and first use outside a checkout. For a two-host claim, record the network conditions and
meet the same end-to-end deadline between those hosts. Loopback can't establish that result, and
none of these runs tests application reuse.

## Qualify a selected artifact client

There isn't a second application suite yet. To qualify one, supply its workload, its reference
outputs and the following checks:

1. Declare canonical source/recipe identity, envelope schema, trust/scope and refresh rules, plus an
   absolute whole-operation time budget and cost allowance. Use the existing object route and a
   dedicated loopback instance/store. Record source, executable and client identities.
2. Compare no cache, storage the application would otherwise use, and isolated Kuna with matched
   inputs and logical cache budgets. Observe cold derivation, population and validated warm reuse.
   Change source and recipe independently and offer intact but inapplicable envelopes as negative
   controls.
3. Exercise miss, rejection/pressure, eviction/loss, corruption, restart, absence/stall, interrupted
   GET/PUT and lost PUT reply. Require complete delivery, current permissions and bounded optional
   cache cost. An uncertain optional PUT must not invalidate an already-derived result.
4. Before installed support, qualify the actual client/operator route against the backend resource,
   access, readiness and lifecycle requirements. A contract review is not runtime evidence.
