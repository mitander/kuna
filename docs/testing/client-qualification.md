# Client qualification

Build ripgrep with and without sccache, compare the outputs, then interrupt the cache and build
again. Those checks answer three different questions: did the build reuse compiler work, was the
result correct, and what did an unavailable backend cost? The last one still blocks a claim of
sccache support.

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

## Run the client journey

From the root of a [prepared Linux x86-64 checkout](../TESTING.md#run-linux-qualification), with a
new or empty output directory:

```sh
cargo xtask qualify client --output .build/client-results
```

The writer builds ripgrep on cold and warm stores, then restarts with retained data and with an
empty cache. A second client joins from its own checkout for the simultaneous startup check. Only
the writer runs the interrupted upload and outage trials.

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
two seconds of the upstream disconnect. The writer must still see a miss **before** one repair and
later warm reuse. Compare repaired outputs with an uncached control.

Exercise backend absence during both runtime and startup. The current client can fall back at
runtime yet reject startup. These observations do not establish bounded whole-build fallback.

### Rerun in a prepared checkout

In a prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` from the original run and
give `KUNA_ARTIFACT_DIR` a new directory. If the original `source-sha256.txt` is not in that
directory or its parent, set `KUNA_SOURCE_MANIFEST` to its absolute path:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client
```

This runs the whole suite, including its observers, with fresh worker roots. Don't interpret the
timings as uninstrumented build performance.

## Worker-root reuse

Warm hits qualify reuse in the writer's checkout. The second client starts sccache but doesn't
compile ripgrep, so this trial establishes neither correct build outputs in a second root nor
cross-root reuse. sccache 0.18.0 hashes the compilation working directory and relevant Cargo path
inputs. Identical source in two directories needn't produce reusable keys.

Keep command success, the run summary, worker logs, HTTP traces and uncached references together.
`client/client-completed.json` follows live acceptance and owned-process retirement. Saved client
records are diagnostics, not a public certification interface. See
[reading results](evidence.md#read-completed-results) for their interpretation.

## Whole-build outage qualification

Direct sccache has not met the
[five-second additional whole-build outage allowance](../DESIGN.md#whole-build-outage-allowance). A
relay-assisted experiment cannot establish acceptance for ordinary builds. Kuna doesn't provide a
client companion to turn that experiment into the supported path.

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

For each trial, count startup, remote attempts, retries, local compilation and client retirement. A
per-request timeout that starts again on every attempt, or a proxy deadline, is not a whole-build
allowance. Supported client configuration or an upstream change remains unresolved.

Do not kill an in-flight compiler and retry it against the same outputs. Do not classify a missing
PUT reply as publication failure. Neither action resolves the unknown outcome.

### Why per-lookup timeouts are insufficient

The timeout experiment tested an upstream change,
[sccache #2953](https://github.com/mozilla/sccache/pull/2953) at merge revision
`dac6c807c65f5c9009efe492f458288a3c16248a`. It added `SCCACHE_CACHE_READ_TIMEOUT_SECS`, which starts
again on each lookup. It doesn't cover startup or writes. A build with several levels of
dependencies can therefore outwait the budget even if each lookup times out as configured. The
released-client fixture still uses 0.18.0.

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

Four concurrent jobs didn't hide the waits along eight dependency levels. This synthetic build
explains why a per-lookup timeout isn't the fix. A whole-build bound still has to preserve healthy
hits, recovery and uncertain PUT outcomes on the released client.
