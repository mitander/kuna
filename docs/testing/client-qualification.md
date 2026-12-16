# Client qualification

Can a cached build produce exactly the same files as a clean one? The Linux client suite builds
ripgrep both ways and compares the outputs. A smaller compiler probe tests what happens when an
upload stops halfway through. Neither test establishes
[how long a whole build can wait during an outage](#whole-build-outage-qualification).

## Released client and fixture

The fixture builds
[ripgrep 15.2.0](https://github.com/BurntSushi/ripgrep/tree/e89fff89ac9af12e8d4ce9d5fd07beb408ca730f)
with its checked lockfile, checksum-pinned
[sccache 0.18.0](https://github.com/mozilla/sccache/releases/tag/v0.18.0) and Rust 1.98.0. The
[fixture setup](../../tests/kuna_tooling/client/ripgrep_profile.py) refuses an existing
`.build/client-fixture`, clones ripgrep there and verifies its revision and lockfile.
[`setup-client.sh`](../../tests/setup-client.sh) then prepares tools and dependencies for offline
builds.

The trial owns its stores, Cargo targets, client sockets and loopback listeners. It neither changes
Kuna's Cargo files nor installs a service. A failed command aborts the trial. Do not retry a
compiler against its previous outputs. [Fixture retirement](evidence.md#fixture-retirement) must
finish before dependent roots are removed or the run reports completion.

<a id="run-the-client-journey"></a>

## Test compiler caching with sccache

For a first run, follow [Linux qualification](../TESTING.md#run-linux-qualification) in a fresh
checkout. That command runs this suite. Already have a prepared fixture?
[Rerun the client phase](#rerun-in-a-prepared-checkout) instead.

The writer builds ripgrep on cold and warm stores, then restarts with retained data and with an
empty cache. A second client joins from its own checkout for the simultaneous startup check. Only
the writer runs the [compiler probes](#check-failure-and-recovery).

Keep command results, the run summary, worker logs, HTTP traces and uncached references together.
The runner writes `client/client-completed.json` after the checks pass and its processes exit. See
[reading results](evidence.md#read-completed-results) to interpret the saved records.

### Compare outputs and observe startup

Compare the writer's complete compiler-output inventory and executable behavior against its own
uncached build. Two cached builds can agree because both are missing the same file. Empty or
incomplete inventories must fail. Warm and retained-cache restart builds must reuse all eligible
compilations. Healthy writer builds require zero cache-write errors and settled client writes. Those
counters can't tell you whether the server has finished its disk work.

Trace both workers' actual startup GETs and PUTs rather than trusting daemon exit status. A 409
conflict is not publication: require the other worker's successful write of matching bytes in that
startup pair.

The [client observer](../../tests/kuna_tooling/client/evidence.py) specifies which builds, artifacts
and HTTP outcomes it expects. It doesn't ask the driver how many builds the driver ran. Change the
scenario and the expectations together when changing the workload. Check the order of faults and
physical effects while they happen.

### Check failure and recovery

The [compiler probe](../../tests/kuna_tooling/client/compiler_probe.py) deliberately interrupts a
PUT. Here the client must report **one** cache-write error and still produce the right local files.
The proxy keeps the upstream socket open until it reads the forwarded prefix from a new private file
in the writer's store. If no matching prefix appears, the trial fails: a 404 alone could mean Kuna
never admitted the upload. The proxy disconnects both peers, then checks that the private file
disappears within two seconds of the upstream disconnect. The writer checks for a miss directly at
Kuna **before** starting the repair build.

For the same key, the trace must then show the repair build's GET (404) and PUT (201), followed by
the warm build's GET (200). Compare the warm response length and SHA-256 with the repair PUT. The
interrupted archive can differ even when the compiler outputs match. Compare the outputs of all
three builds with the uncached control.

Invalid source must fail compilation without a cache hit. Backend absence is a different test. With
sccache 0.18.0, the runtime probe compiles locally and matches its uncached output. Starting a new
daemon against the absent backend fails.

### Rerun in a prepared checkout

The [runner](../../tests/kuna_tooling/run.py) sets the compiler and binary paths for its children,
not your shell. For a diagnostic rerun, use the same source, prepared fixture and retained results.
In a separate shell at the Kuna repository root, set `results` to the absolute path of the original
results directory containing `kuna` and `source-sha256.txt`. Stop if any step fails:

```sh
export KUNA_BINARY="${results:?set results to the original run directory}/kuna"
export KUNA_SOURCE_MANIFEST="$results/source-sha256.txt"
export PYTHONPATH="$PWD/tests"
export RUSTUP_TOOLCHAIN=1.98.0 CARGO_BUILD_JOBS=4
cd .build/client-fixture
export SCCACHE_BINARY="$PWD/.cache-client-tools/sccache-v0.18.0-x86_64-unknown-linux-musl/sccache"
```

From that ripgrep directory, choose a new output directory and run the client phase:

```sh
KUNA_ARTIFACT_DIR=/absolute/path/to/new-results python3 -m kuna_tooling.client
```

Look for `client-completed.json` in the new directory. This uses fresh worker roots but doesn't
rerun the outer checks. Exit this shell when you're done so the fixture compiler doesn't override
Kuna's own toolchain.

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

A timeout that starts over on each lookup can cost a build the same delay at every level of its
dependency graph. In a
[separate experiment with a configurable read timeout](earlier-results.md#one-timeout-per-lookup),
stalled reads added 8.35 seconds to one clean build and 7.99 seconds to the next. Both exceeded the
allowance before counting startup and shutdown. Skipping slow reads alone wouldn't bound a stalled
PUT through daemon shutdown.
