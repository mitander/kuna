# Artifact qualification

The standalone byte-storage API and each application integration qualify separately. Use the
[testing guide](../TESTING.md#required-checks-for-a-change) to select checks and the
[service qualification guide](service-qualification.md) for exact-artifact, protected-route and
installed-service procedures.

## Qualify the standalone artifact API

Use the existing GET/PUT route with independently specified key/version-specific bytes and a small
consumer needing no sibling application. Require complete responses, replacement, near-full useful
service, pinned readers, cleanup, corruption rejection and process-crash recovery. Keep successful
GET/PUT timings separate from misses, rejections, errors and timeouts. Qualify physical headroom,
the actual access route and installed lifecycle separately from logical storage charges. The
[bounded baseline](measurements.md#standalone-operating-envelope-baseline) selects the proposed
envelope. The [sustained trial](measurements.md#sustained-trial-result) met the criteria below on
the tested guest. Installed-service qualification is separate.

The consumer uses a five-second absolute whole-request budget and no retries. Failure or an unknown
PUT reply returns control without losing an already available result. Exercise absence, stall and
incomplete delivery against that budget. A server or proxy timeout does not prove client fallback or
settle issued disk work. No real application producer or comparison win is required for this API
qualification.

### Standalone final qualification criteria

These criteria are fixed before sustained qualification. They consume the proposed
[service profile](../DESIGN.md#worker-memory-qualification-model) and the
[bounded baseline's observations and limits](measurements.md#baseline-observations-and-decision).
They are not a record of a completed qualification. Change an untenable envelope explicitly rather
than relax a threshold after a failed final run.

Use Debian 13 x86-64, two CPUs and a demonstrated 2-GiB service memory envelope without swap, local
ext4 SSD storage and the unchanged nginx 1.26.3/cost-12 profile. The configured limits remain 256
entries, 1 GiB logical storage and 64 MiB Core pools. The qualified consumer body range is 0 through
8 MiB. The protocol's existing 64-MiB acceptance ceiling is not a qualified latency promise for
larger bodies. Use the existing native/executable boundary cases for empty and maximum framing. Four
simultaneous data operations are the claimed workload, not an arbitrary-client saturation guarantee.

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

The installed API/operator journey consumes the same settings and thresholds on the exact archive,
without rebuilding. It additionally checks service identities, local bypass protection, lifecycle,
credential rotation and checkout-free first use. A two-host protected route must independently
record network conditions and meet the same whole-operation budget. This loopback baseline does not
establish that route. Application integrations and sccache retain their separate requirements.

## Qualify a selected artifact client

No application artifact-client suite is implemented yet. Each application supplies its profile and
independent reference workload, extending the existing observation owners:

1. Declare canonical source/recipe identity, envelope schema, trust/scope and refresh rules, plus an
   absolute whole-operation time budget and cost allowance. Use the existing object route and a
   dedicated loopback instance/store. Record source, executable and client identities.
2. Compare no cache, competent app-owned storage and isolated Kuna with matched inputs and logical
   cache budgets. Observe cold derivation, population and validated warm reuse. Change source and
   recipe independently and offer intact but inapplicable envelopes as negative controls.
3. Exercise miss, rejection/pressure, eviction/loss, corruption, restart, absence/stall, interrupted
   GET/PUT and lost PUT reply. Require complete delivery, current permissions and bounded optional
   cache cost. An uncertain optional PUT must not invalidate an already-derived result.
4. Before installed support, qualify the actual client/operator route against the backend resource,
   access, readiness and lifecycle requirements. A contract review is not runtime evidence.
