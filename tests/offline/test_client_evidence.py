"""Challenge acceptance with missing work, local rebuilds and wrong compiler outputs."""

from unittest.mock import patch

import pytest
from kuna_tooling.client.evidence import verify_plain, verify_protected


def _stats(hits: int, misses: int, writes: int, errors: int) -> dict[str, dict[str, object]]:
    return {
        "stats": {
            "cache_hits": {"counts": {"Rust": hits}},
            "cache_misses": {"counts": {"Rust": misses}},
            "cache_errors": {"counts": {}},
            "cache_read_errors": 0,
            "cache_timeouts": 0,
            "forced_recaches": 0,
            "cache_writes": writes,
            "cache_write_errors": errors,
        }
    }


@pytest.fixture
def artifacts() -> dict[str, str]:
    return {
        f"{index}{suffix}": "a" * 64
        for suffix, count in ((".rlib", 33), (".rmeta", 33), (".d", 34))
        for index in range(count)
    }


@pytest.fixture
def builds(artifacts: dict[str, str]) -> list[dict[str, object]]:
    control: dict[str, object] = {
        "name": "uncached-clean",
        "exit_code": 0,
        "wrapper": "",
        "rustflags": None,
        "argv": ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
        "binary_sha256": "a" * 64,
        "artifact_manifest": artifacts,
    }
    cached = dict(control, wrapper="sccache", username=None, read_only=False)
    populate = dict(cached, name="populate", stats=_stats(0, 33, 33, 0))
    warm = dict(cached, name="warm", stats=_stats(33, 0, 0, 0))
    return [control, populate, warm]


def test_plain_build_requires_matching_outputs_and_warm_hits(
    builds: list[dict[str, object]], artifacts: dict[str, str]
) -> None:
    control, populate, warm = builds
    verify_plain(builds)
    with pytest.raises(ValueError, match="missing client build"):
        verify_plain(builds[:-1])
    for change in (
        {"stats": populate["stats"]},
        {"stats": _stats(0, 0, 0, 0)},
        {"exit_code": 17},
        {"argv": ["cargo", "check"]},
        {"binary_sha256": "b" * 64},
        {"artifact_manifest": {**artifacts, "0.d": "b" * 64}},
    ):
        with patch.dict(warm, change), pytest.raises(ValueError, match="warm"):
            verify_plain(builds)
    with (
        patch.dict(control, wrapper="sccache"),
        pytest.raises(ValueError, match="cached reference"),
    ):
        verify_plain(builds)

    # Matching inventories are not enough, even with 100 outputs.
    del artifacts["0.rmeta"]
    for inventory in (artifacts.copy(), {**artifacts, "extra.d": "a" * 64}, {}):
        with (
            patch.dict(artifacts, inventory, clear=True),
            pytest.raises(ValueError, match="artifact inventory"),
        ):
            verify_plain(builds)


def test_reader_requires_read_only_hits_and_a_distinct_miss_control(
    builds: list[dict[str, object]], artifacts: dict[str, str]
) -> None:
    control, writer, warm = builds
    writer.update(username="writer")
    role = {"username": "reader", "read_only": True, "wrapper": "sccache"}
    warm.update(role, name="reader-warm")
    changed = dict(
        control,
        name="reader-miss-control",
        rustflags="--cfg=access_reader_miss",
        artifact_manifest={**artifacts, "0.d": "c" * 64},
    )
    refused = _stats(0, 33, 0, 33)
    miss = dict(changed, **role, name="reader-miss", stats=refused)
    reader = [warm, changed, miss]
    verify_protected([control, writer], reader)
    for fault in (
        {"cache_errors": {"counts": {"Rust": 1}}},
        {"cache_read_errors": 1},
        {"cache_timeouts": 1},
        {"forced_recaches": 1},
    ):
        with patch.dict(refused["stats"], fault), pytest.raises(ValueError, match="cache lookup"):
            verify_protected([control, writer], reader)

    for build, change in (
        (writer, {"stats": refused}),
        (warm, {"username": "writer"}),
        (warm, {"stats": _stats(33, 1, 0, 0)}),
        (warm, {"stats": _stats(33, 1, 0, 1)}),
        (miss, {"read_only": False}),
        (miss, {"stats": _stats(0, 33, 1, 32)}),
        (miss, {"artifact_manifest": artifacts}),
    ):
        with patch.dict(build, change), pytest.raises(ValueError, match=str(build["name"])):
            verify_protected([control, writer], reader)
