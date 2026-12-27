"""Observe file inventories, literal stored bytes and process counters independently of workloads."""

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from kuna_tooling.measurement import measurement_identity, process_usage, store_snapshot


def test_measurement_identity_hashes_selected_binary_manifest_and_configuration(
    tmp_path: Path,
) -> None:
    evidence = tmp_path / "capacity"
    evidence.mkdir()
    binary = tmp_path / "selected-kuna"
    binary.write_bytes(b"selected executable")
    explicit = tmp_path / "explicit.txt"
    explicit.write_bytes(b"explicit manifest")
    local = evidence / "source-sha256.txt"
    local.write_bytes(b"local manifest")
    (tmp_path / "source-sha256.txt").write_bytes(b"parent manifest")
    configuration = {"workers": 2, "mode": "warm"}
    configuration_bytes = b'{"mode": "warm", "workers": 2}'

    # Only host metadata reads are synthetic; identity inputs remain real files.
    read_text = Path.read_text

    def host_text(path: Path) -> str:
        if path == Path("/proc/mounts") or path.is_relative_to("/sys/devices/system/cpu"):
            return "fixture host metadata"
        return read_text(path)

    def check_identity(expected_manifest: bytes) -> None:
        identity = measurement_identity(evidence, configuration)
        assert identity["source_manifest_sha256"] == hashlib.sha256(expected_manifest).hexdigest()
        assert identity["binary_sha256"] == hashlib.sha256(b"selected executable").hexdigest()
        assert identity["configuration"] == configuration
        assert identity["configuration_sha256"] == hashlib.sha256(configuration_bytes).hexdigest()

    with (
        patch.dict(os.environ, {"KUNA_BINARY": str(binary)}, clear=True),
        patch.object(os, "sched_getaffinity", return_value={0}, create=True),
        patch.object(Path, "read_text", host_text),
    ):
        with patch.dict(os.environ, KUNA_SOURCE_MANIFEST=str(explicit)):
            check_identity(b"explicit manifest")
        check_identity(b"local manifest")
        local.unlink()
        check_identity(b"parent manifest")


def test_process_observer_preserves_cpu_and_memory() -> None:
    stat_line = "42 (compiler with spaces) " + " ".join(["0"] * 11 + ["100", "50", "30", "20"])
    status_text = "VmRSS: 3 kB\nVmHWM: 7 kB\n"
    with (
        patch("kuna_tooling.measurement.Path.read_text", side_effect=[stat_line, status_text]),
        patch("kuna_tooling.measurement.os.sysconf", return_value=100),
    ):
        usage = process_usage(42)

    assert usage == {
        "cpu_seconds": 1.5,
        "reaped_children_cpu_seconds": 0.5,
        "VmRSS_bytes": 3072,
        "VmHWM_bytes": 7168,
    }


# Specify the on-disk bytes independently of the observer and server encoder.
_ABC_DIGEST = bytes.fromhex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
_ABC_ENVELOPE = b"KUNA0001" + (3).to_bytes(8, "little") + _ABC_DIGEST


@pytest.mark.parametrize(
    "invalid_contents",
    [
        pytest.param(_ABC_ENVELOPE + b"abd", id="wrong-digest"),
        pytest.param(_ABC_ENVELOPE + b"ab", id="short-body"),
        pytest.param(b"wrong!!!" + _ABC_ENVELOPE[8:] + b"abc", id="wrong-magic"),
    ],
)
def test_store_observer_checks_literal_envelopes_and_body_corruption(
    tmp_path: Path, invalid_contents: bytes
) -> None:
    (tmp_path / ".kuna").write_bytes(b"not an object")
    path = tmp_path / ("a" * 64)
    path.write_bytes(_ABC_ENVELOPE + b"abc")

    snapshot = store_snapshot(tmp_path)
    assert snapshot["metadata_records"] == 1
    assert snapshot["charged_bytes"] == 51
    assert snapshot["objects"] == {path.name: {"body_bytes": 3, "sha256": _ABC_DIGEST.hex()}}

    path.write_bytes(invalid_contents)
    with pytest.raises(RuntimeError, match="invalid envelope or body"):
        store_snapshot(tmp_path)


def test_private_upload_is_not_a_settled_store(tmp_path: Path) -> None:
    (tmp_path / ".kuna").touch()
    (tmp_path / ".upload-0-1").touch()
    with pytest.raises(RuntimeError, match="unsettled or unexpected files"):
        store_snapshot(tmp_path)
