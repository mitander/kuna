# Kuna style

These rules cover naming, control flow, ownership and contributor tooling. [Design](docs/DESIGN.md)
explains the architecture. [Testing](docs/TESTING.md) explains how to challenge its guarantees.
`cargo xtask ci` enforces mechanical checks, not readability or sound ownership.

## Principles

1. Return complete values or a miss, never partial success.
2. Give every resource an identifiable owner.
3. Bound resource use and work before admission.
4. Make transitions and failures understandable.
5. Challenge guarantees with independent, invariant-driven tests.
6. Optimize from measurements, not anticipated sophistication.

Prefer fewer concepts and one owner per invariant, not fewer lines. Do not generalize different
failure modes into a uniform API for appearance alone.

## Names and flow

Use `snake_case` for functions, variables and files, `PascalCase` for types and
`SCREAMING_SNAKE_CASE` for constants. Preserve required external spellings, such as Python's
`setUp`, at the adapter boundary. Use the [design vocabulary](docs/DESIGN.md#vocabulary). Put units
last: `body_bytes`, `deadline_ms`, `reader_count`, `disk_bytes_max`. A slot is reusable storage, a
handle includes its generation, and an identity is not an array index.

Prefer descriptive words that name a value's role and actual contents. A buffer containing a head
and body prefix is not just a header. Short indices are fine in small local loops. Boolean names
should read as predicates, such as `has_pending_verification` or `was_write_accepted`. Use named
outcomes when a boolean would hide an action or lifecycle decision.

Use `Option` for absence, concrete enums for states and alternative outcomes, and typed errors for
operating failures. Keep external descriptor sentinels inside dependencies. Name configuration facts
instead of embedding unexplained capacities. Do not replace every literal with a constant.

### Group by responsibility

Keep code compact. Add a blank line when responsibility changes, not for each guard, mutation or
return. A small read-modify-write operation normally stays together. Struct declarations,
initializers and homogeneous tables need no internal blank lines.

Keep validation, state changes, I/O and settlement visible. Prefer direct control flow over
branch-heavy iterator chains. Helpers own coherent rules or mechanisms, not a line-count reduction.
There is no function-length or assertion-count target.

Introduce a local when its name explains a meaningful fact or separates calculation, mutation and
decision. Do not extract expressions just because they contain `&&` or `||`. Preserve evaluation
order: naming a subexpression must not move arithmetic before its bounds check or make fallible work
eager.

For example, `Core::published` validates the upload, replaces visibility, then settles the
reservation:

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

Keep a check with the values it validates and a state change with its accounting. Separate a new
responsibility, such as verification from publication. Do not split coherent transitions into tiny
helpers or separate the final return just to add space. After formatting, read complete changed
functions and judge whether their paragraphs help the flow.

### Use the canonical formatter

Run `cargo xtask fmt`. Dprint selects files and invokes native Rust/Python formatters through its
exec plugin. The Rust configuration is:

- `nightly-2026-07-03`, selected in `dprint.json` and provisioned by `xtask/src/tools.rs`.
- `rustfmt-nightly.toml`: 100 columns, `Default` small-item heuristics, `Crate` import granularity
  and `StdExternalCrate` groups.

Compilation and Clippy use the stable pin in `rust-toolchain.toml`. Stable `rustfmt.toml` keeps
ordinary `cargo fmt` usable, but xtask owns canonical import formatting. Dprint invokes rustfmt
directly, so ambient `RUSTFMT` does not affect it. Setup explicitly provisions the dated toolchain,
checksum-pinned Ruff/dprint and local exec-plugin archive. Checks never install tools.

## Module size and cohesion

Around 500 production lines, review the module's responsibilities. Above 800, make an explicit
keep-or-split judgment in the change review. Count inline tests separately. These are review
signals, not limits or reasons to compress code, remove docs or move tests away from their owner.

Split when a part owns a distinct contract, hides its mechanism behind a small interface and can
change without reaching repeatedly into its former neighbors. Keep cohesive state machines and
ordered fault schedules together when splitting would obscure an invariant. File length alone does
not justify another module, forwarding layer or crate. No line-count checker owns this decision.

**Deletion test:** keep an interface when removing it spreads policy or mechanism across callers.
Fold it back when removing it only eliminates a forwarding hop.

## Ownership and boundaries

### Share facts, not expected results

Give each production fact one semantic owner. Consumers share that declaration or derive dependent
dimensions from it. Simulation fixtures can reuse their declared input configuration. Equal numbers
with different meanings are not a reason to couple them.

Oracle expectations stay independent of the candidate they check. For example, storage encoding uses
`kuna_core::ENVELOPE_BYTES`, but the semantic model's expected envelope charge remains an
independent format fact. Literal wire fixtures and expected operation coverage must not shrink to
match a changed implementation. Document intentional independence once at its owner.

### Policy and identities

One owner mutates metadata. `Core` owns private, startup-sized pools. Transitions perform no I/O,
allocation, clock reads or random generation. Inject external facts. The real adapter and simulator
call the same Core. The independent model stores semantic values, not copies of pools or eviction
state.

Use distinct entry, upload, reader and request identity types. A generation identifies an
incarnation, not ownership or permission to skip revalidation. Keep pool records private. Expose
only necessary bounded descriptions. Disk operations receive immutable value facts, not whole
metadata entries.

### Resources and failures

Use owned `File` and `Box<[u8]>` resources at suspension boundaries. Do not borrow reusable request
records into detached work. Pass generation-checked identities. Late messages cannot authorize new
work, but obsolete operations still need settlement. RAII closes resources. It does not prove
successful unlink, namespace ordering or release of a logical charge.

Keep transitions synchronous and explicit. Name the lifecycle fact: `cancel_upload` and
`publication_failed` have different preconditions. A boolean must not hide which physical outcome
permits settlement. Represent request phases by their owned resources, not unrelated optional
fields. The [upload/publication contract](docs/DESIGN.md#upload-and-publication) owns cancellation
and settlement.

Pool exhaustion, oversize input, disconnects, disk-full and I/O errors are operating conditions.
Return an observable failure or apply a documented cache-loss policy. Assertions protect internal
relationships after validated inputs and handled failures. Independent checks must test those
relationships, not rely on assertions inside the implementation.

### Interfaces and mechanisms

Plain records remain the default. Use records and named constants for fixed declarations that need
no matching behavior. Use enums for states and outcomes whose alternatives matter to callers.
Handlers select domain outcomes, encoders own wire syntax, and resource owners apply and settle
physical outcomes. Do not hide unexpected invariant failures behind ordinary rejection responses.

The workspace separates `kuna-core` policy from `kuna-server` adapters. Selected `kuna-engine`
starts with the first working owned-write coordinator, not an empty scaffold. Async runtimes,
further crates, traits, shared mutable state, batching and specialized indexes need a concrete
ownership or measured access-pattern benefit.

A replacement must preserve failure, publication, reader-lifetime and cleanup semantics, not just
method names. Real and simulated disk execution justify a small private interface. A hypothetical
remote backend does not.

Keep fields/helpers private. Choose shared visibility by its actual callers:

| Visibility   | Use                            |
| ------------ | ------------------------------ |
| `pub(super)` | Parent-facing internals        |
| `pub(crate)` | Necessary wider crate access   |
| `pub`        | Deliberate external interfaces |

Product crates are unpublished, not a supported public SDK. Core exposes constructors, transitions
and bounded immutable observations, not pool records or identity fields. Do not widen visibility for
integration tests.

Application code denies unsafe Rust. The sole exception is `crates/kuna-server/src/allocation.rs`, a
measurement-only System allocator forwarder. It must preserve allocator contracts and cannot be a
correctness premise. Use maintained dependencies for OS calls, HTTP syntax, cryptographic hashes and
serialization. Keep domain policy in the Core, protocol and filesystem owners. Do not build a
general style-rule framework.

## Documentation and checks

### Write the caller's contract

| Item                                                                              | Documentation requirement                                                            |
| --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ |
| Substantive module                                                                | `//!` responsibility and important boundaries                                        |
| Explicitly shared function, inherent method, type, type alias, constant or static | Caller-facing rustdoc, including `pub`, `pub(crate)`, `pub(super)` and `pub(in ...)` |
| Shared trait member                                                               | Caller contract                                                                      |
| Trait implementation                                                              | Inherits the trait contract                                                          |
| Re-export                                                                         | Refer to the original item's docs, do not duplicate them                             |

Restricted visibility limits callers, not documentation obligations. A short accessor can have one
useful sentence about its domain meaning, not Rust syntax:

```rust
/// Counts acknowledged sequential body bytes, excluding pending or failed writes.
pub(super) fn written_bytes(self) -> u64 {
    self.written_bytes
}
```

Document bounds, ownership, side effects, failure and cancellation when they affect correct use.
Separate caller obligations from validation. Use `# Errors`, `# Panics` and examples when useful,
not as mandatory headings. Prefer removing caller-reachable panics. Explain internal ordering even
where compiler lints do not reach.

Private helpers, fields and variants need no comments by default. First clarify names, types and
control flow. Name progress counters so callers can distinguish file reads from socket delivery. Do
not repeat shared contracts as field comments or add empty headings to increase coverage.

Comments explain invariants, ownership transfer, ordering, units or consequential tradeoffs that
code cannot express. First try a better name, type or flow. Do not narrate statements or keep edit
diaries. Record a decision once at its owner. Proposed capabilities are not implemented behavior,
and simulation is not native filesystem evidence.

Useful examples, not templates:

- `Core::published` in `crates/kuna-core/src/lib.rs`: validation, visibility and accounting.
- `Message` in `crates/kuna-server/src/server/response.rs` and `Request::respond` in
  `crates/kuna-server/src/server/connection.rs`: declared data and bounded encoding stay separate
  from resource ownership. Diagnostic tags do not define runtime phases.
- `sim_active_reader_pins_replaced_value_and_limits_admission` in
  `crates/kuna-server/src/simulation.rs`: independent value lifetime and charge checks, not pool
  layout.

### Know what checks establish

`cargo xtask docs-check`, included in `ci`, combines a Syn declaration check with warning-denying
rustdoc using private-item rendering. The declaration check includes cfg-disabled branches and test
seams. It rejects absent/empty literal docs. `#[doc(hidden)]` and ordinary comments are not
contracts. Included/generated docs still need compiler validation and review. The parser neither
expands macros nor evaluates cfg.

This fills a specific gap: `missing_docs` follows externally reachable APIs. Clippy's crate-item
mode misses nested parent-facing interfaces and reports some root-private helpers. Do not widen
visibility or add private boilerplate to satisfy lints. Syn owns parsing, not regex or a growing
custom style-rule framework.

Mechanical checks use rustfmt, compiler/rustdoc, strict all-target Clippy, Ruff and dprint.
`Cargo.toml` owns Clippy policy: default `all` plus debug/unfinished code, redundant clones and
wildcard imports. CI denies warnings. Add lints for demonstrated signal, not blanket
pedantic/nursery groups or a copied catalog. Invariant assertions remain valid. Missing-docs checks
do not demand blanket private prose. Review still owns useful docs and readable flow.

### Keep facts with their owner

- `README.md`: purpose, current support and quick start.
- `docs/DESIGN.md`: state, ownership, equations, decisions and deployment boundary.
- `docs/TESTING.md`: guarantees, oracles, commands and evidence limits.
- `STYLE.md`: contributor style contract.
- `AGENTS.md`: short contributor entry, not duplicate architecture or backlog.
- `tests/`: native/client fixtures, Linux qualification and bounded benchmarks.

Use the [test-selection rules](docs/TESTING.md#choose-the-smallest-proof-owner). Prefer properties
or independent invariant checkers when they replace examples without hiding a failure mechanism.
Keep distinct ordering/crash schedules that exploration cannot reliably reach. Semantic snapshots
preserve meaningful observations, not incidental private layout.

Before editing, name the invariant and proof owner. Inspect the finished diff and run its lane.
Review intentional contract changes, including negative cases and migration consequences. Update the
owning contract in the same change. Never rewrite an oracle/snapshot just to make code pass.

For prose, compare names, units, actors, preconditions, failure effects and current-versus-selected
status with implementation and direct callers. For code, check understandable ownership and failure
behavior. Formatting, presence and link checks cannot establish these facts.

## References

TigerBeetle's
[style](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md),
[architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md)
and
[simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
inform explicit ownership, bounded costs and production-code simulation. Kuna does not inherit
consensus, a custom storage engine, direct I/O, dependency bans, assertion/function-length quotas or
acknowledged power-loss durability. Damaged cache values can become misses and be recomputed.
