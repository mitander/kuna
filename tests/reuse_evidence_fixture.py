"""Independent synthetic reuse evidence, without producer imports."""

import hashlib
import json

from evidence_fixture import EvidenceFixture
from kuna_tooling.evidence_json import object_record


def write_reuse(fixture: EvidenceFixture) -> None:
    configuration: dict[str, object] = {
        "build": ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
        "incremental": False,
        "rustflags": None,
        "cargo_encoded_rustflags": None,
        "normalization": "none",
        "key_prefix": "rust-ci/v1",
        "workers": [
            {
                "source_root": f"/job/{worker}/ripgrep",
                "source_commit": "e89fff89ac9af12e8d4ce9d5fd07beb408ca730f",
                "lockfile_sha256": "7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64",
                "environment": {
                    "RUSTFLAGS": None,
                    "CARGO_ENCODED_RUSTFLAGS": None,
                    "CARGO_INCREMENTAL": "0",
                    "RUSTUP_TOOLCHAIN": "1.98.0",
                },
                "target": f"/job/{worker}/target",
                "client_socket": f"/run/{worker}.sock",
                "client_configuration": f"/job/{worker}/config",
            }
            for worker in ("a", "b")
        ],
    }
    fixture.identity("reuse/identity.json", configuration)
    artifact_manifests = {
        worker: {
            f"debug/deps/{name}": worker * 64
            for name in (
                *[f"libcrate{index}.rlib" for index in range(33)],
                *[f"libcrate{index}.rmeta" for index in range(33)],
                *[f"crate{index}.d" for index in range(34)],
            )
        }
        for worker in ("a", "b")
    }

    def stats(hit_count: int = 0, miss_count: int = 33) -> dict[str, object]:
        return {
            "stats": {
                "cache_hits": {"counts": {"Rust": hit_count}},
                "cache_misses": {"counts": {"Rust": miss_count}},
                "cache_write_errors": 0,
            }
        }

    for worker, initial_build_name in (("a", "populate"), ("b", "cross-root")):
        build_results: list[dict[str, object]] = [
            {
                "name": name,
                "exit_code": 0,
                "seconds": 10.0,
                "binary_sha256": worker * 64,
                "artifact_manifest": artifact_manifests[worker],
            }
            for name in ("uncached-reference", initial_build_name, "same-root-warm")
        ]
        build_results[1]["stats"] = stats()
        build_results[2]["stats"] = stats(33, 0)

        probe_artifacts = {"libcache_probe.rlib": "c" * 64, "cache_probe.d": "d" * 64}
        fixture.json(
            f"reuse/{worker}/probe-reference.json",
            {"exit_code": 0, "artifact_sha256": "c" * 64, "artifact_manifest": probe_artifacts},
        )
        for name in ("valid-probe", "warm-probe", "invalid-source"):
            is_invalid_source = name == "invalid-source"
            probe_statistics = stats(
                1 if name == "warm-probe" else 0, 1 if name == "valid-probe" else 0
            )
            object_record(probe_statistics["stats"])["cache_writes"] = (
                1 if name == "valid-probe" else 0
            )
            build_results.append(
                {
                    "name": name,
                    "exit_code": 1 if is_invalid_source else 0,
                    "artifact_sha256": None if is_invalid_source else "c" * 64,
                    "artifact_manifest": {} if is_invalid_source else probe_artifacts,
                    "stats": probe_statistics,
                }
            )

        fixture.json(f"reuse/{worker}/results.json", build_results)
        fixture.write(f"reuse/{worker}/invalid-source.log", b"compiler error E0425\n")
        fixture.write(
            f"reuse/{worker}/http.jsonl",
            b"".join(
                (
                    json.dumps(
                        {
                            "phase": "simultaneous-probe-startup",
                            "method": method,
                            "path": "/rust-ci/v1/.sccache_check",
                            "status": 200 if method == "GET" else 201,
                            "request_bytes": 0 if method == "GET" else 5,
                            "request_sha256": hashlib.sha256(
                                b"" if method == "GET" else b"probe"
                            ).hexdigest(),
                        }
                    )
                    + "\n"
                ).encode()
                for method in ("GET", "PUT")
            ),
        )

    fixture.json(
        "reuse/summary.json",
        {
            name: {
                "hits": 33 if name != "cross_root" else 0,
                "misses": 0 if name != "cross_root" else 33,
                "hit_fraction": 1.0 if name != "cross_root" else 0.0,
            }
            for name in ("same_root", "cross_root", "worker_b_warm")
        },
    )
    fixture.json("reuse/completed.json", {"completed": True, "phase": "reuse", "workers": 2})
