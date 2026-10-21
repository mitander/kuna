# Writing Kuna code

A reader following an upload should be able to find its reservation, private file and final storage
charge without reconstructing a state machine from flags. Names, types and ordinary control flow
should show that path. Use comments for what the code still can't explain, such as why an owner
outlives its request or why two operations must happen in order.

This guide covers how to express responsibilities through names, control flow, interfaces and
documentation. [DESIGN](docs/DESIGN.md) owns system behavior and architecture.
[TESTING](docs/TESTING.md) owns check selection and qualification. Formatting checks source
consistency, not resource ownership or correctness.

<a id="name-values-and-make-control-flow-visible"></a>

## Names and control flow

Use Rust's usual spellings: `snake_case` for functions, variables and files, `PascalCase` for types,
and `SCREAMING_SNAKE_CASE` for constants. Preserve required external names, such as Python's
`setUp`, at the adapter boundary. For domain terms, use the
[design vocabulary](docs/DESIGN.md#vocabulary). Use the same domain term across module boundaries.

<a id="choose-names-and-types-precisely"></a>

### Names, types and units

Put the unit last: `body_bytes`, `deadline_ms`, `reader_count`, `disk_bytes_max`. Make time points,
durations, counts and byte limits distinguishable at the call site. A short index is fine in a small
loop. Prefer predicate names for booleans, such as `has_pending_verification` or
`was_write_accepted`.

Name the value you have, not a convenient approximation. A slot is reusable storage. A handle also
identifies its generation. A request-prefix buffer can contain the HTTP head and some body bytes, so
calling it a header buffer hides part of the transfer path.

Use `Option` when a value can be absent. Use an enum when different states require different
actions, and concrete typed errors for operating failures. Keep dependency-specific descriptor
sentinels inside the adapter. Give configuration facts names, but don't promote every literal into a
constant.

<a id="keep-the-operation-in-view"></a>

### Visible control flow

A reader should see validation, mutation, I/O and settlement in the order they happen. Extract a
helper when it gives callers a useful interface to a rule or mechanism. Moving three statements
elsewhere just to shorten the caller can make the operation harder to follow. Compressing the same
work into a branch-heavy iterator chain doesn't solve that problem.

Introduce a local name when it explains a fact or separates calculation from mutation and decision.
An expression containing `&&` or `||` doesn't need a name for that reason alone. When extracting
one, preserve evaluation order. Don't move it ahead of a bounds check or eagerly perform work that
used to be conditional.

<a id="grouping-a-function"></a>

### Group a function by responsibility

Use a blank line when the job changes. A validation sequence, a small read-modify-write operation or
the mutations of one transition can each stay together. Structs, initializers and homogeneous tables
usually read better without internal gaps.

In this excerpt, `Core::published` checks the upload, changes visibility, then settles the charge:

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

`Ok(())` finishes settlement. Another blank line before it would suggest a new responsibility where
there isn't one. Read the whole function after formatting and ask whether its groups explain the
sequence. There is no line-count or spacing quota to satisfy.

<a id="keep-ownership-and-failure-explicit"></a>

## Ownership and failure

Use DESIGN's [coordination contract](docs/DESIGN.md#selected-coordinator-boundary) for metadata
ownership, operation lifetimes and the real/modeled execution boundary. Express those obligations
through types and explicit transitions. The expected-value model must keep semantic values, owners,
charges and pending operations, not copies of private pools or eviction policy.

<a id="distinguish-identities-from-ownership"></a>

### Identities and owned resources

An entry, upload, reader and request are different things. Keep their identity types separate.
Copying a generation-checked handle neither retains the resource nor removes the need to validate it
later. Expose bounded descriptions of records, not the records themselves. Disk work needs immutable
facts about a value, not an entire metadata entry.

When work can suspend or outlive its request, move owned `File` and `Box<[u8]>` resources into it
with checked identities. Never lend it a reusable request record. A completion may no longer belong
to an active request and still need settlement. RAII can close a file. It cannot establish that
unlink succeeded, that namespace ordering was preserved or that the logical charge may be released.

<a id="separate-operating-failures-from-invariant-bugs"></a>

### Operating failures and invariant bugs

Keep state transitions synchronous and explicit. `cancel_upload` and `publication_failed` require
different knowledge about physical I/O. Separate calls make the caller supply that knowledge. A
boolean choosing between them conceals it. Represent request and operation phases through the
resources they own, rather than unrelated optional fields.

Capacity exhaustion, oversized input, disconnect, disk-full and I/O failure are expected operating
conditions. Give the caller an observable result or follow the documented cache-loss policy.
Assertions check internal relationships after input validation and handled failures. An unexpected
invariant failure must not turn into an ordinary capacity rejection. Tests need to observe the
relationship independently, not merely wait for the assertion to fire.

<a id="keep-response-responsibilities-separate"></a>

### Response responsibilities

A response crosses three responsibilities:

- The handler decides the outcome.
- The encoder produces its bytes.
- The resource owner applies the I/O result.

A diagnostic label describes the current phase. It must not grow into another state machine that
controls the same work.

<a id="module-boundaries"></a>

<a id="choose-module-and-crate-boundaries"></a>

## Modules and crate interfaces

<a id="split-by-responsibility-not-line-count"></a>

### Module cohesion

At roughly 500 production lines, inspect what the module owns. Above 800, make an explicit
keep-or-split judgment in review. Count inline tests separately. These numbers prompt a look at
cohesion. They aren't limits to evade by compressing code or moving tests away from their owner.

A useful module owns a contract that can change without repeatedly reaching into its neighbors. Keep
a state machine or ordered fault schedule together when splitting it would hide the important
relationships. As a check, imagine removing the interface. If callers would have to repeat its
policy or mechanism, it probably earns its place. If they would only lose a forwarding hop, fold it
back.

Follow DESIGN's [dependency and coordination rules](docs/DESIGN.md#selected-coordinator-boundary).
An async runtime, package, trait, shared mutable state, batch or specialized index needs a concrete
ownership benefit or measured access pattern. An interface between real and modeled disk work must
preserve failure, publication, reader lifetime and cleanup.

<a id="keep-rust-interfaces-private"></a>

### Rust visibility

Default fields and helpers to private. Use `pub(super)` for parent-facing internals, `pub(crate)`
for necessary access elsewhere in the crate and `pub` for deliberate external interfaces.

Cross-crate Rust APIs are private implementation contracts, not a supported SDK. Tests must not
require wider visibility or mutable pool access. DESIGN defines the
[external interfaces](docs/DESIGN.md#selected-coordinator-boundary) and
[client-companion boundary](docs/DESIGN.md#client-companion-boundary), including the role of
optional Python fixtures and `xtask`.

<a id="limit-unsafe-code-to-allocation-measurement"></a>

### Unsafe code

Application code denies unsafe Rust. The only exception is `crates/kuna-server/src/allocation.rs`,
which forwards to the System allocator for measurement. It must preserve the allocator contract, and
correctness must not depend on its observations. Use maintained dependencies for OS calls, HTTP
syntax, hashes and serialization. Keep cache policy in Kuna's own code.

<a id="share-facts-not-expected-results"></a>

<a id="shared-facts-and-independent-expectations"></a>

<a id="keep-expected-results-independent"></a>

## Independent expected results

Declare each production fact once. Production consumers must use it or derive dependent values from
it. Two equal numbers with different meanings are still two facts. Simulation fixtures may share
their input configuration.

The storage encoder uses `kuna_core::ENVELOPE_BYTES`, but the model specifies its expected charge
independently. If both import the same constant, an accidental format change can also change the
expected answer. Literal wire fixtures and expected operation coverage need the same separation.
Explain that independence beside the expectation's declaration.

<a id="keep-python-tooling-readable-and-checked"></a>

## Python tooling

A faulty observer can accept a broken cache or reject a correct one. Treat fixtures, observers and
orchestration as maintained code, with the same care for names, ownership and independent answers as
the Rust they exercise.

<a id="name-and-group-the-work"></a>

### Names and phase grouping

Use descriptive `snake_case` names. Start with the domain or subject and end with the unit:
`request_latency_ms`, `body_bytes`, `window_cpu_seconds`. Distinguish a monotonic time point such as
`window_started_at_seconds` from a duration such as `window_elapsed_seconds`. Retained-record fields
and external names keep their spelling unless their contract is deliberately changing.

Separate preparation, execution, observation and cleanup when responsibility changes. Keep
homogeneous record construction together. Prefer a direct branch or loop to a dense expression.
Extract helpers around rules, not around a convenient number of lines.

<a id="validate-external-data-at-typed-boundaries"></a>

### External data and types

Annotate cross-module interfaces and meaningful records. Use `TypedDict` for serialized records,
small dataclasses for owned values and narrow protocols for genuinely shared lifecycles. Make an
unavailable resource explicit and check it before use. Leave subprocess, socket, file and thread
cleanup visible. Ordinary standard-library types don't need local wrapper frameworks.

JSON and subprocess output don't become trustworthy when decoded. Validate the fields you consume
before narrowing their types. Evidence acceptance must stay independent of the producer's schemas.
Don't silence a checker with blanket suppressions, mass `Any` or unchecked casts. Any narrow
exception needs a technical reason at the code that owns it.

<a id="know-what-ruff-and-pyright-check"></a>

### Python linting and type checking

`ruff.toml` selects checks for syntax and name errors, import order, bug patterns, Python-version
compatibility, redundant collection construction and selected suspicious constructs.
`pyrightconfig.json` puts every maintained Python file under strict checking with Python 3.10
semantics. Lint findings and type warnings fail the gate.

These checks can't establish runtime behavior or sensible phase grouping. Independent tests and
TESTING's execution-boundary observations still have to do that work.

<a id="formatting-and-checks"></a>

<a id="use-the-pinned-formatters-and-lints"></a>

## Formatting and lints

<a id="use-the-canonical-formatter"></a>

Run `cargo xtask fmt` for canonical formatting. [dprint](https://dprint.dev/) selects the files and
invokes the native Rust and Python formatters through its exec plugin.
[rustfmt](https://github.com/rust-lang/rustfmt) uses `nightly-2026-07-03`, selected by
[dprint.json](dprint.json) and provisioned by [xtask/src/tools.rs](xtask/src/tools.rs).
[rustfmt-nightly.toml](rustfmt-nightly.toml) sets 100 columns, `Default` small-item heuristics,
`Crate` import granularity and `StdExternalCrate` import groups.

Compilation and Clippy use the stable version in `rust-toolchain.toml`. The stable `rustfmt.toml`
keeps ordinary `cargo fmt` usable, but xtask owns canonical import formatting. Dprint invokes
rustfmt directly, so an ambient `RUSTFMT` won't select another formatter.

<a id="prepare-tools-once-then-check-offline"></a>

### Offline tool setup

Setup provisions the dated toolchain, checksum-pinned [Ruff](https://docs.astral.sh/ruff/), dprint,
[Pyright](https://github.com/microsoft/pyright) and the local exec-plugin archive. Pyright uses the
Node.js runtime already installed. Checks never install tools or dependencies.

`Cargo.toml` starts with [Clippy](https://doc.rust-lang.org/clippy/)'s default `all` group and adds
selected checks for debug/unfinished code, redundant clones and wildcard imports. CI denies
warnings. Choose additional lints for demonstrated problems rather than enabling a complete
pedantic/nursery catalog. There is no general source-style framework to extend. Commands and
qualification requirements belong in [TESTING](docs/TESTING.md).

<a id="documentation-and-checks"></a>

<a id="document-caller-obligations-and-limits"></a>

## Caller-facing documentation

Give each substantive module `//!` documentation that explains its responsibility and boundaries.
Shared functions, inherent methods, types, aliases, constants and statics need caller-facing
rustdoc. That includes restricted visibility such as `pub(super)` and `pub(in ...)`. Shared trait
members need contracts too. Trait implementations inherit those contracts, and re-exports point to
the original documentation instead of repeating it.

Write what a caller needs to use the interface correctly: bounds, ownership, side effects, failure
and cancellation. Separate obligations on the caller from checks the function performs itself. For
example, this accessor documents which progress it counts:

```rust
/// Counts acknowledged sequential body bytes, excluding pending or failed writes.
pub(super) fn written_bytes(self) -> u64 {
    self.written_bytes
}
```

Use `# Errors`, `# Panics` and examples when they provide caller-facing information. Omit empty
sections. Prefer removing a caller-reachable panic. Explain internal ordering obligations where they
matter, even when compiler lints can't see them.

<a id="comment-on-what-the-code-cannot-explain"></a>

### Comments and local explanations

Private helpers, fields and variants don't need comments by default. Try clearer names and flow
first. Then explain any remaining invariant, ownership transfer, ordering constraint, unit or
tradeoff. Prefer explanations of constraints over line-by-line narration or edit histories. Name
counters so readers can distinguish file reads from socket delivery, and record a decision where it
is owned. Link to that explanation elsewhere.

<a id="understand-the-documentation-check"></a>

### Documentation checks

`cargo xtask docs-check` combines a Syn declaration check with warning-denying rustdoc and
private-item rendering. Syn examines cfg-disabled branches and test seams before cfg evaluation, but
doesn't expand macros. Missing or empty literal docs fail the check. Ordinary comments and
`#[doc(hidden)]` don't supply a caller contract. Included or generated documentation still needs
compiler validation and review.

The declaration check covers gaps between the compiler's checks. `missing_docs` follows externally
reachable APIs. Clippy's crate-item mode misses some nested parent-facing interfaces and reports
some root-private helpers. Keep checking parsed declarations. Do not widen visibility or add private
boilerplate merely to remove a diagnostic. The check requires documentation, while review must
establish whether it explains the interface.

<a id="keep-facts-with-their-owner"></a>

<a id="keeping-the-design-stable"></a>

<a id="keep-documentation-with-its-owner"></a>

## Documentation responsibilities

README answers what Kuna is, what is currently supported and how to start. DESIGN owns behavior,
architecture, state/ownership rules, equations and decisions. TESTING owns check selection, CI, test
boundaries and simulation, with detailed client, measurement and evidence references linked from it.
This file owns code-expression conventions. AGENTS is the short entry point for setup, checks,
review and permissions. Code and rustdoc own local mechanics.

Use sentence-case headings with `#` for the document title, `##` for main sections and `###` for
subsections. Name procedures with actions and reference sections with their subject. Diagram labels
retain normal names and acronym spellings, such as Core, Engine and HTTP. Existing section links
must remain valid when headings change or material moves.

### Update the affected contract

A refactor or regression test doesn't by itself require changes to unrelated documentation. Change
the owning page when its meaning, procedure or links change. For a deliberate design change, explain
the reason, the new obligations and the affected checks. Resolve disagreements between code and
design rather than editing away the disagreement. Keep selected but unimplemented behavior labelled.

<a id="check-behavior-and-prose-against-independent-evidence"></a>

### Review behavior and prose

Before changing behavior, identify both the invariant and a test that could expose its violation.
Keep fixed ordering and crash schedules that exploration is unlikely to find. Snapshots preserve
semantic observations, not private layout. A failing oracle isn't permission to regenerate the
answer.

Inspect the finished diff and run the required checks in [TESTING](docs/TESTING.md). Apply the same
care to prose: check actors, units, preconditions, outcomes and the distinction between current
behavior and selected design.

<a id="references"></a>

## Design references and limits

TigerBeetle's
[style](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md),
[architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md)
and
[simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
inform Kuna's approach to ownership, bounded costs and production-code simulation. They aren't a
commitment to the rest of that system. Kuna hasn't adopted consensus, a custom storage engine,
direct I/O, dependency bans or assertion/function-length quotas. A damaged cache value can become a
miss and be recomputed. Acknowledged power-loss durability is not promised.
