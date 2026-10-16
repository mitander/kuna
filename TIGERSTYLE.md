# Stuva style

This is Stuva's engineering contract, not a copy of TigerBeetle's rules.
The reference is [TigerStyle at 0450c32](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/TIGER_STYLE.md).
Its useful ideas are explicit ownership, bounded resources, mechanical cost reasoning, and tests that run production code.
The companion references are [architecture](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/ARCHITECTURE.md)
and [deterministic simulation](https://github.com/tigerbeetle/tigerbeetle/blob/0450c32b2c3c3ab6114f3402cc601341cc8192aa/docs/internals/vopr.md).

Stuva does not inherit consensus, a custom storage engine, direct I/O, dependency prohibition,
assertion counts, function-length quotas, or TigerBeetle's durability requirements.
A cache can discard a damaged value and recompute it. It must not return an incomplete value as a successful hit.

## Priorities

1. Preserve complete-value publication and resource ownership under failure.
2. Keep memory, work, concurrency and storage accounting bounded.
3. Make transitions and diagnostics understandable.
4. Measure throughput and tail latency before adding specialized machinery.

A shorter implementation is not necessarily simpler. Prefer fewer concepts and one owner per invariant.
Do not generalize different failure modes into a uniform API for appearance alone.

## Names and vocabulary

Use `snake_case` for owned functions, variables and files. Use `PascalCase` for types.
Preserve required external API spellings, such as Python's `setUp`, at their adapter boundary.
Use names from [the design vocabulary](docs/DESIGN.md#vocabulary) in code, tests, diagnostics and prose.
Keep units at the end: `body_bytes`, `deadline_ms`, `reader_count`, `disk_bytes_max`.
A slot is reusable storage. A handle includes its generation. An identity is not an array index.

Prefer descriptive words over abbreviations. Short loop indices are acceptable in small local loops.
Use `null` for absence and typed errors for expected failures. Do not encode state in unexplained integer values.
External sentinels, such as a POSIX descriptor's `-1`, stay at the adapter boundary.
Use named configuration facts rather than unexplained capacities inside algorithms.

Use `zig fmt`. There is no line-count or assertion-count target.
Keep functions at their ownership boundary, not at an arbitrary screen length.
A helper earns its place when it hides a coherent mechanism, not merely several lines.

## Ownership and control flow

One owner mutates metadata. Adapters own OS resources until their completion fence.
Do not keep pointers into reusable records across an asynchronous boundary.
Pass generation-checked handles in completion messages. Late messages cannot authorize new work.

Keep transitions synchronous and explicit. Any operation that can suspend must name the state and
resources that survive suspension. Plain records are the default. SoA, intrusive queues, batching,
and specialized indexes need an observed access-pattern benefit.

The core does not read clocks, generate random values, perform I/O, or allocate during transitions.
Inject external facts. Treat cancellation as a transition, not permission to forget outstanding resources.

Pool exhaustion, oversize input, disconnects, disk-full and I/O errors are operating conditions.
Return an observable failure or apply a documented cache-loss policy. Do not assert on them.
Use assertions for internal relationships that remain true after validated inputs and handled operating failures.
Test those relationships with an independent checker rather than relying only on assertions inside the implementation.

## Standard library adaptations

`research/executable-design/stdx.zig` owns general-purpose strengthened stdlib contracts.
Each public function declares its exact replacement and invariant in `replacements`.
Compile-time checks reject an undeclared wrapper. `tidy.zig` consumes that same registry.

The checker rejects direct references to replaced APIs, including function aliases.
It also rejects aliases or reflection of ancestor namespaces that would conceal those references.
Imports use literal, unescaped paths. Bind the standard library as `const std = @import("std");`.
The standard-library root and selectors use unescaped identifiers. These restrictions keep the lexical check explicit.
The checker is not Zig name resolution, a malicious-code sandbox, or a general lint framework.

A new wrapper must have a concrete invariant, a smaller or safer caller interface, and an inline boundary/property test.
Do not wrap every stdlib function. Domain policy belongs in its owner, not in `stdx`.
For example, HTTP profile restrictions remain in `protocol.zig`, and filesystem publication remains in `files.zig`.

## Comments and documentation

Comments explain invariants, ownership transfer, ordering, units, or a non-obvious tradeoff.
Do not narrate syntax or preserve an edit diary. Put a consequential decision at its owner once.
Use `///` for a public contract and `//` for an implementation explanation.
State error behavior, ownership and invalidation when callers need those facts.

Use one term for one concept. Keep sentences direct and attach limits to claims.
A proposed capability is not implemented behavior. A passing simulation is not native filesystem evidence.
Document actual commands, the tested artifact, and missing evidence separately.

Canonical owners:

- `README.md`: purpose, current support boundary and quick start.
- `docs/DESIGN.md`: state, ownership, resource equations, decisions and deployment boundary.
- `docs/TESTING.md`: guarantees, test inventory, oracles, commands and proof limits.
- `TIGERSTYLE.md`: this contributor style contract.
- `research/`: executable experiments and source-bound measurements.

## Tests and changes

Use the [test-selection rules](docs/TESTING.md#choose-the-smallest-proof-owner).
Prefer an invariant or generated property over another isolated example when it protects the same guarantee.
Keep a small regression when its failure schedule exposes a distinct bug that the generator cannot reliably reach.
A semantic snapshot should preserve meaningful observations, not incidental private layout.

Before changing code, name the affected invariant and its proof owner.
After changing it, inspect the diff and run the owning lane.
Do not change an independent oracle or golden snapshot merely to make a new implementation pass.
Review intentional contract changes explicitly, including their negative cases and migration consequences.
