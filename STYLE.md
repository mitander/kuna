# Kuna style

These are the rules for writing and reviewing Kuna's Rust code and contributor tooling. They cover
names, control flow, structure and ownership, not just formatting. The [design](docs/DESIGN.md)
explains the architecture and its tradeoffs. [Testing](docs/TESTING.md) explains how to challenge
the guarantees.

`cargo xtask ci` enforces the mechanical checks described below. Review must still check that the
code follows the ownership rules and is understandable. A passing formatter is not that review.

## Principles

1. Return complete values or a miss, never partial success.
2. Give every resource an identifiable owner.
3. Bound resource use and work before admission.
4. Make transitions and failures understandable.
5. Challenge guarantees with independent, invariant-driven tests.
6. Optimize from measurements, not anticipated sophistication.

A shorter implementation is not necessarily simpler. Prefer fewer concepts and one owner per
invariant. Do not generalize different failure modes into a uniform API for appearance alone.

## Names and flow

Use `snake_case` for functions, variables and files, `PascalCase` for types, and
`SCREAMING_SNAKE_CASE` for Rust constants. Preserve required external spellings, such as Python's
`setUp`, at their adapter boundary. Use [the design vocabulary](docs/DESIGN.md#vocabulary) in code,
tests, diagnostics and prose. Keep units at the end: `body_bytes`, `deadline_ms`, `reader_count`,
`disk_bytes_max`. A slot is reusable storage. A handle includes its generation. An identity is not
an array index.

Prefer descriptive words over abbreviations. Short indices are acceptable in small local loops. Use
`Option` for absence, concrete enums for alternatives, and typed errors for operating failures.
External descriptor sentinels stay inside dependencies, not application request records. Use named
configuration facts rather than unexplained capacities inside algorithms.

Keep code compact by default. Add a blank line when the responsibility changes, not for each guard,
mutation or return. A small read-modify-write operation normally stays in one paragraph. Do not put
blank lines inside struct declarations or initializers. Homogeneous tables can stay compact too.

Keep validation, state changes, I/O and settlement visible. Prefer direct control flow over
branch-heavy iterator chains. Helpers own coherent rules or mechanisms, not a line-count reduction.
There is no function-length or assertion-count target.

Larger functions can use paragraphs to separate responsibilities. For example, `Core::published`
validates the upload, replaces visibility, then settles the reservation:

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

let charge_bytes = entry.body_bytes + ENVELOPE_BYTES;
self.reserved_bytes -= charge_bytes;
self.stored_bytes += charge_bytes;
self.uploads[handle.slot].state = UploadState::Free;
Ok(())
```

Keep a check with the values it validates. Keep a state change with its directly related accounting.
Separate a different responsibility, such as verification from publication. Do not split a coherent
transition into tiny helpers or separate its final return just to add space. After formatting, read
changed functions in their complete file. Check whether each paragraph helps the flow. A formatter
cannot make that judgment.

Use `cargo xtask fmt`. Dprint owns file selection and invokes the native Rust and Python formatters
through its exec plugin. The canonical Rust formatter is `nightly-2026-07-03`, selected in
`dprint.json` and provisioned by `xtask/src/tools.rs`, with `rustfmt-nightly.toml`: 100 columns,
`Default` small-item heuristics, `Crate` import granularity and `StdExternalCrate` groups.
Compilation and Clippy stay on the stable pin in `rust-toolchain.toml`. The stable `rustfmt.toml`
keeps ordinary `cargo fmt` usable, but the xtask command owns canonical import formatting. Dprint
invokes rustfmt directly, so ambient `RUSTFMT` values do not affect it. Setup explicitly provisions
the dated toolchain, checksum-pinned Ruff/dprint and local exec-plugin archive. Checks never install
tools.

## Module size and cohesion

Around 500 production lines is a prompt to review a module's responsibilities. Above 800, make an
explicit keep-or-split judgment in the change review. Count inline tests separately. These are
review signals, not limits or reasons to compress code, remove documentation or move tests away from
their owner.

Split when a part owns a distinct contract, can hide its implementation behind a small interface,
and can change without repeatedly reaching into its former neighbors. Keep a cohesive state machine
or ordered fault schedule together when splitting would obscure its invariant. File length alone
does not justify another module, forwarding layer or crate. No line-count checker owns this
decision. Apply the deletion test: keep an interface when removing it spreads mechanism or policy
across callers. Fold it back when removing it only eliminates a forwarding hop.

## Ownership and boundaries

One owner mutates metadata. `Core` owns private, startup-sized pools. Core transitions perform no
I/O, allocation, clock reads or random generation. Inject external facts. The real adapter and
simulator call the same core. The independent model stores semantic values, not copies of production
pools or eviction state.

Use distinct types for entry, upload, reader and request identities. A generation identifies an
incarnation, not ownership or permission to skip revalidation. Keep pool records private and expose
only bounded descriptions needed by callers. Disk operations receive immutable value facts, not
whole metadata entries.

Use owned `File` and `Box<[u8]>` resources at suspension boundaries. Do not borrow a reusable
request record into detached work. Pass generation-checked identities. Late messages cannot
authorize new work, but obsolete operations still need settlement. RAII closes resources. It does
not prove successful unlink, namespace ordering or release of a logical charge.

Keep transitions synchronous and explicit. Name the fact a lifecycle action applies. For example,
`cancel_upload` and `publication_failed` have different preconditions. A boolean must not obscure
which physical outcome permits settlement. Represent request phases with the resources they own,
rather than unrelated optional fields. The
[upload and publication contract](docs/DESIGN.md#upload-and-publication) owns cancellation and
settlement. Plain records remain the default. The workspace separates `kuna-core` policy from
`kuna-server` application adapters. The selected `kuna-engine` package starts with the first working
owned-write coordinator, not an empty scaffold. Async runtimes, further crates, traits, shared
mutable state, batching and specialized indexes need a concrete ownership or measured access-pattern
benefit. A replacement must preserve failure, publication, reader-lifetime and cleanup semantics,
not just method names. Real and simulated disk execution justify a small private interface. A
hypothetical remote backend does not.

Pool exhaustion, oversize input, disconnects, disk-full and I/O errors are operating conditions.
Return an observable failure or apply a documented cache-loss policy. Assertions protect internal
relationships after validated inputs and handled operating failures. Independent checks must test
those relationships rather than rely on assertions inside the implementation.

Keep fields and helpers private. Use `pub(super)` for parent-facing internals, `pub(crate)` only for
necessary wider access, and `pub` for deliberate external interfaces. The product crates are
unpublished, not a supported public SDK. Core's public surface serves the application through
constructors, transitions and bounded immutable observations. Keep pool records and identity fields
private. Do not widen visibility just to reach implementation details from integration tests.

Application code denies unsafe Rust. The sole exception is `crates/kuna-server/src/allocation.rs`, a
measurement-only System allocator forwarder. It must preserve allocator contracts and cannot be a
correctness premise. Use maintained dependencies for OS calls, HTTP syntax, cryptographic hashes and
serialization. Domain policy stays in the core, protocol and filesystem owners. Do not create a
general style-rule framework.

## Documentation and checks

Substantive modules need `//!` documentation of their responsibility and important boundaries. Every
explicitly shared function, inherent method, type, type alias, constant and static needs
caller-facing rustdoc. This includes `pub`, `pub(crate)`, `pub(super)` and `pub(in ...)`. Restricted
visibility limits callers. It does not remove the interface contract. Shared trait members need
contracts too. Trait implementations inherit those contracts. Re-exports refer to the original
item's documentation rather than duplicating it.

A short accessor can have one useful sentence. Describe its domain meaning, not Rust syntax:

```rust
/// Counts acknowledged sequential body bytes, excluding pending or failed writes.
pub(super) fn written_bytes(self) -> u64 {
    self.written_bytes
}
```

Document bounds, ownership, side effects, failure and cancellation when they affect correct use.
State caller obligations separately from what the function validates. Use `# Errors`, `# Panics` and
examples when they help the reader, not as mandatory headings on every function. Prefer removing
caller-reachable panics. Explain internal ordering even where a compiler lint does not reach.

Private helpers, fields and variants need no comments by default. First make their meaning clear
through names, types and the containing interface's contract. For example, name a progress counter
so readers can distinguish file reads from socket delivery. Add a comment only for context the code
cannot express. Shared caller contracts are still required. Do not repeat them as field comments or
add empty headings to increase documentation coverage.

Comments explain invariants, ownership transfer, ordering, units or a consequential tradeoff. First
try a better name, type or control flow. Do not narrate the next statement or preserve an edit
diary. Record a consequential decision at its owner once. A proposed capability is not implemented
behavior. Simulation is not native filesystem evidence.

Useful worked examples, not mandatory function shapes:

- `Core::published` in `crates/kuna-core/src/lib.rs` groups validation, visibility and accounting in
  one transition.
- `Request::respond` in `crates/kuna-server/src/server/connection.rs` preserves resource ownership
  across a fallible encoding step. Diagnostic tags do not define runtime phases.
- `sim_active_reader_pins_replaced_value_and_limits_admission` in
  `crates/kuna-server/src/simulation.rs` tests value lifetime and charges with independent
  expectations, not private pool layout.

`cargo xtask docs-check` checks explicit shared declarations in maintained Rust source and runs
warning-denying rustdoc with private-item rendering. `ci` includes it. The declaration check parses
Rust with Syn, including cfg-disabled branches and test seams. It rejects absent or empty literal
docs. `#[doc(hidden)]` and ordinary comments are not caller contracts. Included/generated doc text
still needs compiler validation and review. The check does not expand macros or evaluate cfg.

This narrow parser check fills a demonstrated gap: Rust's `missing_docs` follows externally
reachable APIs. Clippy's crate-item mode misses nested parent-facing interfaces and reports some
root-private helpers. Do not widen visibility or require boilerplate on private code to satisfy a
lint. Syn owns parsing, not a regex or a growing custom style-rule framework.

Mechanical owners are this declaration check, rustfmt, compiler/rustdoc checks and strict all-target
Clippy, plus Ruff and dprint for maintained fixtures and docs. `Cargo.toml` owns the Clippy policy:
the default `all` group, plus explicit checks for debug/unfinished code, redundant clones and
wildcard imports. CI denies warnings. Add individual lints for demonstrated signal, not blanket
pedantic/nursery groups or a copied lint catalog. Invariant assertions remain valid. Missing-docs
checks cover the scopes Rust exposes, not blanket private API prose. Review still owns useful
documentation and readable flow.

Canonical owners:

- `README.md`: purpose, current support boundary and quick start.
- `docs/DESIGN.md`: state, ownership, resource equations, decisions and deployment boundary.
- `docs/TESTING.md`: guarantees, oracles, commands and evidence limits.
- `STYLE.md`: this contributor style contract.
- `AGENTS.md`: the short contributor entry point, not a duplicate architecture or backlog.
- `tests/`: native/client fixtures, Linux qualification and bounded benchmarks.

Use [the test-selection rules](docs/TESTING.md#choose-the-smallest-proof-owner). Prefer a property
or independent invariant checker when it replaces examples without hiding a failure mechanism. Keep
distinct ordering/crash schedules when exploration cannot reliably reach them. Semantic snapshots
preserve meaningful observations, not incidental private layout.

Before editing, name the invariant and proof owner. Inspect the finished diff and run the owning
lane. Do not rewrite an oracle or snapshot merely to make the implementation pass. Review
intentional contract changes, including their negative cases and migration consequences. Update the
owning contract in the same change. Mechanical checks enforce syntax and selected properties.
Semantic review still checks whether ownership and failure behavior are understandable. For a
documentation change, compare the prose with the implementation and direct callers. Check that
names, units, actor, preconditions, failure effects and current-versus-selected status agree. A
passing presence or link check does not establish any of those facts.

## References

TigerBeetle's
[style](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md),
[architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md)
and
[simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
inform explicit ownership, bounded costs and production-code simulation. Kuna does not inherit
consensus, a custom storage engine, direct I/O, dependency bans, assertion/function-length quotas or
acknowledged power-loss durability. Damaged cache values can become misses and be recomputed.
