# Client qualification

Can released sccache restore a clean ripgrep build from Kuna? Both Linux compiler suites require
actual cache hits and compare the results with an uncached build. Neither measures speed or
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

For a first run, follow the
[Linux qualification instructions](../TESTING.md#run-linux-qualification) for `client` in a fresh
checkout. With a prepared fixture, you can
[rerun just the client phase](#rerun-in-a-prepared-checkout).

1. Build without compiler wrappers before starting Kuna. Keep this build's outputs as the reference.
2. Start Kuna with an empty store. Build through sccache and wait for all 33 eligible compilations
   to miss and write successfully. Check the store for compiler objects, not just the startup probe.
3. Rebuild against the same store. Require 33 Rust hits, no misses and no writes or write errors.
   The [protected suite](service-qualification.md#check-sccache-through-the-protected-gateway) uses
   a read-only account for this step, then changes the compiler flags to force misses.

Each build starts with a clean Cargo target. Each cached build gets a fresh sccache process and a
separate local cache directory. A local rebuild could produce the right bytes without reusing
anything. That's why the [observer](../../tests/kuna_tooling/client/evidence.py) checks hits as well
as output.
[sccache also counts failed lookups as misses](https://github.com/mozilla/sccache/blob/v0.18.0/src/server.rs#L1526-L1541),
so cache errors, timeouts and forced recaches fail the run.

Check `client/results.json` and the command logs alongside the
[run summary](evidence.md#read-completed-results). Every build must produce an `rg` that counts two
matching lines in the sample. Compare its SHA-256 and the paths and hashes of all 33 `.rlib`, 33
`.rmeta` and 34 `.d` files with the applicable uncached build. Even matching inventories fail if
incomplete. The runner writes `client/client-completed.json` only after checks and cleanup succeed.

### What this doesn't test

These runs don't test concurrent daemon startup, compiler reuse across Kuna restarts, invalid source
or an unavailable backend. They don't interrupt a compiler upload to check local output, time
private-file cleanup or follow a repair and subsequent hit. The
[protected transport test](../../tests/test_protected_access.py) checks incomplete publication and
lost replies directly, not how sccache handles them. The
[native worker tests](../../crates/kuna-server/src/server/native_tests/workers.rs) hold a same-key
read open to check that a second GET waits for the fence instead of failing.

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

Look for `client-completed.json` in the new directory. This uses fresh working directories but
doesn't rerun the outer checks. Exit this shell when you're done so the fixture compiler doesn't
override Kuna's own toolchain.

<a id="worker-root-reuse"></a>

## How checkout paths affect cache hits

Each suite builds at one checkout path. sccache 0.18.0 hashes the compilation working directory and
relevant Cargo paths, so moving identical source to another directory can change its keys.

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
