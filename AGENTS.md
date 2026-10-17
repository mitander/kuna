# Contributing

Start with [STYLE](STYLE.md) for naming, control flow, structure and ownership rules. Before
editing, read the changed boundary in [DESIGN](docs/DESIGN.md) and [TESTING](docs/TESTING.md), not
the whole documentation tree. [README](README.md) is the entry point for trying the cache and
changing its user-facing instructions.

Kuna is under development, not an installed or remotely exposed service. Use the exact compiler in
`rust-toolchain.toml` and the application `Cargo.lock`. Python fixtures use the standard library.

Commands from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask ci
cargo xtask native
cargo xtask explore -- --seed 7 --events 1000
```

`fetch` bootstraps dependencies. The xtask launcher is offline. `setup` explicitly provisions the
dated nightly formatter, isolated checksum-pinned Ruff/dprint, and dependencies. `ci` owns
formatting, compiler/rustdoc checks, strict Clippy, inline units, bounded production-core simulation
and compilation. It does not install tools or open sockets. `native` executes the actual binary with
temporary loopback listeners and owned storage. Use the Linux client/benchmark and exact-artifact
procedures in `docs/TESTING.md` when those boundaries change. Build-only cross-compilation is not
executed support evidence.

Keep one metadata owner and one writer per checkout. Preserve unrelated changes and user data. Name
the invariant and proof owner before editing. Update the owning contract when behavior changes.
Distinguish current implementation from selected design. Keep independent expectations and semantic
snapshots independent. Use Rust casing, descriptive names, unit-qualified fields and
`cargo xtask fmt`. Keep unit tests inline, simulation integration in its runner, and E2E checks at
the OS/client boundary. Do not expose internals as a public SDK for tests or introduce another
cache/client harness.

After formatting, inspect changed function bodies against STYLE's grouping example. Formatting and
correctness checks do not replace the readability review. `cargo xtask docs-check` checks shared
Rust declarations and rustdoc links. STYLE owns the Rust documentation contract, including
parent-facing items.

Changes to recovery, publication, access control or hostile-input handling need independent
read-only review. Run the owning lane and inspect the finished diff. Missing required evidence means
incomplete. Do not commit, publish, deploy, install a service, or expose a listener beyond loopback
without explicit permission.
