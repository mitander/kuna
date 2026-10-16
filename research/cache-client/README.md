# First cache-client experiment

## Decision: narrow

Continue as a **learning and OSS-quality project**, not an evidenced improvement over existing services.
The useful workflow is repeated clean Rust builds with stable toolchain, source paths and build settings.
A warm remote cache avoided 33 compilations and reduced this build from about 14 seconds to 5 seconds.
A local sccache disk cache was slightly faster and simpler.

Keep the first integration to **released sccache 0.18.0 and Linux local storage**.
Do not replace rustc or sccache. Do not promise faster incremental editing, arbitrary fresh-worker cache hits, or Dagger engine replacement.

The next decision is an executable storage and resource design for this narrow profile.
It must include the real-client compatibility fixture, incomplete-write publication rules, capacity policy and startup failure behavior.
A possible reason to build another service is predictable whole-object publication plus bounded cache storage and useful diagnostics.
This experiment establishes those requirements, not demand for another product.

**Strongest rejection case:** use sccache's disk cache when workers retain storage.
When they cannot, one rclone WebDAV process already provides the measured clean-build benefit.
A new language or deterministic simulator is not an adoption benefit.
No interviews, production deployments or operational savings were measured.

## Evidence and scope

Run date: 2026-10-15 UTC. GitHub's latest-release endpoint reported sccache **v0.18.0**, published 2026-09-14.
The experiment used the official release binary, not a build from `main`.

| Component | Version or identity |
| --- | --- |
| Public fixture | ripgrep 15.2.0, `e89fff89ac9af12e8d4ce9d5fd07beb408ca730f` |
| Fixture lockfile SHA-256 | `7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64` |
| Rust / Cargo | 1.98.0 / 1.98.0, `x86_64-unknown-linux-gnu` |
| Incumbent | rclone v1.75.2, local directory, `--vfs-cache-mode off` |
| OS | Debian 13, Linux `6.12.48+deb13-amd64`, eight logical CPUs, four build jobs |
| Harness | Python 3.13.5, standard library only |
| Client source | sccache `01c35e69b97f516c2ebfbdb418b5cd6277bde280`, OpenDAL 0.58.1 |

[Summary](evidence/summary.json) contains timings, raw client counters, transfer totals and validation results.
[HTTP trace](evidence/http.jsonl) contains every observed request, including startup and failures.
It records selected headers, body lengths and hashes, not credentials or binary payloads.
`verify.py` checks the original run's counters against its trace, artifact hashes and negative compiler diagnostic.
Full command logs and source-bound execution provenance accompany the issue's research record.

All services were temporary, unprivileged and loopback-only. No host installation or system service was changed.
The measured source snapshot omitted the unused `HomebrewFormula` symlink for transport compatibility.
The incremental scenario temporarily appended `const _: () = ();` to `crates/core/main.rs`, then restored the file.

## Build comparison

The timed command was:

```sh
cargo build --locked --offline -j 4 --bin rg
```

Dependencies were fetched before timing. These are development-profile builds, not optimized release builds.
Each clean run removed only its experiment-owned target directory.
Every cached run started a new sccache process. Both backends received the same source, target path and environment.
`CARGO_INCREMENTAL=0` applied only to the clean-build comparison.

| Scenario | Seconds | Successful cache hits / misses |
| --- | ---: | ---: |
| No cache, clean runs | 14.113, 13.511 | n/a |
| Disk, empty cache / populate | 14.296 | 0 / 33 |
| Disk, warm clean runs | 4.593, 4.471 | 33 / 0 each |
| WebDAV, empty cache / populate | 14.539 | 0 / 33 |
| WebDAV, warm clean build | 4.819 | 33 / 0 |
| WebDAV, restarted server with retained files | 5.027 | 33 / 0 |
| WebDAV, restarted server with empty storage | 14.438 | 0 / 33 |
| Local incremental, initial build | 16.224 | wrapper disabled |
| Local incremental, unchanged rebuild | 0.040 | wrapper disabled |
| Local incremental, small workspace edit | 0.571 | wrapper disabled |

Each cached ripgrep build reported 49 requests: 33 reusable compilations, 14 non-cacheable requests, one non-compilation request and one failed compiler invocation.
The non-cacheable reasons were 11 `crate-type`, two `missing input`, and one `-`.
Cargo still exited successfully. The failed invocation's exact origin was not instrumented, so it is not counted as a cacheable success.
The HTTP trace likewise shows 34 object GETs per build, not 33.
Warm builds received 33 complete bundles and one 404.

All nine clean-build executables had the same SHA-256 and passed an independent search-output smoke check.
The checksum was `4eea85ea186c049d85dbc3f1a135e7b01f39005261622aeb05d5d4a5a3f499f4`.
This confirms the fixture output, not general compiler-cache soundness.

### Transfer and setup cost

These are HTTP **body bytes**, excluding headers, TCP overhead and dependency downloads.
The proxy buffers bodies and opens upstream connections. Its overhead is included in WebDAV build timings.
This is a local compatibility comparison, not a LAN throughput benchmark.

