# Which test checks a guarantee?

A store with two entries can evict the wrong file and still report the right entry count. To check
[eviction age](#storage-limits-and-victim-selection), look for a test that predicts **which keys**
survive. To check [replacement](#publication-and-reader-lifetime), follow both the old reader's pin
and the bytes each client receives.

This map points to assertions in this checkout, not results from a particular run. Search the linked
files for the named tests or functions. [Design](../DESIGN.md) explains the contracts.
[Testing](../TESTING.md#required-checks-for-a-change) selects the required commands and review.

## Find a test

Follow the behavior link for what the tests establish and where they stop. The file links take you
to the checks themselves. Use [focused tests](../DEVELOPMENT.md#run-focused-tests) to run one group
or method.

| Behavior                                                                      | Start here                                                                                                                                             | Also check                                                                                                                                                                                                                      |
| ----------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [Eviction and limits](#storage-limits-and-victim-selection)                   | [Admission](../../crates/kuna-engine/src/admission/tests.rs) and [retention histories](../../crates/kuna-server/src/simulation/operations.rs)          | [StorageLimitTests](../../tests/test_server.py)                                                                                                                                                                                 |
| [Replacement and cancellation](#publication-and-reader-lifetime)              | [Readers](../../crates/kuna-server/src/simulation/reads.rs) and [workers](../../crates/kuna-server/src/server/native_tests/workers.rs)                 | [PublicationTests and UploadCancellationTests](../../tests/test_server.py)                                                                                                                                                      |
| [Deadlines](#deadlines-and-progress)                                          | [Server deadlines](../../crates/kuna-server/src/server/native_tests/deadlines.rs)                                                                      | [RequestDeadlineTests](../../tests/test_server.py) for the client watchdog                                                                                                                                                      |
| [HTTP and Unix sockets](#request-and-response-bytes)                          | [Parser](../../crates/kuna-server/src/protocol.rs)                                                                                                     | [ProtocolTests and UnixServingTests](../../tests/test_server.py)                                                                                                                                                                |
| [Recovery](#worker-failure-and-recovery)                                      | [Crash during replacement](../../crates/kuna-server/src/server/native_tests/workers/replacement.rs)                                                    | [RecoveryTests and PublicationTests](../../tests/test_server.py)                                                                                                                                                                |
| [Inspection and replay](#inspection-and-replay)                               | [InspectionTests, ReplayEvidenceTests and ReplayHandoffTests](../../tests/test_server.py)                                                              | [Readiness and counters](../../tests/offline/test_server_inspection.py)                                                                                                                                                         |
| [TLS, roles and disconnects](#access-and-installation)                        | [ProtectedAccessTests](../../tests/test_protected_access.py) and [Unix peers](../../tests/test_transport_backend.py)                                   | [Gateway](../../tests/offline/test_protected_gateway.py), [redaction](../../tests/offline/test_protected_redaction.py) and [case selection](../../tests/offline/test_protected_entrypoint.py)                                   |
| [Installation and reboot](#access-and-installation)                           | [Archive](../../tests/test_installed_package.py), [permissions](../../tests/test_access_permissions.py) and [boot](../../tests/test_installed_boot.py) | [Pre-start policy](../../tests/offline/test_installed_runtime.py), [package](../../tests/offline/test_installed_package_observer.py) and [boot observers](../../tests/offline/test_installed_boot_observer.py)                  |
| [Compiler reuse](#service-cost-and-reuse)                                     | [Plain](../../tests/kuna_tooling/client/journey.py) and [protected builds](../../tests/kuna_tooling/protected_client.py)                               | [Builds](../../tests/offline/test_client_builds.py), [evidence](../../tests/offline/test_client_evidence.py), [commands](../../tests/offline/test_client_commands.py) and [sccache](../../tests/offline/test_client_sccache.py) |
| [Sustained capacity](#service-cost-and-reuse)                                 | [Trial](../../tests/kuna_tooling/capacity/trial.py) and [scheduler](../../tests/kuna_tooling/capacity/steady.py)                                       | [Timing and limits](../../tests/offline/test_capacity_trial.py), [operations](../../tests/offline/test_capacity_operations.py) and [measurements](../../tests/offline/test_measurement.py)                                      |
| [Missing work or incorrect results](#can-a-check-pass-without-doing-the-work) | [Runner](../../tests/kuna_tooling/run.py) and [checker](../../tests/kuna_tooling/verify_evidence.py)                                                   | [Dispatch](../../tests/offline/test_qualification_run.py), [results](../../tests/offline/test_qualification_evidence.py) and [file reads](../../tests/offline/test_qualification_files.py)                                      |
| Contributor tools                                                             | [CommandLineTests and ReadmeTests](../../tests/test_server.py)                                                                                         | [Markdown](../../tests/offline/test_markdown.py) and [terminal output](../../tests/offline/test_terminal.py)                                                                                                                    |
| Fixture startup and cleanup                                                   | [FixtureReadinessTests](../../tests/test_server.py)                                                                                                    | [Resource retirement](../../tests/offline/test_resources.py)                                                                                                                                                                    |

`ci` runs Rust units, simulation and offline tests of the Python tools. `native` runs the Rust
adapter tests, the executable suite and Unix peer tests.
[Linux qualification](../TESTING.md#run-linux-qualification) exercises specific routes. Neither a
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

**What if eviction fails?** In Engine's admission tests,
`unit_pressure_rollback_and_stale_cancellation_cannot_release_another_owner` exercises rollback
before issue. The worker case
`native_worker_failed_pressure_unlink_preserves_the_value_and_releases_the_attempt` removes A and
puts a directory in its place to force unlink failure. It checks 507, the retained charge and the
other three payloads, then restores A itself before a successful retry. It can't show that A's bytes
survived the failure.

**Which limit applied?**

- [Option tests](../../crates/kuna-server/src/configuration.rs) check startup limits. In the
  [executable suite](../../tests/test_server.py),
  `test_startup_rejects_invalid_limits_before_recovery_and_bind` expects a limit error even with the
  port occupied. The unmarked directory and the marked store's private file must be unchanged.
- [Core](../../crates/kuna-core/src/lib.rs) checks literal charges in
  `unit_upload_empty_store_charge_boundaries`. An empty body costs 48 bytes. In
  `test_upload_exceeding_disk_budget_skips_eviction`, a charge of 105 bytes in a 104-byte store must
  not displace either file. Exceeding the object limit gives a different error.
- `test_entry_and_byte_limits_are_independent_and_survive_restart` predicts the newest keys that fit
  before the crash. It checks the exact filenames, stored bytes, charges and GETs on both sides of
  restart. `test_pressure_admission_reclaims_the_three_oldest_values` checks a single PUT that needs
  three victims.
- `test_pressure_evicts_recovered_values_before_new_publications` recovers A and B in a full
  two-entry store. Either can go when C arrives. After D, only C and D may remain. The inventory
  check waits for each GET's pin to settle before the next PUT. When the budget shrinks **during**
  recovery, `test_recovery_discards_excess_value_when_byte_budget_shrinks` accepts either whole
  survivor because recovery doesn't promise a directory order.

**Could a refusal be wrong even when every total balances?** The
[seeded histories](../../crates/kuna-server/src/simulation/seeded.rs) use
[modeled owners](../../crates/kuna-server/src/simulation/seeded/oracle.rs) to predict which refusals
are possible before a direct reservation or read. A skipped scheduler choice isn't a refusal. See
`sim_cancelled_write_holds_entry_not_upload_slot`: a cancelled write still costs an entry after the
write returns and after a failed cleanup. Only successful cleanup makes that entry available again.
In `sim_read_hit_and_miss_need_credit_before_open`, a fence takes precedence over credit exhaustion.
Once a write returns its credit, both a miss and an unfenced hit must work.

## Publication and reader lifetime

**Which version is visible?** In the
[fixed histories](../../crates/kuna-server/src/simulation/operations.rs),
`sim_lifecycle_fences_physical_namespace_until_application_and_preserves_pins` holds the result
between rename and application. Engine reports `Busy` for a new open on the same key. The old reader
still owns the old version. [Native publication tests](#publication-files) check actual files,
inodes and descriptors. In the [executable suite](../../tests/test_server.py),
`test_open_get_finishes_old_value_after_same_length_replacement` distinguishes equal-sized bodies. A
successful PUT doesn't imply the previous file is free.

**Can a reused ID change a different operation?** See
`unit_distinct_identities_revalidate_each_reused_pool` in [Core](../../crates/kuna-core/src/lib.rs)
and the [typed application tests](../../crates/kuna-engine/src/lifecycle.rs). Check the generation,
phase and exact outcome. A balanced total doesn't identify its owner. For credit and buffer reuse,
see `unit_operation_credit_query_waits_for_rollback_or_application` in
[Engine](../../crates/kuna-engine/src/lib.rs) and
`sim_private_write_credit_and_buffer_exhaustion_return_resources` in the fixed histories.

**Who settles cancelled work?**
[Cancellation checkpoints](../../crates/kuna-server/src/simulation/debug.rs) show 58 bytes still
charged after cancellation, then a different upload at zero progress after the late write.
`sim_cancelled_write_keeps_cleanup_blocked_through_late_result_and_slot_reuse` in the fixed
histories also attempts premature cleanup. The fixed lifecycle history rolls back an unissued
publication and prepares it again with the same file.
[Worker tests](../../crates/kuna-server/src/server/native_tests/workers.rs) check that an accepted
publication settles without replying to a reused connection. A failed private unlink keeps the
charge.

**Does cleanup need another client?** The executable's
`test_upload_cancellation_cleans_up_without_request_traffic` observes private-file removal without
new traffic. It checks charges only after requesting inspection. For settlement without that
request, see `native_worker_held_setup_allows_other_http_then_disconnect_settles_without_traffic` in
the worker tests. With one credit and the first unlink blocked by a directory,
`native_idle_cleanup_reaches_the_next_file_despite_repeated_unlink_failure` in the
[driver tests](../../crates/kuna-server/src/server/native_tests.rs) checks that the second file and
its charge disappear while the first stays charged.

**Limit:** the [driver](../../crates/kuna-server/src/server.rs) checks close debt before cleanup.
The seeded history drops its modeled file before attempting cleanup in `reap_garbage`. That isn't
evidence that Engine alone can detect a file still held by its caller.

**When is the last pin released?**
[Read histories](../../crates/kuna-server/src/simulation/reads.rs) cover cancelled open,
verification, streaming, close rejection and lost results. In the worker tests,
`native_worker_close_holds_pin_and_credit_before_and_after_physical_closure` checks both sides of
actual close. Check [the accounting example](../disk-jobs.md#operation-credits-and-buffers) against
application, not socket retirement.

<a id="publication-files"></a>

**Did execution close the publication file?** In the
[worker tests](../../crates/kuna-server/src/server/native_tests/workers.rs),
`native_worker_late_publication_settles_without_responding_to_the_reused_slot` pauses after rename
but before delivery. The visible name must refer to the original private inode with the expected
body and envelope. After the new GET succeeds, the old reader still has its bytes and charge.

On [known failure](../../crates/kuna-server/src/server/native_tests.rs),
`native_publication_errors_preserve_old_value_and_charge_until_cleanup_retry` checks the private
inode, partial or complete envelope and old value **after application**. Both tests check that the
original descriptor no longer names the file. A hard link prevents inode reuse. The failure test
would catch a leak of that descriptor, but not a close delayed until application.

**Corrupt or unavailable?**
[Native read cases](../../crates/kuna-server/src/server/native_tests/reads.rs) check the envelope,
cleanup and delayed corruption after replacement. The worker I/O case retries a fresh read of an
unchanged value. `test_replacement_survives_restart_but_corrupt_values_are_discarded` in the
executable suite distinguishes 500 then 404 from an incomplete body after 200. Verification before
headers doesn't establish complete delivery.

## Deadlines and progress

- **Setup or final write returns at expiry.** In the
  [controlled deadlines](../../crates/kuna-server/src/server/native_tests/deadlines.rs),
  `native_expired_setup_neither_writes_a_prefix_nor_publishes_an_empty_body` checks the next offered
  job, not just the missing 201. The final-write case also checks the old inode.
- **A credit returns.** `native_eviction_needs_a_live_turn_when_close_returns_the_last_credit`
  checks the eviction offer just before, at and after expiry. In the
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
  `native_put_keeps_saved_bytes_when_close_takes_the_last_credit_twice` checks the saved range and
  the next write after two failed preparations, then reads the complete file.
- **A read waits for a fence.**
  [Open and publication](../../crates/kuna-server/src/server/native_tests/namespace.rs) and
  [worker GETs](../../crates/kuna-server/src/server/native_tests/workers.rs) check same-key waiting,
  progress on another key and replies to half-closed clients.

**Does a quiet PUT expire during a wait?** In `native_idle_put_expires_across_one_poll` the
[driver](../../crates/kuna-server/src/server.rs) applies a write before polling. The test clock
advances from 9,900 to 10,000 ms on return with no ready descriptors. The request must close on that
turn. This doesn't test a completion arriving during the wait or measure service latency.

## Worker failure and recovery

- **Can the executor accept the last job?** In the
  [executor cases](../../crates/kuna-server/src/executor/native_tests.rs),
  `native_executor_every_credit_has_input_and_both_returns_before_dequeue` holds the worker, fills
  both input positions, then lets the worker retire before taking any of the four events. A stopped
  endpoint returns the exact job. The driver's fatal-policy test requires process termination on
  that rejection, without owner unwind.
- **Known result or unknown outcome?** The executor cases cover missing and coalesced wakes, broken
  delivery, panic, ambiguous rename and store lock lifetime. A broken wake can leave a known result
  in the queue. A missing result isn't permission to release its credit or retry a rename.
- **Can the driver finish?**
  [Drain and fatal-policy tests](../../crates/kuna-server/src/server/native_tests/workers.rs)
  distinguish returning I/O, cleanup, closure and join from process termination. Drain assumes fair
  turns, returning I/O and eventual cleanup success. A deadline doesn't make those assumptions true.
- **What survives process death?**
  [Replacement crash cases](../../crates/kuna-server/src/server/native_tests/workers/replacement.rs)
  kill a child before and after rename and exercise broken wake and ambiguous rename. The parent
  checks exit and absence of a reply. A new process reads the expected version and replaces it. The
  parent checks the new body on disk after that process exits. This isn't power-loss durability.
- **May recovery claim these files?** [Format units](../../crates/kuna-server/src/files.rs) check
  literal envelope bytes and canonical private names.
  [Startup I/O tests](../../crates/kuna-server/src/server/native_tests.rs) distinguish failure from
  corruption. The [executable](../../tests/test_server.py)
  `test_recovery_accepts_valid_envelopes_and_refuses_unowned_storage` supplies independently encoded
  bytes, checks exclusion of a second process and preserves an unknown file. An unknown name can
  stop startup even if the server wrongly claimed the directory first. For an unmarked store, the
  test checks that every filename and byte remains unchanged and no marker appears. See
  [recovery limits](../DESIGN.md#storage-ownership-and-recovery).

## Request and response bytes

- [Parser units](../../crates/kuna-server/src/protocol.rs) cover method, target, fanout, header and
  length boundaries. [Data request units](../../crates/kuna-server/src/server/requests.rs) vary the
  received prefix and check the selected action or rejection.
  [Response units](../../crates/kuna-server/src/server/response.rs) independently check encoded
  bytes, collection output and short buffers.
- In the [executable suite](../../tests/test_server.py),
  `test_server_rejects_malformed_framing_oversized_uploads_and_traversal` distinguishes an invalid
  target from a miss by the two 404 bodies. Parsed bodies alone don't prove framing or EOF.
  `test_rejected_requests_preserve_cached_bytes_and_storage_charges` compares the store and
  inspection before a healthy retry.
- `test_upload_charge_includes_envelope_even_for_empty_bodies` exercises empty and exact-fit
  uploads. `test_object_round_trips_at_maximum_size` puts 64 MiB through the executable and checks
  the length and digest of the streamed GET. The malformed-framing case declares one byte over the
  limit. `test_proxy_limits_upload_bytes_reaching_upstream` in the
  [protected suite](../../tests/test_protected_access.py) tests the gateway with a controlled
  upstream, not Kuna. Neither measures latency. The
  [qualification workload](artifact-qualification.md#standalone-final-qualification-criteria) has a
  smaller body range.
- `UnixServingTests` in the executable suite checks Unix serving, permissions and preservation of
  foreign endpoints. Different OS identities require
  [installed probes](service-qualification.md#check-an-installed-archive).

## Inspection and replay

[Core paging](../../crates/kuna-core/src/inspection.rs),
[server captures](../../crates/kuna-server/src/inspection.rs) and
[JSON encoding](../../crates/kuna-server/src/diagnostic.rs) check bounded, nonmutating pages,
literal fields, redaction and readiness.
`test_inspection_redacts_secrets_and_reports_bounded_allocations` in
[the executable suite](../../tests/test_server.py) checks nonzero startup counters, allocation
deltas and sensitive markers. A constant positive reading could also pass those limits.
[`native_inspection_counts_a_known_allocation`](../../crates/kuna-server/src/server/native_tests.rs)
checks that both reported counters advance across a known allocation. Concurrent tests share the
allocator, so that check establishes a lower bound, not an exact count.

A page describes applied state. In the [driver](../../crates/kuna-server/src/server/jobs.rs),
`unit_pending_request_mapping_retains_cancellation_and_progress` checks that four applied bytes and
three in flight report four, not seven. That mapping can't detect delivery to a reused slot.

[Operator cases](../../crates/kuna-server/src/server/native_tests/workers/operator.rs) hold all data
slots or operation credits, trickle headers and check slot reuse.
[Blocked output](../../crates/kuna-server/src/server/operator/native_tests.rs) needs a real socket.
`native_operator_trickled_headers_do_not_renew_the_acceptance_deadline` advances a test clock while
checking that the server consumes real input through 999 ms after acceptance. At 1,000 ms the same
poll turn must release the slot and close the original descriptor. The Unix peer must then read EOF
without another server turn. The two-second guard bounds the test, not service latency. The
[protected diagnosis](../../crates/kuna-server/src/server/native_tests/workers/operator/protected.rs)
is opt-in, not part of `native`. It checks a complete authenticated response with all eight credits
held (C) and during drain with a setup job held (D). For all 16 data slots occupied with credits
free, run `test_operator_access_remains_authenticated_during_data_saturation` in
`qualify transport`.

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
- The [installed trial](../../tests/test_installed_package.py) checks the running binary, settings,
  roles, saturation, restart, failed starts, same-artifact replacement and removal. It runs
  [permission probes](../../tests/test_access_permissions.py) under distinct OS identities against
  the actual service sockets and store. `check_routes` compares file names and digests after each
  denied PUT, before the writer publishes different bytes. This detects a changed store, not whether
  a request reached the backend.
- The [boot observer](../../tests/test_installed_boot.py) checks a new boot, retained contents,
  conflicting endpoints and retirement. Manual restart isn't reboot. Replacing the same artifact
  isn't cross-version rollback.

Follow the [installed procedure](service-qualification.md#check-an-installed-archive) for the
selected archive. The [0.1.0 results](../releases/0.1.0.md) used a different gateway. They don't
qualify this checkout.

## Service cost and reuse

**Sustained service.** The
[numerical criteria](artifact-qualification.md#standalone-final-qualification-criteria) apply to
every window. The [trial](../../tests/kuna_tooling/capacity/trial.py) owns population, faults,
retained values and crash recovery. The [scheduler](../../tests/kuna_tooling/capacity/steady.py)
must record a missed offer rather than slow down. The
[checker](../../tests/kuna_tooling/capacity/evidence.py) checks the declared plan, digests, outcome
inventory, separate GET and PUT tails, occupancy and resources including the verifier.
[Offline controls](../../tests/offline/test_capacity_trial.py) run the scheduler and consumer
against a manual clock and substitute the HTTP exchange. They check that a replacement delay spends
part of the slot's request budget, a fifth offer with four outstanding fails and the final CPU
sample can still fail the window. They don't measure service.

The [consumer](../../tests/kuna_tooling/capacity/operations.py) times scheduled operations from the
slot, including preparation. Auxiliary requests start timing after preparation. The offline checks
vary how many requests exceed the limit by 1 ms. The fourth slowest of 400 PUTs and eighth slowest
of 800 GETs decide. Separate controls lower free space by one byte or one inode at the population
and steady floors.

[Response controls](../../tests/offline/test_capacity_operations.py) challenge truncated responses
and same-length wrong values. They also distinguish a rejected PUT from a later storage failure with
the same 507 status. The [executable suite](../../tests/test_server.py) checks the
[total allocation allowance](../DESIGN.md#memory-accounting) across concurrent PUTs and GETs.
Allocation counters don't measure RSS or latency.

**What does a capacity pass leave open?** The [transport test](../../tests/test_protected_access.py)
in `qualify capacity` times inspection with all 16 data slots full but eight credits available. The
[operator criterion](artifact-qualification.md#standalone-final-qualification-criteria) also covers
exhausted credits and drain. Run the
[separate protected exercise](service-qualification.md#practice-diagnosing-resource-pressure) to
check those conditions.

After each settled-store crash, the [restart timer](../../tests/kuna_tooling/capacity/operations.py)
starts before launching Kuna. Within 30 seconds, a complete protected operator response must
identify the restarted process and report `readiness: "ready"` and `data_admission_open: true`
together. The trial then checks the files, rebuilt index and readback separately.

**Compiler interoperability.** Run both the
[plain client](../../tests/kuna_tooling/client/journey.py) and
[protected client](../../tests/kuna_tooling/protected_client.py) on Linux. The
[observer](../../tests/kuna_tooling/client/evidence.py) checks complete outputs against uncached
references and requires actual hits. The protected reader must also miss on changed inputs without
writing. [Offline client checks](../../tests/offline/test_client_builds.py) exercise command failure
and a store change during reader shutdown. The
[observer tests](../../tests/offline/test_client_evidence.py) reject a clean rebuild with the right
bytes but no hits. Hits don't establish a faster build or the
[whole-build outage allowance](client-qualification.md#whole-build-outage-qualification).

## Can a check pass without doing the work?

- [Documentation checks](../DEVELOPMENT.md#check-documentation) run in `ci`. The
  [Markdown tests](../../tests/offline/test_markdown.py) distinguish a broken link from the same
  text inside a code block. A clean build can't tell you whether an internal caller knows who owns a
  rejected job or whether a diagram shows the reply too early.
- [Rust routing](../../xtask/src/test_routes.rs) checks selection and ignore status, not execution.
  [Hosted wiring checks](../../tests/offline/test_qualification_run.py) check the configured jobs
  and aggregate, not branch protection. [Coverage and mutations](diagnostics.md) are diagnostics.
- [Runner tests](../../tests/offline/test_qualification_run.py) distinguish a child that exits 17
  from one that exits zero but omits completion. The first stops the run at the failed phase. The
  second must fail [verification](../../tests/kuna_tooling/verify_evidence.py) after every phase
  passed. [Evidence tests](../../tests/offline/test_qualification_evidence.py) challenge the checker
  directly with missing or mismatched files. Both use
  [one phase inventory](../../tests/offline/qualification_fixture.py) independent of the runner and
  checker. [File controls](../../tests/offline/test_qualification_files.py) check bounded reads of
  stationary files.
- [Resource tests](../../tests/offline/test_resources.py),
  [daemon tests](../../tests/offline/test_server_inspection.py) and
  [transport backend tests](../../tests/test_transport_backend.py) check failure paths. For example,
  an inspection returning 503 with malformed JSON must fail on status first. A receiving socket
  checks that the interrupted PUT really carries a prefix under the original Content-Length. Check
  the actual command, cleanup and [retained evidence](evidence.md#read-completed-results) before
  trusting a run.
