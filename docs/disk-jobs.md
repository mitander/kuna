# Disk jobs and the HTTP driver

When an upload times out, the HTTP driver can reuse the connection slot as soon as it closes the
socket. A disk worker may still be writing from the upload's buffer. If the worker has already
renamed the file, the coordinator still has to update the index, even though the client won't get a
reply.

[Engine](DESIGN.md#one-coordinator-for-the-server-and-simulator) tracks disk operations separately
from requests so the driver can match each result to the right job after a disconnect. To see when a
replacement becomes visible to a new GET, [follow a PUT](DESIGN.md#follow-a-put-in-the-source).

## Operation credits and buffers

A credit reserves space to track one disk operation all the way back to Engine. Taking a job off the
queue makes room in the queue, not in Engine. For Q operation slots:

```text
available + retired + preparing + queued + executing + awaiting_application = Q
```

The server shares eight credits and eight 64 KiB operation buffers across its connections. Engine
checks `0 < buffers_max <= operations_max <= 16` at startup. Every job needs a credit. Body writes,
verification and streaming also need a buffer. Setup, open, publication, close and unlink don't. A
rejected submission through Engine returns the exact job in `Preparing`. Where supported, rollback
restores its resources without applying bytes. The serving driver treats a rejected handoff as
[fatal](#reserve-the-return-trip). Receiving a completion alone restores neither credit nor buffer.

During a GET, a verification job takes the descriptor, hash state and buffer. After verification, a
streaming job returns a chunk. The driver copies it into the connection's output buffer. The extra
copy frees the disk buffer for another job even if the client reads slowly.

If the client leaves, `apply_read` still returns the pin and descriptor to the driver. A worker
closes the descriptor, but only `apply_close` releases the pin and the close job's credit.

The [native close test](../crates/kuna-server/src/server/native_tests/workers.rs) pauses that worker
while a PUT replaces `old` with `newer`. With their 48-byte envelopes the files cost 51 and 53
bytes. The old file still counts against capacity after the worker closes it. Engine releases the
charge when it applies the result.

| After replacement        | Old descriptor | Old reader pins | Free credits | Stored bytes |
| ------------------------ | -------------- | --------------: | -----------: | -----------: |
| Worker about to close    | Open           |               1 |            7 |          104 |
| Worker closed the file   | Closed         |               1 |            7 |          104 |
| Engine applied the close | Closed         |               0 |            8 |           53 |

An unissued open or a failed read without a descriptor can release its pin without a close job.
Private close [fences the key](DESIGN.md#namespace-fences) until applied. Read close needs only its
pin for protection.

## HTTP continuations and passive maintenance

While a request waits for disk, its phase stores only the operation ID. The
[driver](../crates/kuna-server/src/server/jobs.rs) uses that exact ID to find the continuation in a
fixed array. Disconnect gets the cancellation identity there. Inspection sees the same applied
progress the driver uses to resume the request. A pending publication still reports bytes written
but has no upload the client can cancel.

The driver consumes the continuation on return. It takes the matching request out of the pending
phase before trying to encode a reply. If someone else has taken the connection slot, they won't get
the old reply. The driver still applies the result and arranges to close returned files. A short
socket write leaves the unsent output intact.

Credit or buffer pressure can delay preparation. The driver checks the original deadline before
resuming a PUT. On [cancellation](DESIGN.md#cancellation-and-cleanup) it schedules any retained
descriptor for closure. Accepted jobs still have to settle.

Setup and write results return the private file to the request. The next connection turn decides
whether to write more bytes or publish. A fully written PUT or a GET waiting to open a file needs no
socket event. With a free credit and no conflicting fence, the driver polls without waiting so it
can resume the request even if it already consumed the worker wake. A read that can't claim its
initial resources gets 503. After eviction, admission also resumes on the next connection turn
rather than picking more victims while draining completions.

### When all upload workers stall

If the disk workers stall, a PUT can trigger an eviction and still time out before writing any of
its own bytes. The driver checks for stalled workers **before** asking Engine to
[make room](DESIGN.md#making-room-for-a-put).

An eligible PUT waits in its data slot if **every** worker has been executing its current private
setup or body write for at least 2,000 ms. The driver measures from applying `Started` until it
receives that operation's result, even if the request has gone away. Queue time doesn't count. This
is a scheduling heuristic, not a disk health check or a change to readiness.

Each waiter keeps its deadline and input but takes no upload identity, storage, operation credit,
job buffer or reclamation claim. It reports `headers`. The worker wait ends when any of those
operations returns, even on failure. A new job on that worker can't extend the wait. Other pressure
can still delay admission.

Engine checks the key and limits again at admission. Two PUTs for the same key can both wait, but
once one reserves it the other can get 409. An existing conflict, an oversized body or a charge that
could never fit takes the ordinary admission path instead. The
[deferred upload tests](../crates/kuna-server/src/server/native_tests/workers/upload/deferred.rs)
distinguish a stalled job from a long queue.

### Why wait before reading ahead?

A stalled disk write can look like a
[proxy timeout](testing/measurements.md#how-a-storage-stall-produced-two-put-504s). Once the socket
fills, nginx can't forward another byte. Reading ahead frees socket space so nginx can resume
sending. If the driver reads ahead immediately, it can exhaust the allowance well before the
inactivity timeout.

A PUT can read ahead after 1,500 ms of waiting for stalled workers before admission, or after a
private setup or body write has been pending that long **including queue time**. Each wait starts
its own delay. The whole request gets **one** 256 KiB allowance, at most 64 KiB per turn. This
doesn't guarantee a timer refresh, extend Kuna's deadline or improve sustained throughput.

The transfer buffer holds the next body bytes to write (the prefix). The read-ahead buffer holds
later bytes (the suffix). At the allowance or declared length the driver stops polling for input
during the wait. It offers the prefix first, then borrows the saved range for write preparation.
Only after Engine copies the bytes into a job does the driver advance the range. If a close takes
the last credit, those bytes stay in place for the next turn. Ordinary reads wait for both buffers
to drain. EOF checks count all received bytes. Inspection and publication count only applied writes.

### A sender one byte short

A peek can see queued data even when the sender has already stopped one byte short. A truncated PUT
could then evict a live entry before the driver reaches EOF. On the first admission attempt after a
worker wait, [the driver](../crates/kuna-server/src/server/requests.rs) takes one extra nonblocking
input turn if the body is incomplete. It tries up to four reads totaling at most 64 KiB, then peeks
once for EOF if bytes are still missing. Only actual EOF with missing input proves truncation. A
short read or a full buffer doesn't.

The turn spends unused read-ahead first. To make room beyond that, the driver moves the oldest
suffix bytes after the prefix and compacts the suffix once. With a full read-ahead buffer and an
8,037-byte prefix, only `65,536 − 8,037 = 57,499` more bytes fit. Neither moving nor writing those
bytes refills the delayed allowance. The driver never waits for more input before trying admission,
so EOF beyond this turn can still race eviction. Disconnect discards unissued input but doesn't
release an issued job's resources.

### Cleaning up an idle store

Pending closes get first use of returned credits. While a private descriptor awaits close
preparation, admission, publication and private cleanup defer. Otherwise the charge could disappear
before the descriptor did. At most 32 returned or disconnected descriptor owners can wait. The
driver doesn't allocate a retirement record per request.

The last client might have left a private file behind. Cleanup can't depend on the next client
arriving. Maintenance scans at most 16 entries per opportunity, twice per poll turn. If an unlink
needs a credit and none is free, the [poll loop](../crates/kuna-server/src/server.rs) can wait for
worker results. Maintenance resumes at that slot and checks the current entry again. It skips pinned
or fenced corrupt entries rather than waiting for them.

With one credit and two abandoned files, a failed unlink of the first file returns the credit for
the second. The first file stays charged for the next sweep. With fair turns, returning I/O and
credits available to maintenance, each eligible entry gets an attempt. Only successful unlink or
confirmed absence releases the charge.

While a sweep has credit to continue, the driver polls without waiting between chunks. After a
sweep, maintenance waits 100 ms before it can start another. That pause keeps repeated failed
unlinks from spinning. It's a retry delay, not a deadline. The poll loop can start another idle wait
just before the delay expires.

## Native executor protocol

The [native executor](../crates/kuna-server/src/executor.rs) uses bounded `sync_channel`s. Workers
share a receiver mutex only to dequeue, never through I/O. At startup Engine must have no pending
work, readers or uploads. Recovered live files are fine. There are Q input positions and between one
and Q workers. The server uses a queue of eight, four workers and 2 MiB of requested stack per
worker (permitted range 64 KiB to 8 MiB).

### Reserve the return trip

If workers had to wait for room to report a result while the owner waited for them to exit, shutdown
could deadlock. Before `try_send`, reserve **two** return slots: one for `Started`, one for
`Completed` or `Unknown`. One Engine supplies every job, including maintenance and close. A prepared
job holds a credit, so at most Q−1 other jobs can occupy input positions or reserve returns. Even if
no worker dequeues anything, there is room for the job and both notices in the Q input and 2Q return
positions.

The executor still checks both bounds and returns an unissued job on rejection. In the serving
driver that means a broken handoff, not ordinary pressure. It aborts before unwinding the job,
without retrying or promising to drain other results. A full return channel despite a reservation is
also fatal. [Recovery](DESIGN.md#storage-ownership-and-recovery) checks the files left on disk.

Receiving a notification frees transport capacity, not the Engine credit. `Started` precedes the
terminal result for that job. The worker may already be finished before either event is applied.
Engine holds the key fence across submission so no conflicting transition can slip between
acceptance and noncancellable publication.

### A wake byte isn't a result

A nonblocking Unix socket pair wakes the poll loop. Drain wake hints, check the queue once more
before polling and check again after wake. Full wake sockets coalesce hints. A finite poll timeout
covers missing hints. If a worker's wake write fails permanently, the executor stops accepting work.
A result already in the return queue remains known. A failed notification doesn't undo a rename or
authorize retrying it.

Queued jobs, running jobs and returned completions retain the locked store via `Arc<Files>`.
Returned fields drop descriptors before the lease. A caller extracting a completion must keep the
lease until the descriptor closes or transfers to another owner of the store. On delivery failure,
worker-owned returns close on the worker, but the undelivered Engine operations remain unresolved.
Dropping the executor closes input and detaches workers. Channel destruction can drop queued
resources on the destroying thread. `Drop` doesn't promise off-thread close, drain or settlement.

## Worker shutdown

On a recoverable listener or poll failure, the driver stops data admission, cancels requests, drains
and applies known outcomes, schedules descriptor closure and garbage cleanup, closes executor input
and joins finished workers. During drain, only the separate operator listener can serve inspection.
If it fails, the driver continues draining without it. Progress assumes fair turns, returning I/O
and eventually successful cleanup. A stuck call or permanent unlink failure can keep the process
draining with the store locked. Signals terminate Kuna instead of initiating this sequence.

A latched wake failure is different. The driver can apply an already queued completion, but it
aborts the process rather than promising to drain through a broken executor. If the client hasn't
received a PUT acknowledgement, it cannot infer which version is on disk. After process exit the
next owner locks the store and [checks the named files](DESIGN.md#storage-ownership-and-recovery).

A worker exit guard sends a wake before its queues drop and marks failure on an escaping unwind. A
caught job panic or an ambiguous rename latches worker failure before reporting `Unknown` and
retiring the worker. The owner aborts on `Unknown` or an ownership contradiction rather than
unwinding file-bearing locals on the metadata thread. The guard doesn't run on abort. Store leases
last until their owners retire or the process terminates. A kill request isn't proof of retirement.

The [executor tests](../crates/kuna-server/src/executor/native_tests.rs) distinguish a lost wake
with a known result from a panic after rename with no known outcome. Only the first gives Engine a
result it can apply.
