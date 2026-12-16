# Client qualification

Build ripgrep with and without sccache and compare compiler hits, output files and executable
behavior. Then interrupt an upload and check that the next build repairs the missing entry. The
separate [outage trials](#whole-build-outage-qualification) measure what a failed backend costs the
whole build.

## Released client and fixture

The fixture builds
[ripgrep 15.2.0](https://github.com/BurntSushi/ripgrep/tree/e89fff89ac9af12e8d4ce9d5fd07beb408ca730f)
with its checked lockfile, checksum-pinned
[sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) and Rust 1.98.0.
`tests/setup-client.sh` owns `.build/client-fixture`, refuses an existing checkout and prepares
tools and dependencies before offline builds start.

The trial owns its stores, Cargo targets, client sockets and loopback listeners. It neither changes
Kuna's Cargo files nor installs a service. A failed command aborts the trial. Do not retry a
compiler against its previous outputs. [Fixture retirement](evidence.md#fixture-retirement) must
finish before dependent roots are removed or the run reports completion.

<a id="run-the-client-journey"></a>

## Test compiler caching with sccache

From the root of a [prepared Linux x86-64 checkout](../TESTING.md#run-linux-qualification), with a
new or empty output directory:

```sh
cargo xtask qualify client --output .build/client-results
```

The writer builds ripgrep on cold and warm stores, then restarts with retained data and with an
empty cache. A second client joins from its own checkout for the simultaneous startup check. Only
the writer runs the interrupted upload and outage trials.

Keep command results, the run summary, worker logs, HTTP traces and uncached references together.
The runner writes `client/client-completed.json` after the checks pass and its processes exit. See
[reading results](evidence.md#read-completed-results) to interpret the saved records.

### Compare outputs and observe startup

Compare the writer’s complete compiler-output inventory and executable behavior against its own
uncached build. Agreement between two cached builds is not enough. Empty or incomplete inventories
must fail even if they match. Warm and retained-cache restart builds must reuse all eligible
compilations. Writer builds require no cache-write errors and settled client writes. Those counters
do not prove physical server settlement.

Trace both workers' actual startup GETs and PUTs rather than trusting daemon exit status. A 409
conflict is not publication: require the other worker's successful write of matching bytes in that
startup pair.

The [client observer](../../tests/kuna_tooling/client/evidence.py) specifies which builds, artifacts
and HTTP outcomes it expects. It doesn't ask the driver how many builds the driver ran. Change the
scenario and the expectations together when changing the workload. Check the order of faults and
physical effects while they happen.

### Check failure and recovery

Reject invalid compilation without accepting cached output. For the interrupted PUT, the proxy keeps
the upstream socket open until it reads the forwarded prefix from a new private file in the writer's
store. If no matching prefix appears, the trial fails: a 404 alone could mean Kuna never admitted
the upload. The proxy disconnects both peers, then checks that the private file disappears within
two seconds of the upstream disconnect. The writer checks for a miss directly at Kuna **before**
starting the repair build.

For the same key, the trace must then show the repair build's GET (404) and PUT (201), followed by
the warm build's GET (200). Compare the warm response length and SHA-256 with the repair PUT. The
interrupted archive can differ even when the compiler outputs match. Compare the outputs of all
three builds with the uncached control.

Exercise backend absence during both runtime and startup. With sccache 0.18.0, the runtime probe
compiles locally and matches its uncached output. Starting a new daemon against the absent backend
fails.

### Rerun in a prepared checkout

In a prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` from the original run and
give `KUNA_ARTIFACT_DIR` a new directory. If the original `source-sha256.txt` is not in that
directory or its parent, set `KUNA_SOURCE_MANIFEST` to its absolute path:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client
```

This runs the whole suite, including its observers, with fresh worker roots. Don't interpret the
timings as uninstrumented build performance.

<a id="worker-root-reuse"></a>

## How checkout paths affect cache hits

The writer rebuilds ripgrep at the same path. The second checkout exercises simultaneous daemon
startup only. sccache 0.18.0 hashes the compilation working directory and relevant Cargo paths, so
moving identical source to another directory can change its keys.

## Whole-build outage qualification

Compare a build using released sccache with a matched uncached build, including daemon startup and
shutdown. The build must produce the same outputs within the
[five-second additional whole-build outage allowance](../DESIGN.md#whole-build-outage-allowance).
Use a relay to inject faults, not as a component the build needs for fallback.

### Client timeout boundaries

sccache 0.18.0 has several controls, but they don't add up to a whole-build budget:

- [Compiler cache lookup](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/compiler.rs#L603-L610)
  has a fixed 60-second timeout.
- [WebDAV configuration](https://github.com/mozilla/sccache/blob/v0.18.0/src/config.rs#L452-L463)
  offers neither a request-timeout setting nor a whole-build budget.
- `SCCACHE_SKIP_CACHE_CHECK` skips the startup probe, not subsequent remote lookups.
- `server_startup_timeout_ms` bounds local daemon startup, not the build.
- `SCCACHE_IGNORE_SERVER_IO_ERROR` handles selected local-daemon response errors. It doesn't handle
  remote cache waits or startup rejection.

The [released configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Configuration.md)
and [command handling](https://github.com/mozilla/sccache/blob/v0.18.0/src/commands.rs#L314-L350)
show those boundaries.

### Outstanding direct-client trials

Qualification still needs direct-client trials for startup absence and stall, runtime absence and
stall, interrupted GET and PUT, overload, and lost PUT reply. Keep these as separate trials against
matched uncached references.

Let each compiler finish its original attempt. If a PUT reply disappears, compare the local build
output with its reference. The server may already have published the entry.

### Why per-lookup timeouts are insufficient

The timeout experiment tested an upstream change,
[sccache #2953](https://github.com/mozilla/sccache/pull/2953) at merge revision
`dac6c807c65f5c9009efe492f458288a3c16248a`. It added `SCCACHE_CACHE_READ_TIMEOUT_SECS`, which starts
again on each lookup. It doesn't cover startup or writes. A build with several levels of
dependencies can therefore outwait the budget even if each lookup times out as configured. The read
timeout in the 0.18.0 fixture remains fixed at 60 seconds.

A synthetic experiment used four independent chains of eight Rust libraries, four Cargo jobs, fixed
compiler-visible paths and no incremental compilation. Cached compiler and executable outputs
matched worker-local uncached controls. The unoptimized research executable SHA-256 was
`db64b9b0d140131a32be9f675576d54d27756d981099cffe3eb112c2ab95cb63`:

| Observation                           | Elapsed seconds | Additional seconds against uncached |
| ------------------------------------- | --------------: | ----------------------------------: |
| Uncached clean build                  |            0.67 |                                 n/a |
| Response-free runtime GETs            |            9.02 |                                8.35 |
| Second clean build in the same daemon |            8.66 |                                7.99 |

Both stalled builds completed without watchdog assistance. Healthy reuse and subsequent recovery
each produced 32 hits. The windows excluded startup and final client retirement, so they already
exceeded the five-second additional whole-build allowance without those costs.

[sccache #3025](https://github.com/mozilla/sccache/pull/3025) proposes skipping reads from a backend
after repeated timeouts, then probing it after a cooldown. On the same four-chain workload, the PR
author reports a stalled build of 1.84 seconds against 0.71 seconds uncached on macOS. GETs stalled
while PUTs succeeded. Writes still go to the backend. A stalled PUT timed through daemon shutdown
tests the cost that read backoff leaves open.
