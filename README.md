# Stuva

Stuva is a self-hosted build cache under development for sharing compiler-result bundles between
machines and CI through existing clients. Values are opaque and replaceable. Client keys are not
hashes of stored bytes. Stuva is not a build engine, compiler wrapper, remote execution platform or
universal storage abstraction.

The maintained Rust executable supports the narrow sccache 0.18.0 WebDAV workflow described in
[the client experiment](research/cache-client/README.md). It uses local storage, bounded transfers,
private uploads, complete-value publication and redacted inspection. It is not a production daemon.
The current listener is deliberately loopback-only and has no authentication. Do not expose it to a
network or use it with untrusted writers.

## Try it

Install Rust through rustup and Python 3.10 or later. `rust-toolchain.toml` selects **Rust 1.98.0**.
Python fixtures need no third-party packages. From this repository:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask ci
cargo xtask native
cache_dir=$(mktemp -d)
./target/release/stuva "$cache_dir" 8080 1073741824
```

The initial `cargo fetch` bootstraps xtask's dependencies. The xtask launcher then stays offline,
including before check commands start. `setup` provisions the pinned nightly formatter through
rustup, downloads checksum-pinned contributor tools into `.dev-tools/`, and fetches locked Cargo
dependencies. It does not alter shell configuration or install a service. Checks do not run setup
implicitly. Use `cargo xtask fmt` to format maintained Rust, Python and documentation. Stock Cargo
commands retain their normal meanings.

The last command runs in the foreground with a 1 GiB logical object-byte budget. Use a new, owned
directory. Stuva refuses a nonempty directory without its ownership marker. Stop it with Ctrl-C.
Keep the directory to inspect or test recovery. Do not use it on valuable data.

In another terminal:

```sh
curl --fail http://127.0.0.1:8080/_inspect
cargo xtask explore -- 7 1000
```

Inspection returns a bounded JSON capture. Exploration replays a deterministic simulation prefix.
Neither command restores a live process or its sockets. The first implementation uses synchronous
file calls. One stalled disk syscall can stall every connection.

The released-client lane runs on Linux x86-64. macOS arm64 is a local development lane.
[Testing](docs/TESTING.md) records which source and binaries were tested, and what remains untested.
There is no installed service, protected remote transport or power-loss durability guarantee. Only
the narrow client workflow has been tested, not general WebDAV conformance.

## Read the contracts

- [Design](docs/DESIGN.md): ownership, state, resource equations and deployment boundary.
- [Testing](docs/TESTING.md): guarantees, test commands, replay and recorded results.
- [Stuva style](STYLE.md): Rust conventions, documentation and their mechanical owners.
- [Contributing](AGENTS.md): the short entry point for changing the maintained code.
- [Original Zig decisions](research/executable-design/DECISIONS.md) and
  [measurements](research/executable-design/RESULTS.md): historical evidence, not Rust
  qualification.

The qualified Zig foundation remains on `zig-foundation` at `a3f184d` and in its preserved
[source archive](research/executable-design/evidence/source-dbc98f90955a.tar.gz). It is not a second
maintained runtime.
