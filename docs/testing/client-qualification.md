# Client qualification

A compiler-cache hit is useful only if the build gets the right output. A cache outage should cost
less than the work it was meant to save. This guide checks the existing sccache route against
uncached output controls and keeps the unresolved whole-build outage limit visible.

Choose checks with the [testing guide](../TESTING.md#required-checks-for-a-change), then follow its
[Linux preparation](../TESTING.md#run-linux-qualification) in a fresh owned Linux x86-64 checkout.
Run xtask commands from the Kuna repository root. The prepared-fixture rerun below uses the ripgrep
checkout.

## Released client and fixture

The fixture builds
[ripgrep 15.2.0](https://github.com/BurntSushi/ripgrep/tree/e89fff89ac9af12e8d4ce9d5fd07beb408ca730f)
with its checked lockfile, checksum-pinned
[sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) and Rust 1.98.0. It owns
`.build/client-fixture` and refuses to reuse a checkout already there. `tests/setup-client.sh`
downloads the client and fetches dependencies once, before offline builds start.

The fixture uses its own Cargo workspace, temporary cache, targets and loopback listeners. It
neither changes Kuna's Cargo files nor installs a service. This is source-built, loopback
qualification, not qualification of an installed remote service.

Transient commands run in separate process sessions. A timeout or interrupted observation kills the
command's process group and allows up to ten seconds to reap the direct child. The separately
managed sccache daemon still has explicit shutdown and retirement checks. A failed command aborts
the run instead of retrying a compiler against the same outputs.

### One two-worker journey

Run `cargo xtask qualify client --output .build/client-results` from a fresh owned checkout. The
suite prepares two separate worker roots with independent targets, client sockets, configuration and
uncached references. A buffering, hashing trace proxy observes each worker's actual HTTP traffic.
Worker roots are retired after their processes and sockets, not retained as another workload export.

The campaign performs eight full four-job ripgrep builds:

- Worker A: uncached reference, population, warm reuse, retained-cache restart and empty-cache
  restart.
- Worker B: its own uncached reference, shared-cache population and same-root warm reuse.

Every cached executable, rlib, metadata and dep-info output must match that worker's uncached
reference. Independently expected inventories contain 33 rlibs, 33 metadata files and 34 dep-info
files. Executables also pass a literal search-output check. Warm and retained-restart builds require
33 hits. All writer builds require zero write errors and settled client writes. These statistics do
not establish physical server settlement.

`client_evidence.py` checks the live observations and independently specifies required work. It does
not import the driver's schedule or producer record types. `ClientSuite` owns the ordered writer
recipe, also used through protected access, while `RipgrepWorkload` collects outputs and statistics.
Missing work, matching empty inventories and absent startup traffic must fail before completion.
There is no second semantic reread of client result JSON in the outer qualification runner.

The suite runs one compiler-probe fault sequence after the full builds:

- Invalid compilation must report E0425 without hits or compiled outputs. Rustc may emit dep-info.
- An interrupted upload must remain invisible. Observe physical private-file retirement within the
  two-second conformance bound **before** one repair and later warm hit. A client write failure is
  not backend retirement. Never retry a compiler against its previous outputs.
- An absent backend must produce the expected runtime fallback and startup rejection.

Successful probe outputs, including dep-info, must match a worker-local uncached reference.
`CompilerProbe` collects these facts without choosing faults or loading ripgrep. The scenario
arranges faults after startup, and the independent observer judges their results.

This instrumented journey establishes correctness and same-root reuse, not uninstrumented
performance or a cross-root hit rate.

### Rerun in a prepared checkout

In a prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` from the original run and
give `KUNA_ARTIFACT_DIR` a new directory. If the original `source-sha256.txt` is not in that
directory or its parent, set `KUNA_SOURCE_MANIFEST` to its absolute path:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client
```

The rerun executes the same complete eight-build journey and live observer, with fresh owned worker
roots. It is not an uninstrumented timing mode.

## Worker-root reuse

The single client journey includes both roots. Worker A populates the shared cache before B builds.
Each root retains its own output controls and must produce 33 same-root warm hits. A second root's
bytes cannot serve as the uncached reference.

### Worker-local artifact controls

Each cached rlib, metadata and dependency-info file must match that worker's uncached artifact.
Every executable also needs an independent search-output check. Valid population and warm probe
controls run before invalid-source rejection.

Full inventories apply to all eight builds and to protected writer/reader output checks. Equality of
two incomplete inventories is not acceptance.

### Cross-root key limits

The no-remapping profile imposes no cross-root hit-rate threshold. sccache 0.18.0 hashes the
compilation working directory and relevant Cargo path inputs. Identical source at different roots
therefore proves neither reusable keys nor equal executable bytes. General path-normalization
settings are not evidence of portable Rust keys.

### Reuse records and completion

Under `client/`, retain `client-identity.json` and each worker's `results.json`, `http.jsonl`,
command logs and probe reference. Both workers must make actual startup GET and PUT attempts. An
overlapping probe PUT may receive 409 under the same-key conflict contract. That response is not
publication: the live observer requires a successful write of matching length and digest from the
other worker in that startup pair. Missing traffic, two conflicts, different bytes and other errors
fail.

Require actual command success, a passed run summary and `client/client-completed.json`. The client
writes completion only after its live checks and owned-process retirement. The outer checker binds
source/executable identity and completion without interpreting client result files. Raw files remain
diagnostics, not a supported saved-report acceptance format. Offline `test_client.py` and
`test_client_evidence.py` challenge entry points and observers. Native/executable tests retain the
server's same-key conflict and publication obligations.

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
