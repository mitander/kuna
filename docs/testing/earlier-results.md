# Earlier test results

These runs explain design choices and identify older measurements. **None qualifies this checkout.**
For measurements on the first release, see the
[0.1.0 release notes](../releases/0.1.0.md#performance-measurements). For a new run,
[pick the check for the change](../TESTING.md#required-checks-for-a-change).

## Two PUTs outlived their 504s

Before [delayed read-ahead](../disk-jobs.md#why-wait-before-reading-ahead), an instrumented Kuna and
nginx ran on Debian 13 with two vCPUs, 2 GiB RAM, no swap and ext4. The client sent four
4,194,256-byte PUTs at a time. Every ten seconds another process started rewriting a separate 768
MiB file and called `fdatasync` after the last write. Logs stayed on tmpfs. The
[sustained trial](measurements.md#how-a-storage-stall-produced-two-put-504s) doesn't collect these
worker and timer traces or identify which nginx wait expired.

The verifier accepted all four requests in one batch. Two returned 201. For the other two, the
driver saw queued input while workers were still busy:

| Pending operation                      | Body bytes read | Time in worker | Time from nginx expiry to worker completion |
| -------------------------------------- | --------------: | -------------: | ------------------------------------------: |
| Write an 8 KiB chunk                   |       2,179,072 |        6.642 s |                                     4.686 s |
| Create and initialize the private file |           8,037 |        6.484 s |                                     4.484 s |

Repeated samples showed two workers waiting in the filesystem journal routine `do_get_write_access`.
For each failed PUT, nginx returned from `epoll_wait` with no ready events, checked the active
two-second send timer just past its deadline and returned 504. The coordinator applied both results
within 0.032 ms of worker completion. Neither upload reached publication.

The inline-authentication run completed 256 PUTs. The separate-verifier run stopped after 74
successes and two 504s. The write schedule matched, but the longest competing `fdatasync` took 1.889
s in the first run and 7.420 s in the second. The same keys didn't encounter the same stalls. The
traces explain these two failures, not other 504s or which profile is faster.

## One timeout per lookup

This experiment used [sccache #2953](https://github.com/mozilla/sccache/pull/2953) at merge revision
`dac6c807c65f5c9009efe492f458288a3c16248a`, **not** the
[0.18.0 fixture](client-qualification.md#client-timeout-boundaries). Its
`SCCACHE_CACHE_READ_TIMEOUT_SECS` starts again on each lookup and doesn't cover startup or writes.

Four independent chains of eight Rust libraries built with four Cargo jobs, fixed compiler-visible
paths and no incremental compilation. Compiler and executable outputs matched worker-local uncached
controls. The unoptimized research executable SHA-256 was
`db64b9b0d140131a32be9f675576d54d27756d981099cffe3eb112c2ab95cb63`.

| Observation                           | Elapsed seconds | Additional seconds against uncached |
| ------------------------------------- | --------------: | ----------------------------------: |
| Uncached clean build                  |            0.67 |                                 n/a |
| Response-free runtime GETs            |            9.02 |                                8.35 |
| Second clean build in the same daemon |            8.66 |                                7.99 |

Both stalled builds finished without watchdog assistance. Healthy reuse and subsequent recovery each
produced 32 hits. The windows excluded startup and final client retirement. Both already exceeded
the [whole-build allowance](../DESIGN.md#whole-build-outage-allowance).

The author of [sccache #3025](https://github.com/mozilla/sccache/pull/3025) tried skipping further
lookups after a few slow reads and reported 1.84 s with stalled GETs versus 0.71 s uncached on the
same four-chain workload on macOS. PUTs still succeeded. That comparison leaves open how long a
build would wait for a stalled write during daemon shutdown.

## Standalone capacity before the separate verifier

The standalone profile with publication-order eviction passed on a Debian 13 x86-64 guest with two
vCPUs, 2 GiB RAM, no swap and SSD-backed ext4. All 7,200 steady operations and 96 retention reads
returned the expected outcomes and bytes. Nine process-crash restarts preserved the settled
inventory. All 1,752 reads of recovered values matched before any fresh write. The protected
transport suite passed all 13 cases on matching inputs.

Across six windows, the highest successful GET p99 was 1.049 s and PUT p99 was 0.456 s. The slowest
successful steady operation took 1.303 s. Peak window-average CPU was 0.745 cores, summed RSS
high-water stayed below 15 MiB and the slowest protected inspection took 0.503 s. This wasn't an
installed service or an application test.

- Source manifest SHA-256: `e00c6acee130dacd3164b20ff04162903a84f3c884e297478da704e7681e81f6`
- Executable SHA-256: `ecff7c8ccb4d3a1dfafad14051b9fbeb688024a689e420de91f28bdfd01907b5`

## Installed capacity before the separate verifier

One **unpublished** archive passed both installed trials below. It was built with Rust 1.100.0 at
`d5b6630b3cc2813fb02588cc460ae09a166ce59d` **with local changes**. Neither that revision nor the
version number identifies the tested bytes.

| Input          | SHA-256                                                            |
| -------------- | ------------------------------------------------------------------ |
| Archive        | `506f12757662cdb13b06e405166999cc165bbc2e8de0f6f6da7a1a4f864931de` |
| Executable     | `e13bee7ce22d535c5fb93495634291b4f0d8f2ea518b6affecd804ac64c24513` |
| Build manifest | `5619e46f053758cb3daea8696767403dfb5dd48bd61edeae62563c60f6946d26` |
| Workload       | `51949c7a2b72c0f8f40087698f0573f89b79a1ba3bd4b3ecfa30e00a1c1cc954` |

The Debian 13 x86-64 guest had two vCPUs, 2 GiB RAM, no swap and SSD-backed local ext4. nginx 1.26.3
used bcrypt cost 12. The second host reached TLS over a private LAN relay and virtio-vsock, with a
matching OpenSSL 3.5.9 loopback control. Each route received two offers/s with at most four requests
in flight and 0–8 MiB per body.

| Observation                                    | Installed loopback | Private two-host route |
| ---------------------------------------------- | -----------------: | ---------------------: |
| Steady operations with correct results         |        7,200/7,200 |            7,200/7,200 |
| Final reads of recently inserted values        |              96/96 |                  96/96 |
| Worst window p99, successful GET / PUT         |  1.063 s / 0.470 s |      1.056 s / 0.545 s |
| Slowest protected inspection under steady load |            0.451 s |                0.526 s |

On loopback, the highest sampled summed lifetime RSS of Kuna and nginx was 16.72 MiB. The highest
window average was 0.744 CPU cores. After replacement an open reader still held 8,392,704 allocated
bytes on the old inode. All nine settled-store crash restarts retained the expected inventory. The
slowest took 4.976 s. Blinded pressure captures distinguished a retired pin, failed cleanup and
exhausted execution credits.

On the second host the consumer discarded a partial GET, kept its local result when a private PUT
was interrupted, and didn't retry a published PUT whose reply it lost. The prepared-host quick start
on loopback took 1.26 s for authenticated PUT, GET, byte comparison and readiness, or 2.54 s from
archive verification. It excluded transfer and host provisioning. Neither time measures a new user's
public download.

## Installed boot before the separate verifier

A **different unpublished archive**, SHA-256
`9fc4f770bdb5159611ed946a220a6194eda5aa2a88d4d5dd1180cace8f168dd1`, passed the two-reboot trial at
the smoke settings on Debian 13 x86-64 KVM with nginx 1.26.3. After the first reboot the operator
observed ready admission and the reader retrieved the original bytes without another PUT or service
start. The stored envelope and body matched. Neither credential nor local socket checks found a
bypass.

Eight same-boot conflicts failed before recovery. On the second reboot the preparer refused a
pre-existing directory. Its sentinel and the store were unchanged. Neither backend nor gateway was
running when checked. The supervisor confirmed the guest stopped. This was not a power-loss test.
