# Stuva

Stuva is an executable design for a self-hosted build cache shared by development machines and CI.
It stores opaque compiler-result bundles. Client keys are not hashes of stored bytes.

The current prototype supports the narrow sccache 0.18.0 WebDAV workflow described in
[the client experiment](research/cache-client/README.md). It is not a production daemon.
It uses local storage, bounded transfers, private uploads, complete-value publication and structured inspection.
The product goal includes remote sharing. The current listener is deliberately loopback-only and has no authentication.
Do not expose it to a network or use it with untrusted writers.

## Try the design

Install Zig **0.16.0** and Python 3.10 or later. No third-party Python packages are needed.
From this repository:

```sh
zig build check
zig build native
cache_dir=$(mktemp -d)
./zig-out/bin/stuva-prototype "$cache_dir" 8080 1073741824
```

The last command runs in the foreground with a 1 GiB logical object-byte budget.
Use a new, owned directory. The prototype refuses a nonempty directory without its ownership marker.
Stop it with Ctrl-C. Keep the directory to inspect or test recovery.
Do not use this command on valuable data.

In another terminal:

```sh
curl --fail http://127.0.0.1:8080/_inspect
zig build explore -- 7 1000
```

Inspection returns a bounded JSON capture. The second command runs a deterministic simulation prefix.
Neither command restores a live process or its sockets.

The real-client experiment runs on Linux x86-64. macOS executes local development checks only.
No macOS service, remote transport, power-loss durability, or general WebDAV conformance is claimed.

## Read the contracts

- [Design](docs/DESIGN.md): types, ownership, failure rules, budgets and tradeoffs.
- [Testing](docs/TESTING.md): guarantee map, test inventory, replay and evidence boundaries.
- [Stuva style and TigerStyle reference](TIGERSTYLE.md): contributor rules and small mechanical guardrails.
- [Research decisions](research/executable-design/DECISIONS.md): pinned references and initial cost estimates.
- [Measured results](research/executable-design/RESULTS.md): client conformance, matched benchmarks, gate costs and exact source/artifact identities.