| Phase, excluding startup | Requests | Sent bytes | Received bytes |
| --- | ---: | ---: | ---: |
| WebDAV populate | 258 | 35,718,501 | 20,831 |
| WebDAV warm | 34 | 0 | 35,708,318 |
| WebDAV restart with retained data | 34 | 0 | 35,708,318 |
| WebDAV restart empty | 258 | 35,718,501 | 20,831 |

Cold startup added six requests, 195 sent bytes and 48 received bytes.
Warm startup added three requests, 104 sent bytes and 596 received bytes.
The 33 cached build bundles occupied 35,708,309 bytes. The largest was 6,748,842 bytes.
Disk cache capacity was set to 1 GiB. Disk cache caused no HTTP traffic.

The disk setup needs sccache, `RUSTC_WRAPPER`, `SCCACHE_DIR` and the appropriate incremental setting.
The incumbent adds one rclone binary, a storage directory, one running process, an endpoint and a key prefix:

```sh
rclone serve webdav /path/to/disposable-cache \
  --addr 127.0.0.1:8080 --config /dev/null --vfs-cache-mode off
```

There is no database or container requirement. Remote exposure would add authentication, TLS and operator capacity management.
Those costs were not measured. rclone's tested configuration does not implement a cache-specific quota or eviction policy.

The samples are ordered, small and share OS page caches. “Cold” means empty result cache and clean Cargo outputs, not a cold machine.
No confidence interval, multi-host hit rate or general speedup is claimed.

## Observed HTTP profile

Configuration: `SCCACHE_WEBDAV_ENDPOINT=http://127.0.0.1:<port>` and `SCCACHE_WEBDAV_KEY_PREFIX=rust-ci/v1`.
The default read/write mode and startup check remained enabled. No local cache tier was configured behind WebDAV.

| Operation | Observed requests and responses |
| --- | --- |
| Startup read | `GET /rust-ci/v1/.sccache_check`: 404 initially, 200 on later starts |
| Startup write | `PUT` to the same probe, `Content-Length: 13`, body `Hello, World!`: 201, including replacement |
| Collection lookup | `PROPFIND` with `Depth: 0`, 91-byte XML `allprop` body: 404 or 207 with DAV multistatus XML |
| Collection creation | `MKCOL` from missing ancestors toward the leaf: 201 |
| Result miss / hit | `GET /rust-ci/v1/a/b/c/<key>`: 404 / 200 with the whole bundle |
| Result write / replacement | `PUT` with complete `Content-Length`: 201; the repair overwrote the truncated object |
| Backend stopped behind proxy | Proxy-generated 502 for GET and PROPFIND |

Keys were 64 lowercase hexadecimal characters. The three fanout components match the first three key characters.
With the selected prefix, object paths are exactly 82 ASCII bytes.
The startup probe is a separate non-hex path and must not be rejected by a digest-only router.
Collections include `/rust-ci/`, `/rust-ci/v1/` and the three fanout levels.

All requests used `User-Agent: sccache/0.18.0`.
No `Range`, conditional write, authorization, OPTIONS, HEAD, DELETE, MOVE, LOCK or PROPPATCH request appeared.
That observation is limited to these scenarios. It is not a complete WebDAV conformance claim.

## Source-inferred behavior

These points come from the pinned sources below, not additional runtime tests.

- sccache hashes compiler inputs, flags, dependencies, environment, working directory and toolchain into the key.
  The key is **not a payload checksum**. The server stores opaque bundles and cannot authenticate their content from the key.
- The bundle is a ZIP container with zstd-compressed objects, plus optional compiler output.
  sccache parses and extracts it before reporting a successful cache hit.
- WebDAV GET accepts 200 or 206. A full read sends no Range header.
  PUT accepts 200, 201 or 204. MKCOL accepts 201 or 405 for an existing collection.
- Before PUT, OpenDAL walks missing parent collections using PROPFIND, then creates them with MKCOL.
  sccache 0.18.0 does not expose the skip-directory setting. Do not substitute `main`'s configuration.
- `SCCACHE_WEBDAV_USERNAME` and `SCCACHE_WEBDAV_PASSWORD` configure Basic authentication.
  `SCCACHE_WEBDAV_TOKEN` configures Bearer authentication and takes precedence if both are supplied.
  No authenticated or TLS deployment was exercised here.
- Writes are one-shot, length-delimited full bundles. Reads collect the full object before archive decoding.
  No resumable upload or conditional replacement is requested by this client path.
- sccache adds no OpenDAL retry layer. The interrupted PUT and 502 requests were each attempted once in the trace.
  Transport-level retry behavior outside these cases was not exhaustively tested.
- Cache lookup has a 60-second limit. Runtime read errors become misses, and write failures do not invalidate successful compilation.
  Startup is different: an unsuccessful read-capability check can prevent the daemon from starting.
- Rust incremental compilations and linker-invoking crate types are not reusable through this client path.
  Files read by procedural macros can fall outside its dependency tracking.

## Failure observations and server obligations

1. **Interrupted upload:** the proxy forwarded 2,275 of a declared 4,550 bytes, then closed both connections.
   sccache compiled successfully, recorded one write error and did not retry that PUT.
   The invocation took 12.827 seconds, compared with 0.179 seconds for the recovery invocation.
   The additional delay was not localized to a particular client or transport layer.
