# Kuna

Kuna is a standalone, single-node disk cache for recomputable opaque artifacts, written in Rust.
Clients decide what can be reused. Kuna stores whole values, bounds resource use and makes failures
understandable. The existing object route also works with
[sccache](https://github.com/mozilla/sccache)'s WebDAV backend as an experimental integration.

The goal is useful service from a full cache on modest hardware, without a separate database.
Ordinary files hold the bytes. One metadata owner tracks visibility and resource lifetimes. The
simulator runs the production coordinator, interrupting work and delaying outcomes to check what
survives without building a second cache.

## Principles

- Publish whole values, never a half-written replacement.
- Give files, buffers, reservations and readers explicit owners. Disconnect is not cleanup.
- Bound resource use and work before admitting a request.
- Keep code direct, name the domain facts, and challenge guarantees with independent tests.

Bounded disk workers, multi-victim admission and a protected operator lane keep unrelated work
moving while resources remain available. Useful sustained capacity and an installed service still
need qualification. Other artifact clients can use the same lifecycle without putting their recipes
or source semantics in the server. [Design](docs/DESIGN.md) explains the mechanisms and tradeoffs.
[Style](STYLE.md) carries these principles into the code.

> [!WARNING]
> Experimental. The standalone TCP listener has no authentication. Keep it on localhost. Other local
> TCP clients can read or replace cached results, and cached data may disappear. Use an empty
> directory you own, with nothing valuable inside.

<a id="use-it"></a>
<a id="run-kuna-with-sccache"></a>

## Quick start

<a name="start-kuna"></a>

### Start the server

Install [rustup](https://rustup.rs/), then build with the Rust 1.98.0 compiler pinned in
[rust-toolchain.toml](rust-toolchain.toml):

```sh
git clone https://github.com/mitander/kuna.git
cd kuna

cache_dir=$(mktemp -d)
cargo run --locked --release --package kuna-server --bin kuna -- "$cache_dir" 8080
```

Keep this terminal open. Kuna runs in the foreground on `127.0.0.1:8080`, with 256 entry slots and 1
GiB of logical storage by default. A new store must be empty. Later starts check its ownership
marker and recover retained values. Stop it with Ctrl-C and keep the directory to reuse the cache.

### Store, read and replace a value

In a second terminal, use [curl](https://curl.se/):

```sh
key=$(printf '%064d' 0)
url="http://127.0.0.1:8080/rust-ci/v1/0/0/0/$key"
curl --fail --silent --show-error --request PUT --data-binary 'first value' "$url"
curl --fail --silent --show-error "$url"
printf '\n'
curl --fail --silent --show-error --request PUT --data-binary 'replacement value' "$url"
curl --fail --silent --show-error "$url"
printf '\n'
```

The output should be:

```text
first value
replacement value
```

The all-zero key is an example, with `0/0/0` matching its first three digits. Real clients choose
which inputs and recipe identify reusable work. The key need not be the body's hash. This trial
checks storage, not whether a cached artifact belongs to its inputs.

A PUT stays private until complete. Replacement doesn't take away an old reader's open file. Both
values need space until that reader finishes, as the
[replacement example](docs/DESIGN.md#replacement-with-an-active-reader) shows.

<a id="check-compiler-reuse"></a>
<a id="try-a-clean-rebuild"></a>
<a id="check-a-clean-rebuild"></a>

### Connect sccache

The [sccache guide](docs/sccache.md) covers client configuration and a clean rebuild that
demonstrates compiler reuse. It uses the existing client directly, without a build wrapper or
companion.

<a name="inspect-the-cache"></a>
<a id="inspect-and-tune"></a>

### Inspect cache state

```sh
curl --fail --silent --show-error http://127.0.0.1:8080/_inspect
```

The response reports reservations, storage charges and resource owners, without keys, paths,
credentials or payloads. The [inspection reference](docs/DESIGN.md#inspection-and-test-control)
explains paging and counters.

<a id="set-cache-limits"></a>

## Configuration

Startup accepts `--entries-max`, `--disk-bytes-max` and `--core-pool-bytes-max`. Their defaults are
256 entries, 1 GiB of logical storage and 64 MiB for Core pool payloads. The current server allows
16 connections, bodies up to 64 MiB and a ten-second absolute request lifetime.

Logical storage includes full upload reservations, envelopes, pinned old versions and cleanup
obligations. It isn't a physical filesystem quota. The Core pool ceiling isn't a process-RAM limit.
The [configuration reference](docs/DESIGN.md#protocol-and-resource-budget) covers startup syntax,
resource bounds and the cache-loss risks of shrinking a store.

### Protected access

The optional [nginx profile](config/protected.nginx.conf) provides TLS and separate reader, writer
and operator credentials. Kuna uses private data and operator Unix sockets, not an additional TCP
port. Operator inspection has its own bounded admission even when data slots or disk credits are
full. The [protected-access guide](docs/protected-access.md) covers startup, account files,
storage/socket permissions, credential rotation and pressure diagnosis.

A [prepared Linux archive](docs/protected-access.md#use-a-prepared-linux-archive) includes the
executable, attributable source/build inputs and service templates for use outside a checkout.
Capacity settings remain explicit. The
[proposed operating envelope](docs/DESIGN.md#worker-memory-qualification-model) is not yet
qualified. Preparation does not qualify an installed service. Keep the standalone loopback quick
start for local trials. Never expose its unauthenticated TCP listener as a substitute.

## Current support and limitations

| Route                       | Where it stands                                                                              |
| --------------------------- | -------------------------------------------------------------------------------------------- |
| sccache 0.18.0 with WebDAV  | Experimental integration. Whole-build outage and installed-service requirements are not met. |
| Standalone artifact API     | Existing bounded GET/PUT route. Operating envelope and installed service remain unqualified. |
| Application integrations    | Each application separately qualifies identity, applicability and bounded fallback.          |
| Qualified installed service | Not available yet.                                                                           |

The [client reference](docs/testing/client-qualification.md) describes the pinned Linux/ripgrep
trials, output controls and remaining outage qualification. Compatibility is not a support claim.

Disk work uses four bounded workers. A stuck filesystem call keeps its worker and resources, despite
the request deadline. Unrelated keys can progress while execution capacity remains. There is no
built-in authentication, remote-service installer or power-loss durability promise. The optional
nginx boundary owns TLS and authorization. Use local storage without external writers. Backend
outages can delay or fail builds.

Another artifact producer starts with the existing object route and its own loopback instance/store.
Shared-store interference is outside that first profile. The
[client contract](docs/DESIGN.md#artifact-and-client-contract) explains identity, applicability and
fallback. General WebDAV and a new neutral route aren't part of the API.

The standalone artifact API can qualify with a reproducible byte-storage consumer, without waiting
for an application producer or sccache. This establishes storage behavior, not application reuse.
Each claimed application integration still needs its own applicability, fallback and installed-route
evidence. The
[release requirements](docs/DESIGN.md#qualify-the-assembled-service-before-claiming-support) keep
that distinction explicit.

<a id="hack-on-it"></a>
<a id="hack-on-kuna"></a>
<a id="development"></a>

## Hacking on Kuna

Start with [Contributing](CONTRIBUTING.md) to prepare the tools and run the checks. The server is
Rust. Python drives external client and executable tests, and Node runs the contributor type
checker. Neither is needed by the server at runtime.

To see why cancellation is interesting, stop the simulator when a late completion arrives:

```sh
cargo xtask explore -- --seed 7 --events 1000 --debug-stage stale_rejected
```

Check `stale_accepted: false` and a written position of zero on the replacement upload. The
[walkthrough](docs/TESTING.md#a-cancellation-history-you-can-stop) follows the old write through
settlement, even after cancellation.

## Documentation

- [Design](docs/DESIGN.md): how values move through the cache, who owns them and why.
- [Testing](docs/TESTING.md): which checks to run and what their results establish.
- [Development](docs/DEVELOPMENT.md): tool setup and focused commands.
- [Style](STYLE.md): code conventions and documentation responsibilities.

## License

[Apache License, Version 2.0](LICENSE).
