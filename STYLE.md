# Style

A maintainer tracing a request should be able to find the validation, the I/O, the metadata change
and the point where the resources come back. Write the code in that order when that's the order in
which it happens.

## Names and control flow

Name what a value actually holds. A request-prefix buffer can already contain part of the body, so
`headers` is a misleading name for it. A slot is storage. A handle identifies one generation of that
slot. Use the same [terms](docs/DESIGN.md#keys-and-operation-identities) in Core, Engine and the
adapter. Name a helper for its job, not its current caller.

Put units and bounds last: `body_bytes`, `reader_count`, `disk_bytes_max`. Distinguish durations
from timestamps and counts from limits. A boolean should read as a predicate
(`has_pending_verification`). Keep external spellings at the adapter.

Use a method chain for a transformation. Use a local when it names a useful intermediate result or
separates calculation from mutation. Don't hide branches, different failure cases or the lifetime of
a resource in the middle of a chain. When extracting an expression, preserve short-circuiting,
bounds checks and the order of fallible work.

### Group a function by responsibility

In `Core::published` the blank lines separate validation, the visibility change and the charge
transfer:

```rust
self.advance();
let upload = self.upload(handle).ok_or(Failure::Stale)?;
if upload.state != UploadState::Publishing {
    return Err(Failure::State);
}

let entry = self.entries[upload.entry.slot];
if let Some(old) = self.lookup(entry.key) {
    self.retire(old);
}
self.entries[upload.entry.slot].state = EntryState::Live;
self.append_publication(upload.entry.slot);

let charge_bytes = entry.body_bytes + ENVELOPE_BYTES;
self.reserved_bytes -= charge_bytes;
self.stored_bytes += charge_bytes;
self.uploads[handle.slot].state = UploadState::Free;
Ok(())
```

Keep one transition or record construction together. Use a helper when it hides a rule callers would
otherwise repeat, not just to shorten a function. A module with one production responsibility
doesn't need splitting because its tests are long.

## Interfaces, ownership and failure

Keep fields and helpers private by default. Cross-crate Rust APIs are internal contracts, not a
supported SDK. Don't widen them for tests. Use distinct types where confusing two values would cause
a real mistake. Add a trait, crate or index for an actual consumer, a clearer ownership boundary or
a measured access pattern. Consider repeated scans and external calls as the workload grows.

When work can outlive its caller, move the buffer, file or job to the next owner. Copying an ID
doesn't retain anything. A destructor can close a file. It can't prove unlink succeeded or release
the corresponding charge. [Engine](docs/DESIGN.md#production-coordination-and-simulation) applies
the physical result. Don't build another state machine in a caller to predict it.

Invalid input, capacity exhaustion, disconnects and known I/O errors happen in normal operation.
Return the appropriate result or follow the documented cache-loss policy. Reserve assertions for
contradictions _after_ validation. Explain the invariant behind a production `expect`. Don't
translate a broken invariant into an ordinary 507 or turn a best-effort cleanup error into a panic.

Check resource arithmetic, allocation layouts and conversions. Keep overflow checks enabled in
release builds. Generations never wrap. Use fixed-width external identities and byte quantities,
then check the conversion to `usize` where an index is needed. Cheap guards that protect ownership
must remain active in release. Run expensive whole-state audits in simulation or explicit
verification, not on every request. Any steady-state allocation exception needs an owner, maximum
and purpose. See [the resource invariants](docs/DESIGN.md#confidence-disciplines-in-rust).

### Unsafe code

Application code denies unsafe Rust. The sole exception is
[`allocation.rs`](crates/kuna-server/src/allocation.rs), which forwards unchanged operations to the
System allocator for measurement. Preserve the allocator contract. Correctness mustn't depend on the
meter. Use maintained dependencies for OS calls, HTTP syntax, hashing and serialization.
[Hot-path memory accounting](docs/DESIGN.md#current-memory-accounting) is more precise than a
blanket allocation ban.

## Tests and review

Name a test for the behavior it checks. Choose a [test boundary](docs/TESTING.md#test-boundaries)
where the failure is visible. Separate setup, action, observation and cleanup. Fixtures should
remove incidental setup, not the sequence that makes the bug possible. If the order matters, keep
the events together.

Production facts should have one definition. Expected results sometimes need their own: the storage
encoder uses `kuna_core::ENVELOPE_BYTES`, but the model calculates its expected charge with a
separately specified envelope size. Sharing the constant would let an accidental format change fix
up its own test. Document that reason beside the expectation. Share input configuration with the
simulator, not production answers or victim selection.

Check the version, descriptor, charge or pending job that could be wrong. An HTTP success or a
production assertion isn't an independent check on those resources. Keep fixed schedules for
ordering bugs and snapshots of values, owners and pending work. Don't regenerate a failed snapshot
until you can explain why the expected behavior changed.

### Embedded structured data

Format embedded documents so the fields and nesting are visible. Use multiline raw strings for small
documents, `serde_json::json!` for structured JSON inputs and fixture files for large expectations.
Add JSON fixtures to `dprint.json`. Rustfmt doesn't reflow string contents.

Compare complete parsed JSON values when testing schema and content. Specify the expected fields
independently of production types, including nulls and empty slots if they're part of the schema.
That catches extra fields without freezing object order or whitespace. Use exact bytes for encoding,
framing and deliberately malformed input. A serializer or request builder can repair the very fault
you're trying to test.

Put substantial executable fixtures in normal source files with an import-safe entry point under
lint and type checking. For generated source or config, calculate values first and render a readable
multiline template. Tiny compiler probes and short declarations can stay inline.

## Python tooling

Annotate cross-module interfaces and meaningful records. Use `TypedDict` for serialized records,
small dataclasses for owned values and narrow protocols for genuinely shared lifecycles. Validate
JSON and subprocess output before narrowing types. In particular, the checker that accepts a run
shouldn't derive its expected schema from the producer. Prefer a local, explained exception to mass
`Any`, unchecked casts or blanket suppressions.

## Formatting and lints

Run `cargo xtask fmt`. It uses the pinned rustfmt for Rust, Ruff for Python imports and formatting,
and dprint for Markdown, JSON and TOML. Use sentence-case Markdown headings. Let dprint wrap prose
to 100 columns. Wrap edited comments and rustdoc to roughly the same width (links, tables and exact
literals can exceed it). To apply other Ruff fixes, run `.dev-tools/bin/ruff check --fix tests`
separately and inspect the diff. `ruff.toml` and `pyrightconfig.json` cover every maintained Python
file.

[rustfmt.toml](rustfmt.toml) configures the same stable rustfmt used in editors and CI. The width is
100 with `Default` small-item heuristics, `struct_lit_width = 40` and `array_width = 100`. This
keeps short records and homogeneous fixture rows compact. Calls, chains and conditionals use their
default widths. Keep standard-library, external and crate imports distinguishable. There's no
nightly regrouping pass.

`Cargo.toml` sets workspace lint levels, including for xtask. Clippy's default groups warn locally
and correctness stays at `deny`. Extra rules target unfinished code, unnecessary copies,
conversions, byte order, discarded results, lock lifetimes, unsafe explanations and test intent.
Compiler lints deny unsafe code and unused must-use results. CI denies warnings across maintained
targets. Add a lint for a concrete failure mode, not for every available pedantic or restriction
group.

`clippy.toml` configures rules rather than selecting their level. It permits test `unwrap`, checks
the test MSRV and private unsafe contracts, and treats cross-crate APIs as internal. Test `super::*`
is fine. Cargo's `rust-version` supplies the MSRV. Other settings follow the pinned compiler.

Prefer `#[expect(..., reason = "...")]` for a specific lint so a stale exception is visible. Use
`allow` for intentional scope policy, such as the allocator boundary. A proven bound can justify an
invariant `expect` or a checked constant cast. A local large-enum or large-error exception is
preferable to boxing a job that needs to retain its resources inline, or raising the threshold for
everyone.

## Caller-facing documentation

Document crate roots and substantive modules with `//!`. Explain what they own and how to use them.
Give the main usage model a compiling example where useful. Thin re-exports don't need a second
explanation of the same contract.

Every explicit `pub` declaration needs rustdoc, even in a private module. Document trait members at
the trait. Implementations inherit their contracts and re-exports point to the original. Document
restricted or private interfaces when their caller needs to know a bound, ownership transfer, side
effect, failure, cancellation or ordering rule. Distinguish what the caller must do from what the
function actually checks. Add `# Errors`, `# Panics` or examples when they tell the caller something
useful. First consider removing a caller-reachable panic.

Put explanatory `//` comments directly above the code. Use trailing comments only for short value or
table annotations, never safety or cleanup obligations. Don't align comment columns. Put `//!` in
the module itself and `///` on the item. If a better name makes the comment redundant, use the name.

`cargo xtask docs-check` uses Syn to check explicit declarations, including cfg-disabled branches
but not macro expansions. Ordinary comments, empty docs and `#[doc(hidden)]` don't count. Compiler
`missing_docs` and warning-denying rustdoc also check compiled APIs and links with private items
rendered. Review still has to check the meaning.

## Documentation responsibilities

[README](README.md) introduces Kuna and gets a server running. [Contributing](CONTRIBUTING.md) is
the change entry point. [Development](docs/DEVELOPMENT.md) has the commands,
[Testing](docs/TESTING.md) the checks and [Design](docs/DESIGN.md) the architecture, limits and
rationale. The testing references hold the detailed procedures and acceptance criteria. Keep local
mechanics in code and rustdoc, and repository-specific agent constraints in [AGENTS.md](AGENTS.md).

Write for engineers who know their tools but haven't worked on this cache. Name the component or
actor rather than implying a development team. Explain _why_ the old descriptor still counts, not
what an HTTP request is. Keep a warning next to the operation it changes. Update the existing
explanation when a promise, limit, procedure or design changes. A helper rename or a new regression
doesn't need a change report in the guide. Label unimplemented designs, resolve disagreements with
the code and fix inbound links when a section moves.
