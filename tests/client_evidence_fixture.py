"""Independent synthetic client conformance observations, without producer imports."""

from evidence_fixture import EvidenceFixture


def write_client(fixture: EvidenceFixture, prefix: str = "", mode: str = "trace") -> None:
    baseline_build_names = [
        "uncached-clean",
        "populate",
        "warm",
        "crash-restart",
        "empty-restart",
    ]
    build_names = baseline_build_names + (
        []
        if mode == "direct"
        else [
            "interrupted",
            "repaired",
            "probe-warm",
            "invalid-source",
            "unavailable-runtime",
            "unavailable-startup",
        ]
    )
    probe_artifacts = {"libcache_probe.rlib": "b" * 64, "cache_probe.d": "c" * 64}
    if mode == "trace":
        fixture.json(
            prefix + "probe-reference.json",
            {"exit_code": 0, "artifact_sha256": "b" * 64, "artifact_manifest": probe_artifacts},
        )

    build_results: list[dict[str, object]] = []
    for name in build_names:
        hit_count = {"warm": 33, "crash-restart": 33, "probe-warm": 1}.get(name, 0)
        build_results.append(
            {
                "name": name,
                "exit_code": 1 if name in ("invalid-source", "unavailable-startup") else 0,
                "mode": mode,
                "binary_sha256": "a" * 64,
                "artifact_sha256": None if name == "invalid-source" else "b" * 64,
                "artifact_manifest": (
                    {"cache_probe.d": "c" * 64} if name == "invalid-source" else probe_artifacts
                ),
                "stats": {
                    "stats": {
                        "cache_hits": {"counts": {"Rust": hit_count}},
                        "cache_write_errors": 1 if name == "interrupted" else 0,
                    }
                },
            }
        )
    fixture.json(prefix + "results.json", build_results)

    completion_marker = (
        {"completed": True, "mode": "direct"}
        if mode == "direct"
        else {
            "completed": True,
            "builds": 5,
            "fault": {
                "fault": "interrupted_upstream_put",
                "method": "PUT",
                "phase": "interrupted",
                "forwarded_bytes": 1,
                "request_bytes": 2,
            },
        }
    )
    fixture.json(prefix + "client-completed.json", completion_marker)
    fixture.write(prefix + "invalid-source.log", b"error[E0425]: invalid source")


def write_client_identity(
    fixture: EvidenceFixture, name: str, configuration: dict[str, object]
) -> None:
    fixture.identity(
        name,
        {
            **configuration,
            "build_jobs": 4,
            "incremental": False,
            "backend_quota_bytes": 1073741824,
        },
    )
