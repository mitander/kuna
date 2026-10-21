# Writing Kuna code

Use the names and control flow to explain the ordinary path. Spend comments on the parts someone
could plausibly get wrong: which owner still has a file, what a counter counts, or why one action
has to precede another. The [design](docs/DESIGN.md) explains the system those parts belong to.

A value is complete or unavailable. Files, buffers, pins and reservations need identifiable owners.
Resource limits apply before admission. Expected operating failures need outcomes the caller can act
on. Tests have to challenge those rules independently, and optimizations need measurements. These
are the reasons behind the conventions below.

## Names and control flow

Use `snake_case` for functions, variables and files, `PascalCase` for types and
`SCREAMING_SNAKE_CASE` for constants. Keep required external spellings, such as Python's `setUp`, at
the adapter boundary. Use the [design vocabulary](docs/DESIGN.md#vocabulary) consistently.

Put units last: `body_bytes`, `deadline_ms`, `reader_count`, `disk_bytes_max`. A slot is reusable
storage. A handle includes its generation. A request-prefix buffer can contain both the HTTP head
and part of its body, so calling it a header buffer would hide what it holds. Short indices are fine
in small local loops. Name booleans as predicates, such as `has_pending_verification` and
`was_write_accepted`.

Use `Option` for absence, enums for states or outcomes that need different actions, and concrete
typed errors for operating failures. Keep dependency-specific descriptor sentinels inside the
adapter. Name configuration facts, but don't turn every literal into a constant.

Keep validation, state changes, I/O and settlement visible in the control flow. A helper earns its
place when it gives a rule or mechanism an interface callers can use. Extracting three statements
just to make the caller shorter often makes the sequence harder to follow. Branch-heavy iterator
chains have the same problem.

A local name should explain a fact or separate a calculation from mutation and decision. Don't
extract an expression merely because it contains `&&` or `||`. In particular, naming a calculation
must not move it before the bounds check that makes it valid, or make fallible work eager.

### Grouping a function

Use a blank line when responsibility changes. Validation can stay together. So can a small
read-modify-write operation, or the mutations that make one transition. Structs, initializers and
homogeneous tables usually need no internal blank lines.

This part of `Core::published` validates the upload, replaces visibility, then settles its charge:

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

The return belongs with the settlement. There's no reason to detach it with another blank line.
After formatting a change, read the whole function. Grouping should make its sequence apparent, not
satisfy a spacing or function-length quota.

### Module boundaries

Around 500 production lines, look at what the module owns. Above 800, make an explicit keep-or-split
judgment in the review. Count inline tests separately. These numbers are prompts to inspect
cohesion, not limits to meet by compressing code or moving tests away.

An extracted module should own a contract that can change without repeatedly reaching into its
former neighbors. Keep a state machine or ordered fault schedule together when splitting it would
hide the relationships. To check an interface, imagine removing it. If callers would have to repeat
its policy or mechanism, it probably earns its place. If removal only eliminates a forwarding hop,
fold it back.

## Ownership and failure

Core owns private startup-sized pools. Its transitions do no I/O, allocation, clock reads or random
generation. Supply external facts explicitly. The selected real adapter and simulator use the same
production Engine coordination/settlement and Core transitions, as defined in DESIGN. The
expected-value model stores semantic values, owners, charges and pending operations rather than
copies of pools or eviction state.

Keep entry, upload, reader and request identities distinct. A copied generation-checked handle
doesn't retain its resource or make later validation unnecessary. Expose bounded descriptions
instead of pool records, and give disk operations immutable value facts rather than whole entries.

Across suspension or detached disk work, move owned `File` and `Box<[u8]>` resources and checked
identities. Don't borrow reusable request records into the job. A late completion may belong to an
obsolete request and still need settlement. RAII closes the file. Successful unlink, namespace
ordering and release of a logical charge still need verification.

Keep transitions synchronous and explicit. `cancel_upload` and `publication_failed` require
different knowledge of the physical operation, so they stay separate calls. A boolean selecting
between them would conceal that obligation. Represent request and operation phases by the resources
they own instead of a collection of unrelated optional fields.

Exhaustion, oversized input, disconnect, disk-full and I/O failure are operating conditions. Return
an observable outcome or apply the documented cache-loss policy. Assertions check internal
relationships after input validation and handled failures. An unexpected invariant failure must not
be converted into ordinary capacity rejection. Tests must observe these relationships without
relying on the implementation's assertions.

Keep selection, encoding and resource settlement separate. The response handler chooses an outcome,
the encoder writes its bytes, and the resource owner applies the I/O result. A diagnostic label
doesn't become a second state machine.

Core, Engine and server have the dependency direction in DESIGN. Add Engine with its first working
owned-write coordinator, not an empty scaffold. Async runtimes, more packages, traits, shared
mutable state, batching and specialized indexes need a concrete ownership or measured access-pattern
benefit. An interface for real and simulated disk work has to preserve failure, publication, reader
lifetime and cleanup. It doesn't need options for a hypothetical remote backend.

Keep fields and helpers private. Use `pub(super)` for parent-facing internals, `pub(crate)` for
necessary wider crate access and `pub` for deliberate external interfaces.

The three product crates are unpublished and do not promise a public SDK. Cross-crate Rust
interfaces are private implementation contracts. Don't widen visibility or expose mutable pools for
tests. HTTP, configuration, diagnostics and installation behavior are the external interfaces.
Python fixtures and `xtask` are optional developer tooling, not client runtime components. DESIGN
owns the client-companion boundary.

Application code denies unsafe Rust. The sole exception is `crates/kuna-server/src/allocation.rs`, a
measurement-only System allocator forwarder. It must preserve the allocator contract and cannot be a
correctness premise. Use maintained dependencies for OS calls, HTTP syntax, hashes and
serialization. Keep Kuna policy in its own owners.

<a id="share-facts-not-expected-results"></a>

### Shared facts and independent expectations

Declare a production fact once. Its consumers use that declaration or derive dependent values from
it. Equal numbers with different meanings remain separate facts. Simulation fixtures may reuse their
input configuration.

Expected results are different. Storage encoding uses `kuna_core::ENVELOPE_BYTES`, while the model
states its expected charge independently. Otherwise an accidental format change would alter both the
result and the expected answer. Literal wire fixtures and expected operation coverage have the same
requirement. Explain intentional duplication where that expectation is declared.

## Python tooling

Fixtures, observers and orchestration are maintained code. An incorrect observer can accept a broken
cache or reject a correct one. Apply the same naming, ownership and independent-expectation rules as
in Rust.

Use descriptive `snake_case` names. Put the domain or subject first and units last, such as
`request_latency_ms`, `body_bytes` and `window_cpu_seconds`. Use `window_started_at_seconds` for a
monotonic time point and `window_elapsed_seconds` for a duration. Preserve names in retained records
and external interfaces unless their contract changes intentionally.

Group preparation, execution, observation and cleanup with blank lines when responsibility changes.
Keep homogeneous record construction together. Prefer direct branches and loops to dense
expressions. Extract a helper when it owns a rule, not merely to shorten a function.

Annotate cross-module boundaries and meaningful records. Use `TypedDict` for serialized records,
small dataclasses for owned values and narrow protocols for genuinely shared lifecycle interfaces.
Represent unavailable resources explicitly and check them before use. Keep subprocess, socket, file
and thread cleanup visible. Standard-library types do not need local wrapper frameworks.

Treat decoded JSON and subprocess output as external data. Validate consumed fields before narrowing
their types. Keep independent evidence acceptance separate from producer schemas. Do not make a
checker pass with blanket suppressions, mass `Any` or unchecked casts. A narrow exception needs a
specific technical reason at its owner.

Ruff checks syntax and name errors, import order, bug patterns, Python-version compatibility,
redundant collection construction and selected suspicious constructs. `ruff.toml` owns the exact
selection. Pyright checks every maintained Python file in strict mode, using Python 3.10 semantics.
`pyrightconfig.json` owns its scope and mode. Lint findings and type-check warnings fail the gate.
Neither check proves runtime behavior or useful phase grouping. Keep independent tests and the
execution-boundary checks in TESTING.

## Formatting and checks

<a id="use-the-canonical-formatter"></a>

Run `cargo xtask fmt`. [dprint](https://dprint.dev/) selects files and invokes native Rust/Python
formatters through its exec plugin. [rustfmt](https://github.com/rust-lang/rustfmt) uses
`nightly-2026-07-03`, selected by [dprint.json](dprint.json) and provisioned by
[xtask/src/tools.rs](xtask/src/tools.rs). [rustfmt-nightly.toml](rustfmt-nightly.toml) sets a
100-column width, `Default` small-item heuristics, `Crate` import granularity and `StdExternalCrate`
import groups.

Compilation and Clippy use the stable pin in `rust-toolchain.toml`. The stable `rustfmt.toml` keeps
ordinary `cargo fmt` usable. xtask owns canonical import formatting. Dprint runs rustfmt directly,
so an ambient `RUSTFMT` doesn't select a different formatter. Setup provisions the dated toolchain,
checksum-pinned [Ruff](https://docs.astral.sh/ruff/), dprint,
[Pyright](https://github.com/microsoft/pyright) and the local exec-plugin archive. Pyright uses an
existing Node.js runtime. Checks never install tools or dependencies.

`Cargo.toml` uses [Clippy](https://doc.rust-lang.org/clippy/)'s default `all` group with selected
checks for debug/unfinished code, redundant clones and wildcard imports. CI denies warnings. Add a
lint for a demonstrated problem, not a copied pedantic/nursery catalog. There is no general
source-style framework to extend. [TESTING](docs/TESTING.md) owns commands and lane selection.

## Documentation and checks

Give each substantive module `//!` documentation explaining its responsibility and boundaries.
Explicitly shared functions, inherent methods, types, aliases, constants and statics need
caller-facing rustdoc, including restricted visibility such as `pub(super)` and `pub(in ...)`.
Shared trait members need caller contracts. Trait implementations inherit those contracts.
Re-exports refer to the original documentation rather than duplicating it.

Say what a caller needs to know. This accessor distinguishes acknowledged progress from pending
work:

```rust
/// Counts acknowledged sequential body bytes, excluding pending or failed writes.
pub(super) fn written_bytes(self) -> u64 {
    self.written_bytes
}
```

Document bounds, ownership, side effects, failure and cancellation where they affect use. Separate
what a caller must arrange from what the function validates. Use `# Errors`, `# Panics` and examples
when they help, without empty mandatory headings. Prefer removing caller-reachable panics. An
internal ordering obligation can need explanation even where compiler lints don't reach.

Private helpers, fields and variants need no comments by default. Clarify names and flow first.
Comments are useful for an invariant, ownership transfer, ordering, units or a tradeoff that remains
unclear. They aren't a line-by-line narration or a history of previous edits. Name counters so a
reader can tell file reads from socket delivery. Record a decision at its owner and link to it.

`cargo xtask docs-check` combines a Syn declaration check with warning-denying rustdoc and private
item rendering. Syn sees cfg-disabled branches and test seams before cfg evaluation, but doesn't
expand macros. It rejects absent or empty literal docs. `#[doc(hidden)]` and ordinary comments don't
supply a caller contract. Included/generated docs still need compiler validation and review.

This fills a gap: `missing_docs` follows externally reachable APIs, while Clippy's crate-item mode
misses some nested parent-facing interfaces and reports some root-private helpers. Keep the check on
parsed declarations. Don't widen visibility or add private boilerplate just to satisfy a lint. A
nonempty comment and a working rustdoc link don't establish that the explanation is useful.

<a id="keep-facts-with-their-owner"></a>

### Keeping the design stable

README owns purpose, current support and the quick start. DESIGN owns the chosen architecture,
state/ownership rules, equations and reasons for decisions. TESTING owns observers, commands and
what each execution boundary establishes. This file owns contributor conventions. AGENTS is the
short entry point. Code and rustdoc own local mechanics.

Implement toward the design. A refactor, completed issue or extra regression test doesn't require a
general documentation pass. Update the owning page when its meaning, procedure or links change. A
deliberate design change needs the reason, changed obligations and affected checks. If code and
design disagree, resolve the disagreement instead of quietly making both say the same thing. Keep
unimplemented design labelled.

Before changing behavior, identify the invariant and the test that can detect its violation. Keep
fixed ordering and crash schedules that exploration can't reliably reach. Snapshots preserve
semantic observations, not private layout. A failing oracle isn't a reason to regenerate its
expectations. Inspect the finished diff and run the owning lane. For prose, check actors, units,
preconditions, outcomes and current-versus-selected status as carefully as code.

## References

TigerBeetle's
[style](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md),
[architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md)
and
[simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md)
are references for explicit ownership, bounded costs and production-code simulation. Kuna hasn't
adopted consensus, a custom storage engine, direct I/O, dependency bans or assertion/function-length
quotas. Damaged values can become misses and be recomputed. There is no acknowledged power-loss
durability guarantee.
