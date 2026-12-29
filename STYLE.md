# Style

A maintainer tracing a request should be able to find the validation, the I/O, the metadata change
and the point where the resources come back. Write the code in that order when that's the order in
which it happens.

## Names and control flow

Name what a value actually holds. A request-prefix buffer can already contain part of the body, so
`headers` is a misleading name for it. A slot is storage. A handle identifies one generation of that
slot. Use the same [terms](docs/DESIGN.md#keys-and-operation-identities) in Core, Engine and the
adapter. Name a helper for its job, not its current caller.

Start with the subject so related names sort together. Put units before bounds and other qualifiers:
`body_bytes`, `disk_bytes_max`, `cpu_seconds_initial`, `cpu_seconds_total`. Use the same stem for
pairs like `inspection_before` and `inspection_after`. Distinguish durations from timestamps and
counts from limits. Omit context the reader already has. A boolean should read as a predicate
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
if let Some(old) = self.named_entry(entry.key) {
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

Keep fields and helpers private by default. Use `pub(super)` for an interface within a parent
module's subtree, `pub(crate)` when callers cross that boundary inside the crate, and `pub` for
cross-crate APIs. Those APIs are internal contracts, not a supported SDK. Don't widen visibility for
tests or to satisfy documentation checks. Use distinct types where confusing two values would cause
a real mistake. Add a trait, crate or index for an actual consumer, a clearer ownership boundary or
a measured access pattern. Consider repeated scans and external calls as the workload grows.

When work can outlive its caller, move the buffer, file or job to the next owner. Copying an ID
doesn't retain anything. A destructor can close a file. It can't prove unlink succeeded or release
the corresponding charge. [Engine](docs/DESIGN.md#one-coordinator-for-the-server-and-simulator)
applies the physical result. Don't build another state machine in a caller to predict it.

Invalid input, capacity exhaustion, disconnects and known I/O errors happen in normal operation.
Return the appropriate result or follow the documented cache-loss policy. Reserve assertions for
contradictions _after_ validation. Explain the invariant behind a production `expect`. Don't
translate a broken invariant into an ordinary 507 or turn a best-effort cleanup error into a panic.

Check resource arithmetic, allocation layouts and conversions. Keep overflow checks enabled in
release builds. Generations never wrap. Use fixed-width external identities and byte quantities,
then check the conversion to `usize` where an index is needed. Cheap guards that protect ownership
must remain active in release. Run expensive whole-state audits in simulation or explicit
verification, not on every request. Any steady-state allocation exception needs an owner, maximum
and purpose. See
[what Rust can and can't guarantee](docs/DESIGN.md#what-rust-can-and-cant-guarantee).

### Unsafe code

Application code denies unsafe Rust. The sole exception is
[`allocation.rs`](crates/kuna-server/src/allocation.rs), which forwards unchanged operations to the
System allocator for measurement. Preserve the allocator contract. Correctness mustn't depend on the
meter. Use maintained dependencies for OS calls, HTTP syntax, hashing and serialization.
[Hot-path memory accounting](docs/DESIGN.md#memory-accounting) is more precise than a blanket
allocation ban.

## Tests and review

Name a test for the subject, what it does and the condition that matters. For example,
`test_eviction_preserves_storage_charge_on_unlink_failure` names both the failing operation and the
charge that must survive it. Choose a [test boundary](docs/TESTING.md#what-the-tests-establish)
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

Name the package for the capability, the module for its responsibility and the test for the owner or
behavior it checks. Split at an independent rule, resource lifetime or execution boundary. For
example, the client journey orders the builds, but the client evidence checker decides which
observations count without importing the journey or its record validators.

Annotate cross-module interfaces and meaningful records. Use `TypedDict` for serialized records,
small dataclasses for owned values and narrow protocols for genuinely shared dependencies. Use an
underscore for helpers that aren't part of the module's interface. Keep command entry points safe to
import.

Validate JSON and subprocess output before narrowing types. In particular, the checker that accepts
a run shouldn't derive its expected schema from the producer. Prefer a local, explained exception to
mass `Any`, unchecked casts or blanket suppressions.

Use [`resources.py`](tests/kuna_tooling/resources.py) as a reference for grouping ordered work. Its
cleanup code keeps retirement and directory removal in separate phases, and its docstring explains
why callbacks must be safe to retry. [`evidence_json.py`](tests/kuna_tooling/evidence_json.py) shows
how to check a value before returning it with a narrower type.

Write [offline tests](docs/DEVELOPMENT.md#run-focused-tests) as typed pytest functions with plain
assertions. Put the capability first in related filenames, such as `test_client_commands.py` and
`test_client_evidence.py`. Group executable tests by behavior in `unittest` classes so a contributor
can run one group without installing pytest. Keep the protected transport case names in sync with
the [independent inventory](tests/kuna_tooling/verify_evidence.py).

Read the collected pytest name as a failure report. Keep a generated ID if it names the case, like
`[client]`. Give opaque values a short `ids=` label or put `pytest.param(..., id="wrong-pid")` next
to the row it describes, as in the [restart checks](tests/offline/test_capacity_trial.py). Keep
ordered steps together, like the [manifest selection checks](tests/offline/test_measurement.py). Use
`tmp_path` for disposable files, not roots a live worker may still need. Keep acceptance checks in
standalone commands explicit, independent of pytest and Python's assertion settings.

## Formatting and lints

Run `cargo xtask fmt`. It uses the pinned rustfmt for Rust, Ruff for Python imports and formatting,
and dprint for Markdown, JSON and TOML. Wrap comments and rustdoc to roughly 100 columns. Keep
links, tables and exact literals intact. To apply other Ruff fixes, run
`.dev-tools/python/bin/ruff check --fix tests` separately and inspect the diff. `ruff.toml` and
`pyrightconfig.json` cover every maintained Python file.

[rustfmt.toml](rustfmt.toml) configures the same stable rustfmt used in editors and CI. The width is
100 with `Default` small-item heuristics, `struct_lit_width = 40` and `array_width = 100`. This
keeps short records and homogeneous fixture rows compact. Calls, chains and conditionals use their
default widths. Keep standard-library, external and crate imports distinguishable. There's no
nightly regrouping pass.

Start with module docs, then module declarations and imports, then production items. Put test suites
at the end, whether inline or in a separate module file. Keep conditional implementation choices
next to their production counterparts.

Keep related, uncommented declarations together. Separate independently documented items with a
blank line, even for one-line constants and type aliases. Keep the docs and any attributes attached
to the item. Related fields and enum variants can stay compact with their own short docs.

Inside a block, put a blank line before a comment that starts a new phase. No blank line is needed
at the start of an `impl`, function or branch, or when the comment explains the next line of the
same operation. Use spacing to show phases rather than adding a comment to label each step.

`Cargo.toml` sets workspace lint levels, including for xtask. Cargo rejects unused normal and build
dependencies. Clippy's `-D warnings` doesn't promote Cargo manifest warnings to errors.

Clippy's default groups warn locally and correctness stays at `deny`. Extra rules target unfinished
code, unnecessary copies, conversions, byte order, discarded results, lock lifetimes, unsafe
explanations and test intent. Compiler lints deny unsafe code and unused must-use results. CI denies
warnings across maintained targets. Add a lint for a concrete failure mode, not for every available
pedantic or restriction group.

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

Document externally reachable APIs with `///`. Document trait contracts at the trait.
Implementations inherit them and re-exports point to the original.

For internal interfaces, document what a caller needs beyond the name and type. For example,
[`Engine::submit`](crates/kuna-engine/src/operation.rs) explains what happens to the job and its
credit if the executor refuses it. Explain relationships between fields on the type when they form
one invariant. A self-explanatory internal field doesn't need a comment just because a sibling
module can read it.

Distinguish what a caller must do from what the function checks. Document bounds, ownership
transfers, side effects, failure, cancellation and ordering at their owning interface. Add
`# Errors`, `# Panics` or examples when useful. First consider removing a caller-reachable panic.

Use a reasoned `#[must_use]` when accidentally ignoring a value would lose an obligation, not just
because the value is useful. Say what to do with it and what dropping it does not settle. Add a
small `compile_fail` doctest for a plausible, consequential caller mistake the API is designed to
reject. Test a distinct regression in each snippet and name the rejection it demonstrates. Use
`#![deny(unused_must_use)]` for discard examples. Inspect the diagnostic when adding or changing a
snippet. Don't expose binary internals for a doctest or copy an Engine example into the adapter.
Test server ownership and settlement at the driver or native boundary instead.

Use body comments for reasons the code can't express, such as an ordering constraint or a
non-obvious invariant. Put each comment directly above the code it explains. Use trailing comments
only for short value or table annotations, never safety or cleanup obligations. Don't align comment
columns. If a better name makes the comment redundant, use the name.

Run [the documentation checks](docs/DEVELOPMENT.md#check-documentation). Review the contract against
the implementation, including failure paths and code disabled on the current target.

## Documentation responsibilities

Assume readers know their tools, not this cache. Give instructions directly. Name the component
responsible instead of speaking for a team or repeating the project name. The client chooses the
key, the worker renames the file and the coordinator updates the index.

Start with the consequence, then explain the mechanism. A smaller replacement can still return 507
because a reader can keep the old file charged while the writer reserves the new one. Use the
[accounting table](docs/DESIGN.md#replacement-with-an-active-reader) when the numbers explain more
than another paragraph.

[README](README.md) helps someone decide whether Kuna fits, try it and understand the result. Show
the defaults that affect the first run and one example of a tradeoff. The
[documentation index](docs/README.md) routes client authors, operators and contributors to their
next task. [Contributing](CONTRIBUTING.md) starts a change. Keep core filenames uppercase and use
lowercase kebab-case for supporting guides.

- **Guides** put prerequisites before commands and observable results after them. Show what to do
  when the operation fails.
- **[Configuration](docs/configuration.md)** owns startup syntax, defaults and fixed limits. Keep
  the reasons behind the accounting rules in Design.
- **[Design](docs/DESIGN.md)** owns behavior, invariants and tradeoffs. Label unimplemented designs.
  Keep local mechanics and caller obligations in code and rustdoc.
- **[Development](docs/DEVELOPMENT.md)** owns contributor commands. **[Testing](docs/TESTING.md)**
  selects checks and explains what they establish. Keep detailed schedules in tests.
- **Release notes** identify the tested archive and link to its own instructions. Don't apply an
  older measurement to a new binary or configuration.

Give each fact one authoritative reference. Repeat the facts readers need to make a decision where
that decision comes up. For example, show the object limit beside the storage options so readers
know that a larger store won't accept a larger upload. Link to the full reference.

When a promise, limit, procedure or design changes, update the reference and its summaries together.
A helper rename or another regression case doesn't need a change report. Repair inbound links when
moving a section.

### Markdown

Write sentence-case `#` headings that make sense in an outline and match the section below. Start
procedures with an imperative verb, name the subject of a reference with a concrete noun and
describe the mechanism or consequence in an explanation. Keep sibling headings parallel when they
serve the same purpose.

Use language-tagged fences and relative links to the relevant section. Let dprint wrap prose to 100
columns. Reserve `<details>` for optional material, never prerequisites or warnings.

Use
[GitHub alerts](https://docs.github.com/en/get-started/writing-on-github/getting-started-with-writing-and-formatting-on-github/basic-writing-and-formatting-syntax#alerts)
sparingly, just before the decision they affect. Use `[!NOTE]` for context, `[!TIP]` for a useful
shortcut and `[!IMPORTANT]` for a prerequisite easy to miss. Use `[!WARNING]` for a likely failure
and `[!CAUTION]` for an action that can lose data or cause an unintended replacement. Name the risk
and the safer action. Keep the text useful without color or icons.

### Diagrams and tables

Use a [timeline](README.md#how-replacement-works) for overlapping operations, a
[route map](docs/gateway.md) for connections and a short sequence for state changes. Use a
[table](docs/DESIGN.md#replacement-with-an-active-reader) when readers need to compare values. Keep
commands in language-tagged blocks and literal output or equations in `text`.

Keep each diagram to one point and state it in nearby prose. Use a fenced text block and the same
names as the explanation. Number repeated requests (`GET 1`, `GET 2`) so the reader can follow each
one through a wait or replacement.

Inspect the rendered page and trace each path against the implementation. For example, a PUT can
return 201 only after the coordinator applies the successful rename. A timeline that places the
reply at rename tells the reader the wrong thing even if every arrow lines up.
