"""Independent synthetic history evidence, without producer imports."""

import json
from dataclasses import asdict

from evidence_fixture import EvidenceFixture, sha256
from kuna_tooling.evidence_json import object_record
from kuna_tooling.history_inputs import build_history


def write_history(fixture: EvidenceFixture) -> None:
    history_inputs: list[dict[str, object]] = [
        {**asdict(build), "rustflags": build.rustflags} for build in build_history()
    ]
    fixture.assertEqual(len(history_inputs), 15)
    control_digests = {
        f"{object_record(item['revision'])['version']}-variant-{item['variant']}": sha256(
            json.dumps(item, sort_keys=True).encode()
        )
        for item in history_inputs
    }
    fixture.assertEqual(len(control_digests), 11)

    fixture.identity(
        "history/history-identity.json",
        {
            "repetitions": 1,
            "inputs": history_inputs,
            "quotas_bytes": [1073741824, 16777216],
            "metadata_entries": 256,
        },
    )
    fixture.json(
        "history/history-completed.json",
        {"schema_version": 1, "completed": True, "repetitions": 1, "distinct_keys": 257},
    )
    fixture.json(
        "history/controls/results.json",
        [
            {"name": name, "exit_code": 0, "binary_sha256": checksum}
            for name, checksum in control_digests.items()
        ],
    )

    for name, mode, quota_bytes in [
        ("reference", "trace", 1073741824),
        ("repeat-0-quota-1073741824", "direct", 1073741824),
        ("repeat-0-quota-16777216", "direct", 16777216),
    ]:
        prefix = "history/" + name + "/"
        fixture.json(
            prefix + "history-completed.json",
            {"completed": True, "mode": mode, "quota_bytes": quota_bytes},
        )
        steps: list[dict[str, object]] = []
        build_results: list[dict[str, object]] = []
        for index, item in enumerate(history_inputs):
            input_name = f"{object_record(item['revision'])['version']}-variant-{item['variant']}"
            build_name = f"step-{index:02}-{input_name}"
            build_results.append(
                {
                    "name": build_name,
                    "mode": mode,
                    "exit_code": 0,
                    "binary_sha256": control_digests[input_name],
                    "stats": {
                        "stats": {
                            "cache_hits": {"counts": {"Rust": 33}},
                            "cache_misses": {"counts": {"Rust": 0}},
                            "cache_write_errors": 0,
                        }
                    },
                }
            )
            step: dict[str, object] = {
                "build": build_name,
                "store": {
                    "objects": {"0" * 64: {"body_bytes": 7, "sha256": "a" * 64}},
                    "probe": None,
                    "metadata_records": 1,
                    "body_bytes": 7,
                    "charged_bytes": 55,
                },
            }
            if mode == "trace":
                step["workload"] = {"offered_keys": [f"{n:064x}" for n in range(257)]}
            steps.append(step)

        fixture.json(prefix + "results.json", build_results)
        fixture.json(prefix + "history.json", steps)
