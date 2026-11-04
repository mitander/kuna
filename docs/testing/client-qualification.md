# Client qualification

A compiler-cache hit is useful only if the build gets the right output. A cache outage should cost
less than the work it was meant to save. This guide checks the existing sccache route against
uncached output controls and keeps the unresolved whole-build outage limit visible.

Choose checks with the [testing guide](../TESTING.md#required-checks-for-a-change), then follow its
[Linux preparation](../TESTING.md#run-linux-qualification) in a fresh owned Linux x86-64 checkout.
Run xtask commands from the Kuna repository root. The prepared-fixture rerun below uses the ripgrep
checkout.

<a id="released-client-modes"></a>
<a id="exercise-the-released-client"></a>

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

<a id="choose-trace-or-direct-mode"></a>

### Trace and direct modes

Trace mode puts a buffering, hashing and logging proxy between sccache and Kuna. Direct mode removes
that proxy and its HTTP instrumentation. Both run the same sequence: uncached clean, population,
warm, retained restart and empty restart. Warm and retained restart require 33 eligible hits. Clean
executables must have equal hashes and pass an independent search-output check.

Trace mode also exercises failures that direct timing leaves out:

- Invalid compilation must report E0425, without cache hits or compiled outputs. Rustc may still
  emit dep-info.
- An interrupted upload must stay invisible, then permit repair and a later hit. Client write
  failure can precede backend retirement. Before the single repair attempt, conformance observes
  private-file cleanup within a two-second conformance bound. It does not retry a compiler against
  existing outputs.
- An absent backend must produce the expected runtime fallback and startup rejection.

Trace, reuse and the lookup diagnostic compose `CompilerProbe` from `compiler_probe.py`. Successful
probe outputs, including dep-info, must match a worker-local uncached reference. The probe does not
load ripgrep or client conformance. `ClientSuite` owns trace mode's explicit fault schedule and
arranges faults after client startup.

Direct runs retain the build/output checks but omit those fault schedules. The `client` suite runs
trace mode first, then three matched direct repetitions, each with a fresh cache. Passing these
checks does not establish the whole-build outage allowance described below.

### Rerun in a prepared checkout

In a prepared ripgrep checkout, keep `SCCACHE_BINARY` and `KUNA_BINARY` from the original run and
give `KUNA_ARTIFACT_DIR` a new directory. If the original `source-sha256.txt` is not in that
directory or its parent, set `KUNA_SOURCE_MANIFEST` to its absolute path:

```sh
PYTHONPATH=/path/to/kuna/tests python3 -m kuna_tooling.client --mode direct --repetitions 3
```

The rerun must pass the same build and independent-output checks as the original direct mode.

<a id="client-reuse-qualification"></a>
<a id="check-reuse-across-two-worker-roots"></a>

## Worker-root reuse

To exercise two independent worker roots, choose a new artifact directory and run:

```sh
cargo xtask qualify reuse --output .build/client-reuse
```

`kuna_tooling.client_reuse` prepares `a/ripgrep` and `b/ripgrep` under `.build/client-workers`. Each
worker composes a `ClientFixture`, `RipgrepWorkload` and `CompilerProbe` without borrowing client
conformance. Each root has separate targets, client configuration, sockets, statistics and an
uncached reference. A populates the shared cache before B attempts reuse. Both roots must retain 33
same-root warm hits.

<a id="compare-each-worker-with-its-own-reference"></a>

### Worker-local artifact controls

Each cached rlib, metadata and dependency-info file must match that worker's uncached artifact.
Every executable also needs an independent search-output check. Valid population and warm probe
controls run before invalid-source rejection.

Only this suite collects and compares full Cargo artifact inventories. Client and history runs keep
executable hashes and search-output controls without those inventories.

<a id="do-not-infer-portable-keys-from-identical-sources"></a>

### Cross-root key limits

The no-remapping profile records cross-root misses without imposing a hit-rate threshold. sccache
0.18.0 hashes the compilation working directory and relevant Cargo path inputs. Identical source at
different absolute roots therefore proves neither reusable keys nor equal executable bytes. General
path-normalization settings are not evidence of portable Rust keys.

<a id="find-the-reuse-records"></a>

### Reuse records and completion

Under the suite's `reuse/` directory, start with `reuse/identity.json`, derived `reuse/summary.json`
and each worker's `results.json` and `http.jsonl`. Result records own statistics. Traces retain
simultaneous startup probes without duplicating them elsewhere.

Require `reuse/completed.json`, a passed run summary, `direct/client-completed.json`, a passing
retained-evidence check and actual command success. Offline `test_client.py` checks worker selection
and artifact observers. Same-key conflicts and publication belong to native executable tests, not
ripgrep builds.

<a id="whole-build-outage-qualification-gap"></a>
<a id="understand-the-whole-build-outage-limit"></a>

## Whole-build outage qualification

The lookup and outage commands below are bounded reproducers for the unresolved client contract, not
additional recurring Kuna qualification lanes. Retain their independent compiler outputs,
response-free faults, watchdog-failure controls and explicit process retirement. Revisit them for a
credible upstream mechanism that could change aggregate failure cost, not after every server edit.
Their pinned historical results need no new standalone saved-evidence verifier or automatic support
for newer client formats. A new experiment must redeclare its question and inputs.

Direct sccache has not met the
[five-second additional whole-build outage allowance](../DESIGN.md#provisional-operating-contract).
A relay-assisted experiment cannot establish acceptance for ordinary builds. Kuna doesn't provide a
client companion to turn that experiment into the supported path.

<a id="know-what-the-client-timeouts-actually-bound"></a>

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

<a id="complete-the-missing-direct-client-trials"></a>

### Outstanding direct-client trials

Qualification still needs direct-client trials for startup absence and stall, runtime absence and
stall, interrupted GET and PUT, overload, and lost PUT reply. Keep these as separate trials against
matched uncached references.

For each trial, count startup, remote attempts, retries, local compilation and client retirement. A
per-request timeout that starts again on every attempt, or a proxy deadline, is not a whole-build
allowance. Supported client configuration or an upstream change remains unresolved.

Do not kill an in-flight compiler and retry it against the same outputs. Do not classify a missing
PUT reply as publication failure. Neither action resolves the unknown outcome.

### Reproduce one stalled lookup

With Python 3.10+, Rust 1.98.0 and sccache 0.18.0 with WebDAV, run from the Kuna repository root on
Linux x86-64:

```sh
export SCCACHE_BINARY=/absolute/path/to/sccache
KUNA_ARTIFACT_DIR=$(mktemp -d) PYTHONPATH=tests \
  python3 -m kuna_tooling.client_lookup
```

This compiles the existing tiny library probe without caching, then compares two cached attempts
with that uncached output. One gets HTTP 502 from a refused upstream connection. The other holds one
accepted cache-key GET without sending a response. No Kuna backend or ripgrep build is needed.
Startup capability checks are explicitly skipped to isolate runtime lookup behavior. Keep the
executable named `sccache`. Renaming it activates compiler-wrapper dispatch.

`results.json` and `probe-reference.json` retain compiler-command observations. `summary.json`
derives command costs, while `identity.json` records the client digest, compiler, probe source and
settings. `http.jsonl` records the external fault. Successful artifacts, including dep-info, must
match the uncached reference. Daemon startup and retirement are outside these command timings. This
experiment does not establish the five-second whole-build allowance.

`lookup_proxy.py` owns the response-free fault and `client_lookup.py` its watchdog lifecycle,
separate from shared trace transport. Native transport checks observe handler retirement. Offline
client checks reject watchdog-assisted success.

The fault normally stays held until cleanup. A 90-second watchdog releases it only as a fixture
safeguard. That assistance produces `watchdog-release.json` and fails the experiment instead of
claiming unassisted fallback. Require command success and `observations-completed.json`.

The related upstream timeout discussion is
[sccache #2820](https://github.com/mozilla/sccache/issues/2820).

### Investigate configurable upstream timeouts

Upstream [#2953](https://github.com/mozilla/sccache/pull/2953) adds
`SCCACHE_CACHE_READ_TIMEOUT_SECS`. It accepts positive whole seconds and defaults to 60. The timeout
renews for each lookup. It does not bound startup, writes or the sum of waits along a build's
dependency graph. The 29 October 2026 upstream check found `main` at the merge revision
`dac6c807c65f5c9009efe492f458288a3c16248a`. The latest release at that check, v0.19.0, predates it.
This research revision does not replace the supported 0.18.0 pin.

Build that exact, unpatched source with Rust 1.98.0 on Linux x86-64. The research build used
`CARGO_PROFILE_DEV_DEBUG=0 cargo build --locked --no-default-features --features webdav -j 2`. Keep
the resulting executable named `sccache`, retain its digest and build settings, then run:

```sh
export SCCACHE_BINARY=/absolute/path/to/sccache
KUNA_ARTIFACT_DIR=$(mktemp -d) PYTHONPATH=tests \
  python3 -m kuna_tooling.client_lookup --read-timeout-seconds 1
KUNA_ARTIFACT_DIR=$(mktemp -d) PYTHONPATH=tests \
  python3 -m kuna_tooling.client_outage
```

The second command generates four independent chains of eight Rust libraries and a small executable.
It uses four Cargo jobs, fresh targets at the same compiler-visible path and no incremental state.
Each cached output must match the worker-local uncached control, including rlib, metadata, dep-info
and executable bytes. The executable must print `32`. Healthy and recovered builds require 32 cache
hits. A separate invalid-source probe must preserve the compiler failure.

The fault holds every runtime GET without forwarding it or sending a reply. PUTs still reach the
healthy backend. One clean build and one repeat use the same daemon to expose recurring and
concurrent waits. Recovery disables new GET faults without releasing old handlers. Final cleanup
releases and joins those handlers. A 90-second watchdog fails the experiment if it assists progress.
This is a runtime read-stall test, not a simulated total backend outage or a build companion.

`finding.json` compares build-through-client-write-settlement windows. Startup and observed final
client retirement are recorded separately. A window already over five additional seconds disproves
the whole-build cap, but a window below it cannot qualify that cap. Raw command logs, statistics,
HTTP traces, workload source and actual output files are retained for independent inspection. Client
write settlement still does not establish physical server settlement. Startup faults, interrupted
transfers, overload and lost PUT replies remain separate qualification cases.

The pinned research build, SHA-256
`db64b9b0d140131a32be9f675576d54d27756d981099cffe3eb112c2ab95cb63`, demonstrated that a configurable
lookup timeout alone is insufficient:

| Observation                           | Elapsed seconds | Additional seconds against uncached |
| ------------------------------------- | --------------: | ----------------------------------: |
| Uncached clean build                  |            0.67 |                                 n/a |
| Response-free runtime GETs            |            9.02 |                                8.35 |
| Second clean build in the same daemon |            8.66 |                                7.99 |

Each stalled build recorded 32 cache timeouts and 32 completed writes, with no watchdog assistance.
Healthy reuse and subsequent recovery each produced 32 hits. All retained executable and compiler
outputs matched the uncached control. The separate compiler-failure probe retained E0425. Startup
cost 0.035 seconds and final observed client retirement cost 0.008 seconds, neither included in the
already-failing additional-time windows. The single-lookup diagnostic completed in 1.22 seconds
against a 0.066-second uncached compiler command.

These are discriminating synthetic observations, not workload timing qualification. The unoptimized
research client is not a released performance profile. Nevertheless, eight dependency levels expose
the renewable waits even with four concurrent jobs. The remaining upstream question is how direct
sccache could bound aggregate backend failure cost across a whole Cargo build without a companion,
while preserving healthy reuse, later recovery and unknown PUT outcomes. This experiment does not
supply that behavior or relax the five-second contract.
