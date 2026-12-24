# Which test checks a guarantee?

A store with two entries can evict the wrong file and still report the right entry count. To check
[eviction age](#storage-limits-and-victim-selection), look for a test that predicts **which keys**
survive. To check [replacement](#publication-and-reader-lifetime), follow both the old reader's pin
and the bytes each client receives.

This map points to assertions in this checkout, not results from a particular run. Search the linked
files for the named tests or functions. [Design](../DESIGN.md) explains the contracts.
[Testing](../TESTING.md#required-checks-for-a-change) selects the required commands and review.

- **`ci`** runs Rust units, simulation and offline tests of the Python tools. The simulator drives
  production Engine jobs and transitions, not HTTP, the kernel or the worker scheduler.
- **`native`** runs native Rust tests, the release executable suite and trace-proxy tests. Some
  cases control completion order with real files. Others use worker threads or process exit.
- **Linux and installed checks** exercise [specific routes](#access-and-installation). Neither a
  local pass nor a saved completion record qualifies an archive.

## Storage limits and victim selection

**Does reading a value change its eviction age?** Start with
`sim_retention_follows_publication_order` in the
[Engine histories](../../crates/kuna-server/src/simulation/operations.rs). It starts empty for each
five-read sequence over three keys, fills misses and closes each hit before the next request. With
no pins or competing work, the newest consecutive publications that fit both limits should survive.
The test works backwards from the expected publications, not from Engine's choice of victim. It
compares the hit, visible keys and charges after every request.

A, B and C cost 52, 60 and 68 bytes including their envelopes. Read A, B, A, C. The second read of A
doesn't make it younger than B.

| Entry limit | Byte limit | Expected survivors | Why                                                            |
| ----------: | ---------: | ------------------ | -------------------------------------------------------------- |
|           2 |        180 | B, C               | A is the oldest publication.                                   |
|           3 |        120 | C                  | B and C cost 128 bytes. Eviction can't skip B to keep A and C. |
|           3 |        180 | A, B, C            | No eviction is needed.                                         |

If a hit refreshed A, both constrained stores would keep A and C instead. One more read of A would
hide the difference in the final inventory: the correct policy would miss and publish A again.

In the [executable suite](../../tests/test_server.py),
`test_pressure_preserves_a_recent_value_after_replacement` reads the oldest remaining value, B,
after a replacement frees a slot for D. It calls
[`settled_inspection()`](../../tests/kuna_tooling/server.py) to wait for close before inserting E.
Otherwise a pin could legitimately protect B. The next GET for B must miss and D must still return
its original bytes. Neither test establishes victim order under contention.

**Which files are eligible?** The [admission tests](../../crates/kuna-engine/src/admission/tests.rs)
include `unit_pressure_evicts_older_unpinned_value_before_a_reused_slot`. It holds a pin while
scanning one entry per turn. Check
[fenced keys](../../crates/kuna-server/src/simulation/namespace.rs) separately. In
[Core](../../crates/kuna-core/src/lib.rs),
`unit_eviction_scan_survives_replacement_and_reuse_of_the_next_slot` checks where a scan resumes
when its next entry disappears. See [how a PUT makes room](../DESIGN.md#making-room-for-a-put).

**Can another PUT spend reclaimed space?** In the admission tests,
`unit_competitor_waits_for_second_unlink_application_after_cancellation` tries a smaller PUT that
already fits. It must wait after execution and again after notification. Only application releases
the claim. The [generated history](../../crates/kuna-server/src/simulation/seeded/pressure.rs)
checks the same interval. [Replay the two prefixes](simulation.md#check-the-observers) to see the
difference. The
[worker tests](../../crates/kuna-server/src/server/native_tests/workers/admission.rs) hold a real
unlink after the path disappears but don't split notification from application.

**What if eviction fails?** In those worker tests,
`native_worker_rejected_pressure_victim_rolls_back_without_discarding_a_value` checks all four
original payloads after rollback.
`native_worker_failed_pressure_unlink_preserves_the_value_and_releases_the_attempt` removes A and
puts a directory in its place to force unlink failure. It checks 507, the retained charge and the
other three payloads, then restores A itself before a successful retry. It can't show that A's bytes
survived the failure.

**Which limit applied?**

- [Option tests](../../crates/kuna-server/src/configuration.rs) check startup limits. In the
  [executable suite](../../tests/test_server.py),
  `test_invalid_startup_limits_preserve_storage_before_recovery_and_bind` expects a limit error even
  with the port occupied. The unmarked directory and the marked store's private file must be
  unchanged.
- [Core](../../crates/kuna-core/src/lib.rs) checks literal charges in
  `unit_upload_empty_store_charge_boundaries`. An empty body costs 48 bytes. In
  `test_impossible_upload_preserves_values_before_pressure_eviction`, a charge of 105 bytes in a
  104-byte store must not displace either file. Exceeding the object limit gives a different error.
- `test_entry_and_byte_limits_are_independent_and_survive_restart` counts files and charges before
  restart, then reads the observed survivors. It doesn't predict which keys survived.
  `test_recovery_discards_excess_value_when_byte_budget_shrinks` accepts either whole survivor
  because recovery doesn't promise a directory order.

**Gap:** the [seeded histories](../../crates/kuna-server/src/simulation/seeded.rs) can count
`MetadataFull` in `begin_upload` without independently establishing that all entry slots are
unavailable. `begin_read` can accept `OperationsFull` without checking available credits at that
decision. A spurious refusal can preserve every byte total.

## Publication and reader lifetime

**Which version is visible?** In the
[fixed histories](../../crates/kuna-server/src/simulation/operations.rs),
`sim_lifecycle_fences_physical_namespace_until_application_and_preserves_pins` holds the result
between rename and application. Engine reports `Busy` for a new open on the same key. The old reader
still owns the old version.
[Native rename and write tests](../../crates/kuna-server/src/server/native_tests.rs) check actual
files, inodes and descriptors. In the [executable suite](../../tests/test_server.py),
`test_open_get_finishes_old_value_after_same_length_replacement` distinguishes equal-sized bodies. A
successful PUT doesn't imply the previous file is free.

**Can a reused ID change a different operation?** See
`unit_distinct_identities_revalidate_each_reused_pool` in [Core](../../crates/kuna-core/src/lib.rs),
the [credit and buffer guards](../../crates/kuna-engine/src/lib.rs) and the
[typed application tests](../../crates/kuna-engine/src/lifecycle.rs). Check the generation, phase
and exact outcome. A balanced total doesn't identify its owner.

**Who settles cancelled work?**
[Cancellation checkpoints](../../crates/kuna-server/src/simulation/debug.rs) show 58 bytes still
charged after cancellation, then a different upload at zero progress after the late write.
`sim_cancelled_write_keeps_cleanup_blocked_through_late_result_and_slot_reuse` in the fixed
histories also attempts premature cleanup.
[Worker tests](../../crates/kuna-server/src/server/native_tests/workers.rs) distinguish a rejected
publication from an accepted one that must settle without replying to a reused connection. A failed
private unlink keeps the charge.

**Does cleanup need another client?** The executable's
`test_cancelled_upload_cleanup_progresses_without_request_traffic` observes private-file removal
without new traffic. It checks charges only after requesting inspection. For settlement without that
request, see `native_worker_held_setup_allows_other_http_then_disconnect_settles_without_traffic` in
the worker tests.

**Limit:** the [driver](../../crates/kuna-server/src/server.rs) checks close debt before cleanup.
The seeded history drops its modeled file before attempting cleanup in `reap_garbage`. That isn't
evidence that Engine alone can detect a file still held by its caller.

**When is the last pin released?**
[Read histories](../../crates/kuna-server/src/simulation/reads.rs) cover cancelled open,
verification, streaming, close rejection and lost results. In the worker tests,
`native_worker_close_holds_pin_and_credit_before_and_after_physical_closure` checks both sides of
actual close. Check [the accounting example](../disk-jobs.md#operation-credits-and-buffers) against
application, not socket retirement.

**Gap:** the [descriptor observer](../../crates/kuna-server/src/server/native_tests.rs) compares
file identity, but `DescriptorObservation::identity` maps metadata errors to absence. A lookup error
can look like closure. A different identity proves only that the descriptor number no longer names
the original file.

**Corrupt or unavailable?**
[Native read cases](../../crates/kuna-server/src/server/native_tests/reads.rs) check the envelope,
cleanup and delayed corruption after replacement. The worker I/O case retries a fresh read of an
unchanged value. `test_publication_replacement_restart_and_corruption` in the executable suite
distinguishes 500 then 404 from an incomplete body after 200. Verification before headers doesn't
establish complete delivery.

## Deadlines and progress

- **Setup or final write returns at expiry.** In the
  [controlled deadlines](../../crates/kuna-server/src/server/native_tests/deadlines.rs),
  `native_expired_setup_neither_writes_a_prefix_nor_publishes_an_empty_body` checks the next offered
  job, not just the missing 201. The final-write case also checks the old inode.
- **Submission refused or a credit returns.** The deadline tests check that only a live request
  retries. In the
  [worker uploads](../../crates/kuna-server/src/server/native_tests/workers/upload.rs), a pending
  close gets the returned credit before a buffered write.
- **All upload workers stall.**
  [Deferred PUTs](../../crates/kuna-server/src/server/native_tests/workers/upload/deferred.rs)
  distinguish worker execution from time queued. Queued EOF with a short body must not trigger the
  victim's removal. A half-closed complete request can still succeed.
- **Input arrives during disk work.** Check
  [one allowance across waits](../../crates/kuna-server/src/server/connection.rs),
  [bounded reads](../../crates/kuna-server/src/server/requests.rs) and
  [real peers](../../crates/kuna-server/src/server/native_tests/workers/upload/progress.rs).
  Omitting read interest must strand the quiet PUT until interest returns.
- **A read waits for a fence.**
  [Open and publication](../../crates/kuna-server/src/server/native_tests/namespace.rs) and
  [worker GETs](../../crates/kuna-server/src/server/native_tests/workers.rs) check same-key waiting,
  progress on another key and replies to half-closed clients.

**Limits:** the [driver](../../crates/kuna-server/src/server.rs) checks time again after polling.
Setting a fixed clock before a turn doesn't distinguish that check from reusing a pre-wait time. A
refused submission also doesn't cover losing a buffered prefix when preparation itself lacks a
credit. For either change, observe the first subsequent offer and the exact resulting bytes. These
controlled schedules aren't measurements of wall-clock service latency.

## Worker failure and recovery

- **Known result or unknown outcome?**
  [Executor cases](../../crates/kuna-server/src/executor/native_tests.rs) cover bounded submission
  and return capacity, missing and coalesced wakes, broken delivery, panic, ambiguous rename and
  store lock lifetime. A broken wake can leave a known result in the queue. A missing result isn't
  permission to release its credit or retry a rename.
- **Can the driver finish?**
  [Drain and fatal-policy tests](../../crates/kuna-server/src/server/native_tests/workers.rs)
  distinguish returning I/O, cleanup, closure and join from process termination. Drain assumes fair
  turns, returning I/O and eventual cleanup success. A deadline doesn't make those assumptions true.
- **What survives process death?**
  [Replacement crash cases](../../crates/kuna-server/src/server/native_tests/workers/replacement.rs)
  kill a child before and after rename and exercise broken wake and ambiguous rename. The parent
  checks exit and absence of a reply before a new process verifies the named version. This isn't
  power-loss durability.
- **May recovery claim these files?** [Format units](../../crates/kuna-server/src/files.rs) check
  literal envelope bytes and canonical private names.
  [Startup I/O tests](../../crates/kuna-server/src/server/native_tests.rs) distinguish failure from
  corruption. The [executable](../../tests/test_server.py)
  `test_retained_envelope_and_fail_closed_startup` supplies independently encoded bytes, checks
  exclusion of a second process and preserves an unknown file. See
  [recovery limits](../DESIGN.md#storage-ownership-and-recovery).

## Request and response bytes

- [Parser units](../../crates/kuna-server/src/protocol.rs) cover method, target, fanout, header and
  length boundaries. [Response units](../../crates/kuna-server/src/server/response.rs) check literal
  status/body pairs, collection output and short buffers.
  [Executable checks](../../tests/test_server.py) exercise the probe, discovery and malformed
  requests. `test_rejected_requests_preserve_cached_bytes_and_storage_charges` compares the store
  and inspection before a healthy retry.
- `test_upload_charge_exact_fit_and_empty_body_boundaries` exercises actual empty and exact-fit
  uploads. `test_proxy_body_limit_with_independent_upstream_byte_count` in the
  [protected suite](../../tests/test_protected_access.py) counts 64 MiB at a controlled upstream and
  checks refusal one byte above. That upstream isn't Kuna. This isn't a 64 MiB store-and-retrieve
  test or a latency result. The
  [qualification workload](artifact-qualification.md#standalone-final-qualification-criteria) has a
  smaller body range.
- `UnixServingTests` in the executable suite checks Unix serving, permissions and preservation of
  foreign endpoints. Different OS identities require
  [separate probes](service-qualification.md#check-separate-local-identities).

## Inspection and replay

[Core paging](../../crates/kuna-core/src/inspection.rs),
[server captures](../../crates/kuna-server/src/inspection.rs) and
[JSON encoding](../../crates/kuna-server/src/diagnostic.rs) check bounded, nonmutating pages,
literal fields, redaction and readiness. `test_bounded_buffers_and_redacted_steady_inspection` in
[the executable suite](../../tests/test_server.py) checks allocation deltas and sensitive markers. A
page describes applied state. It can't identify the cause of one client's miss.

[Operator cases](../../crates/kuna-server/src/server/native_tests/workers/operator.rs) hold all data
slots or operation credits, trickle headers and check slot reuse.
[Blocked output](../../crates/kuna-server/src/server/operator/native_tests.rs) needs a real socket.
`native_operator_trickled_headers_do_not_renew_the_acceptance_deadline` checks slot release and then
expects immediate EOF on a nonblocking peer. It doesn't isolate the exact expiry turn from when the
peer can observe closure. The
[protected diagnosis](../../crates/kuna-server/src/server/native_tests/workers/operator/protected.rs)
is opt-in, not part of `native`.

[Seeded checks](../../crates/kuna-server/src/simulation/seeded.rs) compare independent values and
owners, require named overlaps during exploration and bound settlement.
[Reproduction tests](../../crates/kuna-server/src/simulation/reproduction.rs) check that identity is
flushed before execution. [Replay options](../../crates/kuna-server/src/replay.rs) and
`ReplayEvidenceTests` in the executable suite check the command boundary. Repeating the same
[prefix](simulation.md#replay-a-failure) establishes reproducibility, not correctness, schedule
exhaustion or a restorable process image.

## Access and installation

- [Protected requests](../../tests/test_protected_access.py) check TLS, roles, rotation, decision
  slots, progress during a held decision, verifier loss, partial bodies, credential stripping and
  lost replies. Both `qualify transport` and `qualify protected` run these checks. Neither
  establishes local isolation between users. A controlled verifier doesn't measure password-check
  cost.
- [Permission probes](../../tests/test_access_permissions.py) check kernel access to the store and
  sockets and the actual listening processes. They need an authorized isolated environment, not just
  rendered configuration.
- The [installed trial](../../tests/test_installed_package.py) checks the running binary, settings,
  roles, saturation, restart, failed starts, same-artifact replacement and removal. **Gap:**
  `check_routes` checks denied PUT status before `check_access` writes the same payload. The later
  value alone can't rule out a side effect of the denied PUT.
- The [boot observer](../../tests/test_installed_boot.py) checks a new boot, retained contents,
  conflicting endpoints and retirement. Manual restart isn't reboot. Replacing the same artifact
  isn't cross-version rollback.
- The [two-host launcher](../../tests/qualify_two_host.py) binds an independently supplied recipe to
  the archive and control. Recipe verification alone doesn't execute or qualify a network path.

Follow the [installed procedure](service-qualification.md#check-an-installed-archive) for the
selected archive. The [0.1.0 results](../releases/0.1.0.md) used a different gateway. They don't
qualify this checkout.

## Service cost and reuse

**Sustained service.** The
[numerical criteria](artifact-qualification.md#standalone-final-qualification-criteria) apply to
every window. The [trial](../../tests/kuna_tooling/benchmark/capacity/trial.py) owns population,
faults, retained values and crash recovery. The
[scheduler](../../tests/kuna_tooling/benchmark/capacity/steady.py) must record a missed offer rather
than slow down. The [checker](../../tests/kuna_tooling/benchmark/capacity/evidence.py) checks the
declared plan, digests, outcome inventory, separate GET and PUT tails, occupancy and resources
including the verifier. [Offline controls](../../tests/offline/test_benchmark_capacity.py) include a
fifth offer with four outstanding and a final CPU breach. They don't measure service.

The [consumer](../../tests/kuna_tooling/benchmark/capacity/fixture.py) times scheduled operations
from the slot, including preparation. Auxiliary requests start timing after preparation. For a p99
change, check the exact sorted rank as well as an over-limit value. Out of 400 PUTs the fourth
slowest decides, not the slowest.

**Diagnostics.** [HTTP measurements](measurements.md#http-workloads) compare closed-loop work.
[Dispatch](../../tests/kuna_tooling/benchmark/campaign.py) and the
[required windows](../../tests/kuna_tooling/benchmark/evidence.py) are separate.
[Offline checks](../../tests/offline/test_benchmark.py) challenge missing work and inspection
counts. [Outcome tests](../../tests/offline/test_benchmark_evidence.py) distinguish partial pressure
progress from healthy service. Check the producer and checker separately: a 128-operation PUT window
over 16 keys must count 112 repeats even when all requests succeed. A
[paired recovery comparison](../../tests/kuna_tooling/benchmark/recovery.py) asks about startup and
misses on pre-read files. None of these establishes sustained latency.

**Compiler interoperability.** The [writer journey](../../tests/kuna_tooling/client/journey.py),
[compiler probe](../../tests/kuna_tooling/client/compiler_probe.py),
[upload interruption](../../tests/kuna_tooling/trace_proxy.py) and
[protected client](../../tests/kuna_tooling/protected_client.py) need the released tools. The
[observer](../../tests/kuna_tooling/client/evidence.py) checks outputs against uncached references,
startup traffic, hits, repair and read-only behavior. **Gap:** `verify_reader` checks warm hits but
not independently that warm misses are zero.
[Client evidence tests](../../tests/offline/test_client_evidence.py) aren't compiler runs. Hits
don't establish a faster build or the
[whole-build outage allowance](client-qualification.md#whole-build-outage-qualification).

## Can a check pass without doing the work?

- [Rust routing](../../xtask/src/test_routes.rs) checks selection and ignore status, not execution.
  [Hosted wiring checks](../../tests/offline/test_qualification_run.py) check the configured jobs
  and aggregate, not branch protection. [Coverage and mutations](diagnostics.md) are diagnostics.
- [The runner](../../tests/kuna_tooling/run.py) requires command success. Injecting an exception
  tests reporting, not whether an unchecked nonzero child exit would fail the phase. The
  [outer checker](../../tests/kuna_tooling/verify_evidence.py) checks phase and input agreement.
  [Evidence controls](../../tests/offline/test_evidence.py) reject missing or mismatched work.
  [File controls](../../tests/offline/test_evidence_files.py) check bounded reads of stationary
  files.
- [Resource tests](../../tests/offline/test_resources.py),
  [daemon tests](../../tests/offline/test_server_fixture.py) and
  [proxy cases](../../tests/test_trace_proxy.py) check failure paths. A stopped listener doesn't
  establish handler retirement. Check the actual command, cleanup and
  [retained evidence](evidence.md#read-completed-results) before trusting a run.
