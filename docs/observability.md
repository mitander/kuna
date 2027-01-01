# What could a Kuna observer tell you?

A one-byte PUT just got 507. Kuna says `ready` and has 3,024 bytes to spare. Before buying storage,
look at who holds the **entry slot**.

**Today** you can do that with
[curl and jq](protected-access.md#diagnose-storage-and-resource-pressure).

**Proposal, not implemented:** `kuna-observe` would put the owner next to the charge and show
successive observations beside a workload. Over SSH you could use the same view through the operator
listener. Start with [saved pages](#one-reader-for-files-and-live-probes) and foreground `status`
and `watch`. Defer [host sampling and unattended recording](#what-survives-an-unattended-incident).
Neither would be a release requirement.

## Why did one byte fail?

In the [one-slot example](protected-access.md#why-a-one-byte-put-can-fail), the first client
declares 1,024 bytes and sends one byte, then pauses. A second client sends a one-byte PUT for a
different key. Keep the client's response: **507 with exactly `upload rejected\n`** means it didn't
get a reservation. `file creation failed\n` or `publication failed\n` at the same status calls for
an I/O investigation instead.

For a local development server on port 8080, run this while the first PUT is still open. This is a
shorter view of the existing inspection response, not a way to trigger the failure. For a shared
cache use the [authenticated probe](protected-access.md#connect-clients-and-operators) instead.

```sh
snapshot=$(curl --disable --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8080/_inspect) &&
  printf '%s\n' "$snapshot" | jq '{readiness, core: (.core | {
    stored_bytes, reserved_bytes, disk_bytes_max, admission_rejection_count,
    last_admission_failure, first_entry: .entries[0], first_upload: .uploads[0]
  })}'
```

The guide's summary gives you the byte totals and last refusal. Here you can also match the upload's
`entry` to the private entry by slot **and generation**. Slot zero is useful in this particular
store, not a general way to find the owner.

Mock excerpt from `kuna-observe status --local 8080`, using values from a loopback capture. `0:1`
means slot 0, generation 1 in the named pool:

```text
ready   data open   data slots 2/16 used (includes this probe)
credits 8/8 free   buffers 8/8 free   close debt 0
logical B   stored 0   reserved 1072   limit 4096   spare 3024
entries 0..0 complete   private 0:1 <- upload 0:1 receiving 1/1024 B
rejected attempts 2   last MetadataFull   I/O failures 0
store filesystem   available blocks and inodes unknown
```

- **Why ready?** The [readiness check](DESIGN.md#readiness) doesn't test entry availability. The
  only entry is private and can't be evicted. Its upload reserves 1,024 + 48 bytes even though only
  one body byte has been acknowledged. The second PUT needs just 49 bytes but also a new entry.
- **Why two attempts?** [Admission](../crates/kuna-engine/src/admission.rs) tries the reservation,
  then tries again before looking for a victim. That's one failed PUT here. On a shared store the
  last refusal could belong to another request, even one that ultimately got 201.
- **What changes the result?** Let the first upload finish. For recurring overlap, replay on fresh
  stores. Doubling the byte budget to 8,192 still gives 507. Two entries at 4,096 bytes give 201.
  Neither the spare bytes nor that success measures free space on the device.

## Did the gateway timeout stop the PUT?

A 504 alone can't tell you. The
[two instrumented failures](testing/earlier-results.md#two-puts-outlived-their-504s) were in one
batch of four PUTs before delayed read-ahead. All passed authentication. Two got 201. For the other
two, the driver stopped reading while a worker held a private file operation. Socket backpressure
stopped nginx from forwarding the rest of each body. Its two-second **send** timers expired.

| Worker operation               | Time in worker | Time from nginx timer expiry to worker completion |
| ------------------------------ | -------------: | ------------------------------------------------: |
| Write an 8 KiB chunk           |        6.642 s |                                           4.686 s |
| Create and initialize the file |        6.484 s |                                           4.484 s |

Worker and gateway traces established the waits. The coordinator applied both results within 0.032
ms of completion. Neither upload reached publication. These are historical measurements, not fields
in `/_inspect`. [Read-ahead](disk-jobs.md#why-wait-before-reading-ahead) now buys some room, not
immunity to stalls.

A single `curl` after the incident might find every credit free. Here is what a developer might see
beside a workload instead. **Mock** `kuna-observe watch --local 8080`, abbreviated. This is not a
reconstruction of the run or a view of nginx. Times mark the end of each probe, not job ages.

```text
+00s  ready   6/8 credits free   write 2:9 executing   setup 3:4 executing
+02s  ready   6/8 credits free   write 2:9 executing   setup 3:4 executing
+06s  probe timeout   stale: last success 4s ago   continuity unknown
+10s  ready   8/8 credits free   new baseline
```

The first two rows show work in the last applied phase. A worker could already have finished.
Compare the time window with the client's result and check storage waits and gateway timing. The
probe started at +04s timed out at +06s. That's a failed **inspection**, not a failed PUT. After
four seconds of backoff the credits are free. The observer can't tell what happened to either
upload. Even without a gap, polling can miss an entire publication.

For a new incident the proxy might instead be waiting for response headers. A worker can rename the
file and Kuna can [apply publication](DESIGN.md#how-a-put-becomes-visible) after the caller has
gone. Keep the [local result](client.md#publish-the-result). Don't blindly PUT again. A later
validated GET can establish what's usable **now**, not which PUT published it.

## One reader for files and live probes

The proposal is a separate Rust workspace binary, not a mode of `kuna`. Read one bounded JSON page,
validate it, resolve owners once and render that view. No dependency on Core or Engine internals,
store access, control endpoint or second coordinator. Keep the raw guide usable without the binary.

- `status --file PAGE` reads one local regular file, or `--file -` reads stdin. No network, curl,
  profile lookup or host sampling. Accept a saved response body or the
  [exercise wrapper](../tests/operator_capture.py) with `capture` and finite nonnegative `seconds`.
  That's probe duration, not capture time or proof of authenticity. Label the view **saved**, age
  unknown. Limit either input to 64 KiB including pretty printing. Stop at the first excess byte.
- `status --local PORT` and `status --operator PROFILE` fetch page zero once. An explicit `--slot N`
  selects one page starting at that unsigned 32-bit slot. Check the returned start when nonempty.
  `watch` takes either live source and samples page zero only. No background walk of the entry pool.
  A 256-entry store would otherwise need 16 probes for one attempted view.
- Print plain text to stdout, one complete block per observation, with no terminal controls or
  dependency on color. Put time, source class, freshness and coverage first. Show admission, data
  and operator occupancy, credits and buffers against their limits, close debt, charges, pressure
  owner, active operations and failure counts. Show the PID and both event positions. Distinguish an
  absent operator listener from zero use. Show counts of visible transfers, not invented pool
  limits. Render at most 16 KiB per block. Mark any omitted detail and point to the raw page. Never
  truncate a warning into a success.

### Which records belong together?

Use the [inspection schema](DESIGN.md#inspection-schema), not Rust's in-memory layout. Decode with
`serde` and `serde_json` into observer-owned types for aggregate 4, Engine 4 and Core 1. Require one
complete object, exact integer widths, explicit nullable fields, known tags and the specified
16-element arrays. Reject duplicate fields, trailing data, invalid counts and inconsistent charges
with checked arithmetic. Bound nesting to 16. Refuse unsupported versions and unknown shapes rather
than rendering a best guess. Don't print input strings or parser excerpts.

Follow an occupied operation credit through the
[operation record](../crates/kuna-engine/src/inspection.rs) to its reader or upload when present,
then to the entry. Match each typed `(slot, generation)` and check the operation's entry against the
transfer's. A cancelled upload can leave an operation with no matching current transfer. Don't
attach its successor. A connection slot isn't an identity and a missing connection doesn't settle
I/O. `kind: null` means body write, not a wire tag called `write`. Keep retired credits separate
from busy ones and prepared closes separate from descriptors still waiting for close preparation.

For example, `status --file A.json` on an older
[protected exercise](testing/service-qualification.md#practice-diagnosing-resource-pressure) would
show this chain (mock excerpt from the saved values):

```text
saved   ready   7/8 credits free   close debt 0   stored 106/106 B
close 0:7 executing -> reader 0:1 -> retired entry 0:1   1 pin   51 B
live entry 1:1   55 B   no data connections
```

The reader still pins 51 bytes despite zero close debt. In the exercise the descriptor had already
closed, a fact only the fixture knew. Even a close reported as `awaiting_application` still holds
its credit. To see whether the reader still pins the entry, take a new capture. Rereading `A.json`
can't tell you what changed.

Show the chain so you don't have to match three records by hand. Use the same decoder and ownership
rules for saved pages and live probes.

### What is missing from this page?

Report the actual entry range. Require consecutive slot numbers followed only by null padding. A
non-null `core.next_slot` must follow a full page and equal the next index without overflowing
`u32`. Show it as the next `--slot` to request. An empty page may be beyond the pool. A nonzero
start omits earlier entries. Only a nonempty page starting at zero with no continuation covers the
whole entry pool. Don't infer `entries_max` from a partial page. Check the startup line.

`core.transfers_truncated` refers to the reader or upload pools. Paging entries won't recover those
records. Mark missing owners unknown, not free. Show global stored and reserved totals even with
partial coverage, but don't extrapolate a live, retired or garbage breakdown. Ignore leftover
lengths in free slots.

For example, over SSH, `kuna-observe watch --operator /private/observer.json` might show this
**mock** excerpt based on another saved exercise page:

```text
saturated   data open   operator slots 1/2 used (includes this probe)
credits 0/8 free   setup 8 queued   buffers 8/8 free   reserved 400 B
entries 0..15 partial   next --slot 16   filesystem unknown
```

Reduce concurrency and check for progress. The `queued` count isn't the number of stuck workers. Use
`status` with the same profile and `--slot 16` if you need to see later entries.

Never stitch pages in this version. Even matching `process_id`, `adapter_event_position` and
`core.event_position` can't establish one process lifetime. The data probe itself advances the
adapter position. A PID can recur, even across independent fixtures in one test process. Different
positions or either position at `u64::MAX` preclude combining pages even with independent proof of
continuity.

## Transport and failure behavior

Use the system **curl executable** for both live modes. The [workspace](../Cargo.toml) already has
JSON support and `httparse`, not an HTTP/TLS client. A raw TCP client would solve only the local
half. A new Rust TLS stack or libcurl binding would add dependency, trust-store and packaging work.
The [installed procedure](protected-access.md#verify-and-unpack) already uses curl. Pay for a child
per probe, measure it and keep offline use independent. Start with a separate source build. Shipping
a second executable would require its own archive inventory, attribution and installed checks.

For development, generate `http://127.0.0.1:PORT` only, with no credentials. It competes for a
[data slot](DESIGN.md#readiness) and can itself tip the view to `saturated`. Don't expose the
listener to reach it remotely.

Over SSH, run as an ordinary operator. The private JSON profile supplies only a DNS name or
canonical IPv4 address, port, CA file path and operator-only netrc path. Construct the HTTPS origin
from the host and port. Don't accept arbitrary URLs. Verify the certificate for that host and
require one matching netrc machine, no default account. Use absolute paths under trusted ancestors
and regular files without symlinks. Require caller-owned profile and netrc files of at most 8 KiB
each with no group or other access. Use a separately trusted PEM bundle. Exclude concurrent
replacement and stop before rotating. Never put passwords in arguments or the environment.

Use the [gateway](gateway.md#what-the-gateway-waits-for), not the cache TLS port, a private socket
or membership in the proxy group. The gateway admits one operator authentication upstream at a time.
Kuna's [operator driver](../crates/kuna-server/src/server/operator.rs) has two slots with one second
from backend accept. Inspection takes no Engine credit, but still shares the coordinator. Neither
limit reserves verifier CPU. A refused, slow or closed connection needn't mean the cache process
died.

1. Invoke a trusted absolute curl binary directly with a clean environment and closed stdin. Put
   `--disable` first. Disable proxies (`--noproxy '*'`), globbing, redirects and retries. Restrict
   the protocol to the chosen scheme. Request HTTP/1.1 GET only for `/_inspect` or its checked
   decimal slot. Use `--cacert` and `--netrc-file` only for protected access, never insecure mode.
   No fallback on missing tools, bad credentials or TLS failure.
2. Let curl handle HTTP framing. Check **what curl delivers** with `--include`, not the original
   wire bytes. For example, curl can discard bytes past Content-Length. Bound the pipe as you read
   it to 8 KiB of headers plus the server's 16 KiB body limit. Require successful child exit and one
   HTTP 200 head parsed with `httparse`, JSON content type, one Content-Length matching the entire
   delivered body and no transfer or content coding. Discard curl diagnostics and error bodies.
   Report only fixed categories and numeric status. Never collect unbounded child output.
3. Set a one-second connect limit and a two-second whole-probe deadline including launch and body
   receipt. Enforce it in the parent as well as curl. This is a proposed sampling cutoff, not the
   guide's three-second command or proof of the protected exercise's latency target. On expiry,
   overflow or stop, close pipes, terminate and reap the child before reuse. No replacement while
   retirement is uncertain. A blocked OS call can delay retirement, not extend sample validity.

### When to trust the display

Start immediately, then every two seconds locally or ten seconds through the gateway. Use a
monotonic clock, one probe in flight and no catch-up bursts. Skip occupied ticks. After a transient
failure back off to twice the interval, doubling to at most 60 seconds. Reset on a good page. Stop
on credential refusal, certificate failure, bad configuration or incompatible data rather than
repeatedly running expensive checks.

Show probe duration and time since last success. Mark the last good page **stale** on the first
failure or when a scheduled update misses its deadline. Never refresh its timestamp, carry forward
`ready` as current or fill the gap with zeroes. A frozen display can't update its own age. Include
UTC observation times so a reader can spot a stopped feed. `draining` is a valid observation, not
proof of shutdown. Keep probing until stopped. Loss of the endpoint doesn't prove retirement. Follow
the [shutdown checks](protected-access.md#stop-and-restart) before touching sockets.

Keep just the last good view in memory for comparison and stale reporting. Mark a new baseline on
gaps, target or PID changes, counter regression, saturation of the relevant counter or observer
restart. Otherwise the rows still show separate samples, not verified continuity. Without an
independently witnessed server lifetime, don't subtract counters, time a particular job or follow an
identity across rows. The example's repeated `2:9` is a reason to look again, not a measured
two-second wait.

Report errors on stderr. `status` exits 0 for a valid observation, including partial coverage or
non-ready state, not for successful service. Exit 2 for usage or configuration, 3 for unavailable
transport or refusal, 4 for invalid or unsupported input and 1 for local I/O or output failure.
Don't print a partial success on acquisition failure. `watch` reports transient gaps in the stream,
uses the same fatal exits and stops taking samples on interrupt or termination. Retire the child and
close output before exiting 130 or 143 respectively. A broken pipe ends the watch. Don't queue
frames for a slow terminal.

## What survives an unattended incident?

Today, only what someone collected. The [gateway profiles](gateway.md#proxy-transport-choices) turn
access logging off. A surviving process may still report cumulative failures and the last tag, not a
timestamped request history. Socket errors count too. After restart even those counters are gone.
Recovery reconstructs stored values, not the sequence of requests. Keep client results and any
independent host observations. Foreground watch alone would add no durable evidence.

### Optional recording

If operators need to see the run-up to a failure, let a supervisor run the same protected watch with
an explicit private recording directory **outside the store**. In recording mode suppress the
foreground stream so a supervisor doesn't also log every frame. Write one versioned JSON summary per
attempt: UTC, elapsed milliseconds, sequence within this run, probe result, coverage, PID,
readiness, occupancy, phase counts, logical byte totals and failure counters when available. A
failed probe gets its own record without data from the last success. If host sampling is enabled
include its values and age, or an explicit unavailable flag. Omit transfer and operation IDs. No raw
pages, keys, fingerprints, paths, request text, credentials or arbitrary labels.

Use two alternating files of at most 360 newline-delimited records each, 2 KiB per record including
the newline. Headers and run markers count. That's at most 1,440 KiB of contents and roughly one to
two hours once full at ten seconds without gaps. Require an exclusive writer, a dedicated 0700
directory and private, singly linked 0600 regular files. Never follow links or truncate unknown
files.

Start in an empty directory with file generations 0 and 1 in versioned headers. Append to the newer
file. Before it would overflow, reuse only the older file with the next generation. Order by
generation then line, never by wall time or a per-run sequence. On restart require two valid files
with consecutive, nonwrapping generations in the expected even and odd slots. Mark the new run. On
ambiguous order, exhaustion, a torn record or an interrupted rotation that left an invalid pair,
refuse to resume and preserve both files. A reader can still report complete records and flag gaps
or an incomplete tail. Summaries aren't input for `status --file`.

Don't block probing on storage. Allow one record pending behind one writer. Count drops in the next
successful record. Report a failed sink separately and stop recording on write error. On shutdown
stop intake, finish pending output if possible and join the writer. A stuck write can delay exit.
Only complete retained records are evidence. No promise of a final sample, power-loss durability or
coverage between probes. A gap can also mean the observer stopped. Use an external freshness check
if silence itself matters. This is an optional incident aid, not a service dependency or release
gate.

### Optional host samples

On Linux, sample locally under existing permissions, never from a PID or path supplied by a capture.
Require an operator-selected service instance and store mount. Check a supervisor-held process
identity across each sample, in the same host and PID namespace. Reject a mismatch with the probe
PID. Sample process CPU time, resident bytes and available filesystem blocks and inodes at most once
every ten seconds. Record the block size and use checked conversions. Label source, time and age
separately. Never scan store files. Missing permission, a changed mount, PID reuse or an unverified
association means **unknown**, not zero. Don't delay HTTP for a host sample or keep starting helpers
behind a blocked one.

Report CPU seconds per elapsed second only across verified samples of the same process. RSS isn't
`application_allocated_bytes`, which totals bytes requested over time. Filesystem availability isn't
the logical budget or a promise that the next write will succeed. Don't attribute a device stall to
a particular PUT from a coincident sample.

## What would need new evidence?

The proposed viewer reads existing inspection fields without changing Core or Engine. It doesn't add
request or publication counters. If Kuna adds those later, keep the two questions separate:

- **What did Kuna answer?** Count one terminal server outcome per data request, including no
  complete reply, by fixed method and status classes. Exclude inspection. Sending a response doesn't
  prove delivery. Count admission attempts and I/O failures separately.
- **What became visible?** Count applied publication successes and known failures at the server's
  completion boundary, including after disconnect. An unknown rename can abort the process without a
  final sample. Don't derive this count from 201s or use an aggregate to settle an individual PUT.

Two other questions need evidence from outside Kuna:

- **Where did time go?** Gateway authentication, upstream send and response waits need independent
  gateway evidence. Protected probe duration includes process launch, connection and authentication.
  It isn't a worker timer. Use bounded, temporary tracing for a specific question before adding
  counters.
- **Did a client reuse useful work?** Only the client can validate the result and measure avoided
  work. The [controlled 404 example](configuration.md#which-limit-evicted-my-file) gives identical
  misses for an evicted and an unwritten key. An aggregate count can't tell you which happened to
  your key. Check publisher behavior and recipe agreement, then vary one limit on fresh stores.
  Don't add a server miss-history signal.

Any later counters need fixed cardinality, units, saturation and restart rules and protected access.
No log index, key history, embedded web server or public metrics endpoint.

## How to check the proposal

- Compare the same saved cases through the guide and the viewer with fresh, blinded readers. Record
  the resource, evidence, next action, uncertainty, wrong turns and effort before revealing causes.
  Include the pinned close before and after application, failed cleanup with 51 bytes of garbage,
  queued setups and drain. Use independent files, charges and client results as the answers.
- Check exact limits and one past them, malformed fields, duplicate names, unknown versions, null
  slots, invalid continuations, missing pages, slot reuse, PID reuse and saturated counters. Verify
  no network or child for saved input. Inspect stdout, stderr, child arguments and retained files
  with redaction markers. Check refusal, truncated and slow replies, restart, blocked output, full
  storage and shutdown during a probe. Restart with two full files after a clock reversal. Interrupt
  rotation and verify ambiguous files stay untouched. Observe actual child retirement, open
  descriptors, retained bytes and gaps.
- Compare identical offered work without observation, with local probes and through the protected
  gateway at the proposed cadence. Vary frequency and add host sampling and recording separately.
  Measure successful service, missed offers, client and probe tail latency, slot refusals, CPU and
  RSS for observer, curl, verifier, gateway and server, plus bytes written. Include saturation and
  concurrent operator access. Reduce frequency or drop the feature if observation changes the
  diagnosis or breaks the workload's service budget. Don't credit a fast rejection as useful work.

Use the [checks for the affected boundary](TESTING.md#required-checks-for-a-change) and the existing
[protected exercise](testing/service-qualification.md#practice-diagnosing-resource-pressure). The
open design decision is whether the saved and live views justify a separate tool and its curl
dependency. Decide on unattended retention and host access independently, based on what a real
incident still leaves unanswered.
