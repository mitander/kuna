# Contributing

Read `README.md`, `TIGERSTYLE.md`, and the changed boundary in `docs/DESIGN.md` and `docs/TESTING.md`.
The executable is research code, not an installed or remotely exposed service.
Use the exact Zig compiler in `.zigversion`. Python fixtures use the standard library.

Commands from the repository root:

```sh
zig build check
zig build native
zig build explore -- 7 1000
```

`check` owns formatting, stdx/naming policy, inline units, bounded simulation and compilation.
`native` executes the actual binary with temporary loopback listeners and owned storage.
Use the client/benchmark and exact-artifact procedures in `docs/TESTING.md` when those boundaries change.
Do not substitute build-only cross-compilation for executed support evidence.

Keep one metadata owner and one writer per checkout. Preserve unrelated research and user data.
Name the invariant before editing. Keep independent expectations and semantic snapshots independent.
Use snake_case functions/variables/files, PascalCase types, unit-qualified fields, and `zig fmt`.
Keep unit tests inline with their implementation, simulation integration in its runner, and E2E checks at the OS/client boundary.

Changes to recovery, publication, access control or hostile-input handling need independent read-only review.
Run the owning lane and inspect the finished diff. Missing required evidence means incomplete.
Do not commit, publish, deploy, install a service, or expose a listener beyond loopback without explicit permission.
