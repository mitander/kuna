# Client qualification

A compiler-cache hit is useful only if the build gets the right output. This guide checks the
released sccache route against uncached controls and keeps the unresolved whole-build outage limit
visible.

Choose checks with the [testing guide](../TESTING.md#required-checks-for-a-change), then follow its
[Linux preparation](../TESTING.md#run-linux-qualification). Run checkout commands from the Kuna
repository root. The prepared-fixture rerun below uses the ripgrep checkout.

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

Run `cargo xtask qualify client --output .build/client-results` from a fresh owned Linux x86-64
checkout. The journey uses two independent worker roots sharing one cache. It exercises population,
warm reuse, retained-store restart, cache loss, simultaneous startup and interrupted work.

### Compare outputs and observe startup

Each worker needs its own uncached reference. Compare complete compiler-output inventories and
executable behavior, not agreement between two cached builds. Empty or incomplete inventories must
fail even if they match. Warm and retained-cache restart builds must reuse all eligible
compilations. Writer builds require no cache-write errors and settled client writes. Those counters
do not prove physical server settlement.

Trace both workers' actual startup GETs and PUTs rather than trusting daemon exit status. A 409
conflict is not publication: require the other worker's successful write of matching bytes in that
startup pair.

The [live client observer](../../tests/kuna_tooling/client_evidence.py) owns the pinned fixture's
required work, artifact counts and expected outcomes independently of the execution schedule. The
scenario owns causal fault ordering and physical observations. Extend both when changing what the
journey is intended to establish.

### Check failure and recovery

Reject invalid compilation without accepting cached output. An interrupted upload must remain
invisible, and its private file must retire within the two-second conformance allowance **before**
one repair and later warm reuse. A client write failure alone is not evidence of that retirement.
Compare repaired outputs with an uncached control.

Exercise backend absence during both runtime and startup. The current client can fall back at
runtime yet reject startup. These observations do not establish bounded whole-build fallback.

### Rerun in a prepared checkout

In a prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` from the original run and
give `KUNA_ARTIFACT_DIR` a new directory. If the original `source-sha256.txt` is not in that
directory or its parent, set `KUNA_SOURCE_MANIFEST` to its absolute path:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client
```

The rerun executes the complete journey and live observer with fresh owned worker roots. It is not
an uninstrumented timing mode.

## Worker-root reuse

The first worker populates the cache before the second builds. Each root must demonstrate its own
warm reuse and correct outputs. The no-remapping profile imposes no cross-root hit-rate threshold:
sccache 0.18.0 hashes the compilation working directory and relevant Cargo path inputs. Identical
source at different roots therefore proves neither reusable keys nor equal executable bytes. General
path-normalization settings are not evidence of portable Rust keys.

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

The investigated upstream [#2953](https://github.com/mozilla/sccache/pull/2953), merge revision
`dac6c807c65f5c9009efe492f458288a3c16248a`, added `SCCACHE_CACHE_READ_TIMEOUT_SECS`. It renews for
each lookup and does not bound startup, writes or the sum of waits along a build's dependency graph.
It does not replace the pinned sccache 0.18.0 profile.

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

This is source-bound synthetic evidence, not released-client performance qualification. Eight
dependency levels exposed renewable waits even with four concurrent jobs. A usable aggregate bound
still needs to preserve healthy reuse, later recovery and unknown PUT outcomes. The five-second
contract remains unchanged.
