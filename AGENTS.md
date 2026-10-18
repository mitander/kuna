# Contributing

Start with [STYLE](STYLE.md). Then read the changed boundary in [DESIGN](docs/DESIGN.md) and
[TESTING](docs/TESTING.md), not the whole documentation tree. [README](README.md) owns the quick
start and user-facing instructions.

## Commands

Run from the repository root:

```sh
cargo fetch --locked
cargo xtask setup
cargo xtask ci
cargo xtask native
cargo xtask explore -- --seed 7 --events 1000
```

`fetch` bootstraps dependencies. `setup` explicitly provisions the dated nightly formatter, isolated
checksum-pinned Ruff/dprint and dependencies. The xtask launcher and checks stay offline. `ci` owns
deterministic checks and compilation without installing tools or opening sockets. `native` exercises
the actual binary with owned storage and temporary loopback listeners.

Use the exact compiler in `rust-toolchain.toml` and the single workspace `Cargo.lock`. Python
fixtures use the standard library. Run isolated policy tests with
`cargo test --locked -p kuna-core`. The virtual workspace separates `kuna-core` policy,
`kuna-server` application/simulation and `xtask` tooling. The server is the default member. The
selected Engine package starts with the first working owned-write coordinator, not an empty
scaffold.

## Change and review

- Keep one metadata owner and one writer per checkout. Preserve unrelated edits and user data.
- Name the invariant and proof owner before editing. Update the owning contract when behavior
  changes.
- Distinguish current implementation from selected design. Keep expectations and semantic snapshots
  independent.
- Follow STYLE's Rust casing, descriptive names, unit-qualified fields and grouping example. Run
  `cargo xtask fmt`, then review changed function bodies. Formatting is not readability review.
- Keep units inline, simulation integration in its runner and E2E checks at the OS/client boundary.
  Do not expose internals as a public testing SDK or add another cache/client harness.
- Run the owning lane and inspect the finished diff. Client/benchmark and exact-artifact changes
  also need the Linux procedures in TESTING. Build-only cross-compilation is not executed support
  evidence.

`cargo xtask docs-check` checks shared Rust declarations and rustdoc links. STYLE owns the prose
contract, including parent-facing items. Recovery, publication, access control and hostile-input
changes need independent read-only review. Missing required evidence means incomplete.

Kuna is under development, not an installed or remotely exposed service. **Do not commit, publish,
deploy, install a service or expose a listener beyond loopback without explicit permission.**
