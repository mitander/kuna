# Style

A reader should be able to follow validation, state changes, I/O and settlement without rebuilding a
state machine from flags.

## Names and control flow

Reuse the [design vocabulary](docs/DESIGN.md#keys-and-operation-identities) across modules. Name
actual contents and roles: a request-prefix buffer can contain both the HTTP head and body bytes. A
slot is reusable storage, while a handle also identifies its generation. Don't name a helper after
its current caller merely to record the call graph.

Put units and bounds last: `body_bytes`, `reader_count`, `disk_bytes_max`. Distinguish time points
from durations and counts from limits. Boolean names read as predicates, such as
`has_pending_verification`. Preserve external spellings at adapter boundaries.

A chain should expose a transformation, not hide branching, distinct failures or resource lifetimes.
Introduce a local when it names a useful fact or separates calculation from mutation. Preserve
short-circuiting, bounds checks and fallible evaluation order when extracting expressions.

### Group a function by responsibility

Separate validation, calculation, mutation, I/O and cleanup when the job changes, not after every
statement. Keep one transition or homogeneous record construction together. A short, single-phase
function may need no internal blank line.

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

`Ok(())` finishes settlement. Another blank line would suggest a new responsibility where there
isn't one. Formatting won't choose these groups for you.

## Interfaces, ownership and failure

A useful helper or module hides a rule or mechanism. Removing its interface should make callers
repeat knowledge, not merely lose a forwarding hop. Keep ordered transitions together when splitting
would obscure their obligations. Judge cohesion by production responsibilities, not total lines
including tests.

Add identity types where confusing values would cause a real mistake, not wrappers around every
primitive. A trait, crate, shared owner or specialized index needs a concrete consumer, ownership
benefit or measured access pattern. Consider growth, repeated scans and external calls before
introducing machinery.

Default fields and helpers to private. Kuna's cross-crate Rust APIs are implementation contracts,
not a supported SDK. Don't widen visibility for tests or documentation diagnostics.

Move owned buffers, files and operation records when work can outlive its caller. Make success,
failure and cancellation owners explicit. A copied identity doesn't retain a resource. RAII can
close a file, but cannot prove unlink succeeded or authorize releasing a storage charge. Follow
DESIGN's [coordination contract](docs/DESIGN.md#production-coordination-and-simulation) rather than
introducing another owner or state machine.

Capacity exhaustion, invalid input, disconnect and I/O failure are operating conditions. Return an
observable outcome or follow the documented cache-loss policy. Assertions protect internal
invariants after validation and handled failures. A necessary production `expect` must explain its
invariant, not disguise an operating failure. Don't translate invariant failures into ordinary
capacity rejections. Essential bounded guards must remain active in release builds. Keep expensive
whole-state audits in simulation or explicit verification unless their serving cost is justified.

Check resource arithmetic, allocation layouts and integer conversions. Keep release overflow checks
enabled and generations nonwrapping. Use fixed-width external identities and byte quantities, with
checked conversions to `usize` at indexing boundaries. Name the owner, maximum and purpose of any
steady-state allocation exception. DESIGN owns the
[resource and confidence obligations](docs/DESIGN.md#confidence-disciplines-in-rust), including
physical settlement that Rust moves or destructors alone cannot prove.

### Unsafe code

Application code denies unsafe Rust. The sole exception is
[`allocation.rs`](crates/kuna-server/src/allocation.rs), which forwards unchanged operations to the
System allocator for measurement. It must preserve the allocator contract, and correctness must not
depend on its observations. Use maintained dependencies for OS calls, HTTP syntax, hashes and
serialization. Bounded hot paths follow [DESIGN](docs/DESIGN.md#current-memory-accounting), not a
general allocation ban.

## Tests and review

Name tests for the behavior they establish. Put them at the
[owning boundary](docs/TESTING.md#test-boundaries), with visible preparation, action, observation
and cleanup groups. Fixtures remove irrelevant setup without hiding causal steps. Keep ordered
scenarios together when ordering is the point, even when they are long.

Observe the resource that could fail, not merely a successful response or a production assertion.
Retain fixed fault schedules and semantic snapshots of values, owners, charges and pending work.
Private layout isn't a snapshot contract, and a failing oracle isn't permission to regenerate the
answer.

Declare production facts once and derive dependent values from them. Expected results must stay
independent where sharing would hide a defect. The storage encoder uses `kuna_core::ENVELOPE_BYTES`,
but the model specifies its expected charge separately. Otherwise, an accidental format change could
also change the expected answer. Explain this separation beside the expectation. Simulation may
share input configuration, not production answers or eviction policy.

### Embedded structured data

Present embedded JSON, SQL and other documents with visible fields and nesting, not as minified
single-line blobs. Use multiline raw strings for small documents. For JSON test inputs assembled as
data, `serde_json::json!` keeps the structure visible and emits valid JSON without manual escaping.
Keep malformed-input fixtures literal so construction cannot repair the fault being tested.

Large documents belong in fixture files when their format can be checked by the existing formatter.
Add those files to `dprint.json` for JSON fixtures. Rustfmt formats Rust syntax, not raw-string
contents, so embedded document layout still needs review.

Compare complete parsed JSON values for schema and content expectations. Keep expected fields and
values independent of production types, and include unused array slots and nullable fields when
those are part of the schema. Complete comparisons catch unexpected fields without freezing
incidental object order or whitespace. Large expectations belong in formatted JSON fixtures, not
`concat!` fragments that a reader must mentally assemble.

Use exact-byte expectations where encoding, framing or malformed input is the behavior under test.
Keep those cases small and focused. Short scalar literals and HTTP framing strings need no extra
abstraction. Don't use a normal serializer or request builder to construct a deliberately malformed
input, since it may repair the fault.

Substantial executable fixture programs belong in ordinary source files under the maintained
lint/type scope, with an import-safe entry point. Generated source and configuration should use
readable multiline templates with calculation separated from rendering. Tiny compiler probes and
short generated declarations can remain inline.

## Python tooling

Annotate cross-module interfaces and meaningful records. Use `TypedDict` for serialized records,
small dataclasses for owned values and narrow protocols for genuinely shared lifecycles. Validate
consumed JSON and subprocess fields before narrowing their types. Evidence acceptance stays
independent of producer schemas. Don't hide uncertainty with mass `Any`, unchecked casts or blanket
suppressions. A narrow exception needs a technical reason at its owner.

Ruff's selected lints and strict Pyright checks cover every maintained Python file. Their rules live
in `ruff.toml` and `pyrightconfig.json`.

## Formatting and lints

Run `cargo xtask fmt` for canonical formatting. It runs `cargo fmt --all` for Rust, pinned Ruff for
Python import sorting and formatting, and pinned dprint for Markdown, JSON and TOML. For other lint
repairs, run `.dev-tools/bin/ruff check --fix tests` separately and review the diff. Use
sentence-case Markdown headings and let dprint wrap prose to 100 columns.

[rustfmt.toml](rustfmt.toml) is the single Rust formatting configuration. It uses rustfmt from
[rust-toolchain.toml](rust-toolchain.toml), so ordinary editor formatting and the repository gate
share the same policy without a separate nightly formatter. It sets 100 columns and `Default`
small-item heuristics, with `struct_lit_width = 40` and `array_width = 100`. These overrides keep
short records and homogeneous fixture rows compact while larger records expand. Calls, chains and
conditional expressions retain Default widths. Keep standard-library, external and crate imports
easy to distinguish, but no nightly import regrouping is enforced.

Wrap comments and Rustdoc prose to about 100 columns when editing them. Stable rustfmt does not
reflow them. Links, tables, examples and exact literals may exceed the target. Review owns
readability and documentation quality, not a separate prose-width gate.

`Cargo.toml` owns workspace lint levels. Clippy's default groups warn locally, with correctness
errors kept at `deny`. Selected extra rules check unfinished code, unnecessary ownership copies,
numeric conversions, explicit byte order, discarded results, lock lifetimes, unsafe explanations and
test intent. Compiler lints also deny unsafe code and unused must-use results across every package,
including contributor tooling. CI checks all maintained targets with warnings denied. Add rules for
concrete failure modes, not blanket pedantic, nursery or restriction groups or lexical taste checks.

`clippy.toml` configures those rules without selecting lint levels. It permits ordinary test
`unwrap`, checks test MSRV and private unsafe contracts, and treats cross-crate APIs as internal
implementation contracts rather than a supported SDK. Ordinary test `super::*` remains permitted.
The MSRV comes from Cargo's `rust-version`. Other settings retain the pinned compiler's defaults.

Keep exceptions narrow and explain their technical reason. Prefer `#[expect(..., reason = "...")]`
for a concrete finding, so a stale exception becomes visible. Use `allow` for an intentional scope
policy, such as the isolated unsafe allocator boundary. Checked conversions must preserve the
existing failure policy. A proven bound can justify an invariant `expect` or a checked constant
cast. Best-effort cleanup must not become a panic merely to consume its result. Retain local
large-error and enum-size exceptions where boxing would change resource ownership or allocation,
rather than raising global thresholds. Lint success does not prove physical settlement or replace
independent observations.

## Caller-facing documentation

Give crate roots and substantive modules `//!` documentation explaining their responsibility and
boundaries. Explicit `pub` declarations need caller-facing rustdoc, even inside private modules.
This keeps cross-crate contracts and public methods discoverable without depending on effective
reachability. Trait members need contracts too. Trait implementations inherit them, and re-exports
point to the originals.

Restricted and private interfaces need documentation when correct use depends on consequential
bounds, ownership, side effects, failure, cancellation or ordering. Obvious internal declarations
don't need boilerplate merely because a parent module uses them. Review must establish which
contracts matter.

Separate caller obligations from checks the function performs. Use `# Errors`, `# Panics` and
examples when they add information, not empty sections or duplicated error catalogs. Prefer removing
a caller-reachable panic. Comments explain invariants, ownership transfers, ordering constraints and
tradeoffs, not line-by-line narration or edit history. First consider whether a clearer name, type
or responsibility group removes the need for a comment. Extract a helper only when it hides a rule
or mechanism, not merely to move a few ordered statements out of sight.

Put explanatory `//` comments on their own line immediately above the affected code. Reserve
trailing comments for short, tightly attached value, table or fixture annotations. Safety,
lifecycle, cleanup and ordering obligations always belong on their own lines. Don't manually align
comment columns. Use `//!` at the crate or module owner and `///` above the documented item, without
duplicating the same explanation at the module declaration and in its file.

Crate docs should also show the main usage model, with a compiling example when it helps. Orient the
maintainer without repeating the README, module tree or roadmap. Thin re-exports and obvious glue
don't need ceremonial module headers.

`cargo xtask docs-check` enforces declaration coverage with Syn, including cfg-disabled branches but
not macro expansion. Ordinary comments, empty docs and `#[doc(hidden)]` don't satisfy it. Compiler
`missing_docs` and warning-denying rustdoc with private items rendered also check compiled APIs and
links. Restricted contracts, module explanations and documentation quality remain review
obligations.

## Documentation responsibilities

[README](README.md) owns product orientation, current support and quick start.
[Contributing](CONTRIBUTING.md) is the contributor entry point, and [AGENTS](AGENTS.md) keeps
agent-specific repository constraints. [Development](docs/DEVELOPMENT.md) owns setup and build/check
commands. [Testing](docs/TESTING.md) owns testing strategy, check selection and CI.
[Artifact qualification](docs/testing/artifact-qualification.md) owns API and application-client
acceptance. [Service qualification](docs/testing/service-qualification.md) owns exact-artifact,
protected-route and installed-service procedures. Client, measurement, evidence, simulation and
diagnostic references cover their respective checks and observations. [Design](docs/DESIGN.md) owns
behavior, architecture, resource equations and decisions. This guide owns code expression. Code and
rustdoc own local mechanics.

Lead explanations with the operation and its consequences, then give the exact contract. README
should make the project interesting and let someone try it. Detailed reference pages can be precise
without making every paragraph a checklist. Name Kuna, the client or the resource owner as the actor
rather than assuming a collective author voice. Personal workflows and planning history aren't
product documentation.

Update the owning explanation when a promise, limit, procedure or design changes. A helper rename or
regression test doesn't require unrelated prose changes. Explain intentional design changes with
their reason, obligations and affected checks. Resolve code/design disagreements rather than editing
them away, and label selected but unimplemented behavior. Link directly to the owning page and its
current heading. Update inbound references when moving sections instead of accumulating aliases for
retired headings.

Select completion checks in [TESTING](docs/TESTING.md#required-checks-for-a-change).