2. **Read after interruption:** the backing file contained 2,275 bytes, and rclone returned those bytes with HTTP 200.
   sccache recorded a cache error, zero hits and one compilation, then replaced the object.
   The next run reported one hit. All three produced identical `.rlib` hashes.
3. **Backend restart:** retained storage gave 33 hits. Empty storage gave 33 successful compilations and writes, with identical executable output.
   This was an orderly process restart, not a power-loss or filesystem-durability test.
4. **Backend unavailable:** after successful startup, a proxy 502 caused local compilation and a cache-write error.
   Starting with the backend already down exited 2. `SCCACHE_IGNORE_SERVER_IO_ERROR=1` also exited 2 and produced no library.
   That option did not bypass a failed backend capability check in this test.
5. **Compilation validation:** after a valid cached probe, changing its source to reference an undefined name produced rustc E0425 and exit 1.
   It produced no library and no successful hit. A cached success did not mask the changed invalid source.

A new server must not expose an incomplete upload as a complete object.
It needs length validation, atomic whole-object publication, and a defined replacement/restart policy.
A failed replacement may preserve the previous complete value or yield a miss, but must not expose partial bytes.
Acknowledgment durability and recovery ordering still need executable design and tests.
The client's archive checks are useful defense, not permission for the server to publish partial data.

These checks do **not** establish protection against a malicious writer supplying a valid but wrong bundle.
The first profile requires trusted writers and a protected storage directory.

## Initial support target and exclusions

Select a single unprivileged Linux x86-64 process, a local filesystem directory, and loopback HTTP for one trusted build environment.
Use sccache 0.18.0, Rust 1.98.0, `READ_WRITE`, startup checks enabled, and the `rust-ci/v1` namespace.
Keep source paths, Cargo settings and toolchain stable between clean builds.

The initial candidate profile accepts the probe, collections and 64-hex result keys described above.
Choose a **64 MiB per-object limit** for the first design, above the measured 6.75 MB maximum.
This is a proposed support bound, not an exercised rclone limit or a guarantee for arbitrary Rust projects.
Oversize objects must fail as writes, never become truncated successes.
Quota, eviction and acknowledgment policy remain the next design decision.

Exclude macOS operation, network filesystems, public listeners, multi-tenant authorization, hosted operation, arbitrary WebDAV clients,
release/LTO performance, cross-directory workers, concurrent same-key writers, slow networks, power loss and hostile cache contents.
A production remote deployment needs separate TLS/authentication and network evidence.
A fresh-worker claim needs a stable-path fixture or demonstrated path normalization.

## Reproduce

Prerequisites: Linux x86-64, installed Rust 1.98.0, a C linker, Python 3.10 or later, Git, curl, unzip and SHA-256 tools.
Use a disposable checkout. The script downloads two checksum-pinned binaries into that checkout and fetches locked public dependencies.
It binds only loopback ports, owns its temporary directories, restores its source edit and stops its processes.
It does not install a host service.

```sh
git clone --depth 1 --branch 15.2.0 https://github.com/BurntSushi/ripgrep.git /tmp/ripgrep-cache-demo
cp -R research/cache-client /tmp/ripgrep-cache-demo/client-experiment
cd /tmp/ripgrep-cache-demo
INFRA_ARTIFACT_DIR="$PWD/cache-client-evidence" bash client-experiment/setup.sh
python3 client-experiment/verify.py cache-client-evidence > summary.json
```

The measured runner completed in about two minutes after queue admission. Dependency downloads can change that duration.
For the local tooling check:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s research/cache-client -v
bash -n research/cache-client/setup.sh
```

The verifier pins this experiment's observations, including the incumbent's exposed partial object.
It is not the future server's conformance test. That test must require safe publication rather than reproduce the incumbent defect.

## Primary sources

- [sccache release](https://github.com/mozilla/sccache/releases/tag/v0.18.0) and [released WebDAV configuration](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Webdav.md)
- [Rust restrictions](https://github.com/mozilla/sccache/blob/v0.18.0/docs/Rust.md) and [input hashing](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/rust.rs#L1493)
- [Startup probe, reads and writes](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache.rs#L261), [key fanout](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/utils.rs#L19), [bundle decoding](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/cache_io.rs#L91)
- [Lookup timeout and fallback](https://github.com/mozilla/sccache/blob/v0.18.0/src/compiler/compiler.rs#L594), [WebDAV builder](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/webdav.rs), [HTTP transport](https://github.com/mozilla/sccache/blob/v0.18.0/src/cache/http_client.rs)
- [OpenDAL 0.58.1 WebDAV source](https://docs.rs/crate/opendal-service-webdav/0.58.1/source/src/): `core.rs`, `backend.rs`, `reader.rs`, `writer.rs`
- [OpenDAL operator layers](https://docs.rs/crate/opendal-core/0.58.1/source/src/types/operator/builder.rs)
- [rclone 1.75.2 WebDAV setup](https://github.com/rclone/rclone/blob/v1.75.2/docs/content/commands/rclone_serve_webdav.md)
