"""Independent synthetic benchmark evidence, without producer imports."""

from evidence_fixture import EvidenceFixture


def write_benchmark(fixture: EvidenceFixture) -> None:
    fixture.identity(
        "benchmark-identity.json",
        {
            "repetitions": 1,
            "response_hashing": True,
            "transfer_quota_bytes": 1073741824,
            "pressure_quota_bytes": 16777216,
        },
    )
    fixture.json("benchmark-completed.json", {"completed": True, "repetitions": 1})

    # List fixture workloads here, not through the verifier under test.
    window_specs = [
        (method, size_bytes, concurrency, operation_count, False, False)
        for size_bytes, operation_count in [(4096, 64), (1048576, 32), (8388608, 16)]
        for concurrency in (1, 8)
        for method in ("PUT", "GET")
    ]
    window_specs += [
        ("PUT", 65536, 8, 128, False, False),
        ("GET", 65536, 8, 128, False, False),
        ("GET", 1048576, 1, 16, False, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, False),
        ("PUT", 65536, 8, 384, True, True),
    ]

    windows: list[dict[str, object]] = []
    for index, (
        method,
        size_bytes,
        concurrency,
        operation_count,
        pressure,
        inspection,
    ) in enumerate(window_specs):
        key_count = 16 if index in (12, 13) else operation_count
        window: dict[str, object] = {
            "method": method,
            "size_bytes": size_bytes,
            "concurrency": concurrency,
            "operations": operation_count,
            "pressure": pressure,
            "inspection": inspection,
            "offered": operation_count,
            "successful": operation_count,
            "rejected": 0,
            "admitted": {"confirmed": operation_count, "unknown": 0},
            "statuses": {"201" if method == "PUT" else "200": operation_count},
            "latency_ms": {
                name: {"count": operation_count if name == "success" else 0}
                for name in ["success", "rejection", "miss", "error", "timeout"]
            },
            "workload": {
                "page_advice_files": 1 if index == 14 else 0,
                "unique_keys": key_count,
                "size_distribution": [{"body_bytes": size_bytes, "objects": key_count}],
                "unique_body_bytes": size_bytes * key_count,
                "retained_payload_bytes": size_bytes * key_count,
                "expected_digest_bytes": key_count * 32,
                "reused_operations": operation_count - key_count,
                "first_offered_put_keys": key_count if method == "PUT" else 0,
                "repeated_put_attempts": operation_count - key_count if method == "PUT" else 0,
            },
        }
        if index >= 16:
            window["comparison"] = "inspection_pair"
            window["initial_store"] = "empty"
        windows.append(window)

    fixture.json("bench-repeat-0/benchmark.json", windows)
