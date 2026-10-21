# Contributing

Read [STYLE](STYLE.md), then the affected part of [DESIGN](docs/DESIGN.md) and
[TESTING](docs/TESTING.md). [README](README.md) has setup and running instructions. You don't need
to read the whole documentation set for a local change.

From the repository root:

- Bootstrap with `cargo fetch --locked`, then `cargo xtask setup`.
- Format with `cargo xtask fmt`, then check an ordinary change with `cargo xtask ci`.
- Use `cargo xtask native` for the executable, real storage and loopback sockets.

Use `rust-toolchain.toml` and the workspace `Cargo.lock`. Python fixtures use the standard library.
The deterministic gate runs offline without installing tools or opening sockets.
[TESTING](docs/TESTING.md#ordinary-completion-and-targeted-lanes) owns lane selection, Linux client
runs and exact-artifact checks.

Use the reserved `qualify:` commit-subject prefix to request full hosted Linux qualification. Other
subjects run ordinary CI/native checks only. A manual workflow run also requests full qualification.
This is an explicit exception to component-oriented subjects, not a breaking-change marker. Do not
wait for long lanes before an authorized local commit, but do not report qualification from ordinary
green CI. Required Linux evidence must still complete for the source being accepted. See
[hosted CI](docs/TESTING.md#hosted-ci) for exact tip/PR selection and result semantics.

Before changing behavior, identify the invariant and the observation that could expose its failure.
Keep expected values and semantic snapshots independent of the implementation. Read each changed
function in full after formatting, inspect the finished diff and run the owning checks.

Keep one metadata owner and one writer per checkout. Preserve unrelated edits and user data. Keep
units beside their implementation, simulation integration in its runner and E2E checks at the
OS/client boundary. Don't expose internals as a testing SDK or add another cache/client harness.
Engine owns Core and the private-write lifecycle shared by serving and simulation. Preserve that
path while migrating the remaining synchronous namespace/read operations and adding real workers.

[DESIGN](docs/DESIGN.md) requires no Kuna client companion and simulation through production Engine
coordination/settlement as well as Core. Python fixtures and `xtask` remain optional developer
tools. Keep current implementation and qualification gaps explicit.

DESIGN records the system being built. Preserve it through refactors and partial implementation. An
intentional change needs its reason and consequences stated. Resolve a conflict with code rather
than rewriting the document to make it disappear. Update only documentation whose meaning, procedure
or links changed. Keep unimplemented design labelled.

Recovery, publication, access-control and hostile-input changes need independent read-only review.
Client, benchmark and exact-artifact changes follow lane selection in TESTING. Cross-compilation
doesn't test runtime behavior. Report missing required tests or review as incomplete.
`cargo xtask docs-check` checks shared declarations and rustdoc links.
[STYLE](STYLE.md#documentation-and-checks) owns the caller-documentation requirements.

Kuna is under development, not an installed or remotely exposed service. **Do not commit, publish,
deploy, install a service or expose a listener beyond loopback without explicit permission.**
