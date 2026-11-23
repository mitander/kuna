"""Observe file inventories, literal stored bytes and process counters independently of workloads."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.measurement import (
    BinaryOutput,
    measurement_identity,
    process_usage,
    require_output,
    store_snapshot,
)
from kuna_tooling.ripgrep import artifact_manifest


class OutputWithHitCount(BinaryOutput):
    cache_hits: int


class ResourceObservationTests(unittest.TestCase):
    def test_measurement_identity_hashes_selected_binary_manifest_and_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "bench"
            evidence.mkdir()
            binary = root / "selected-kuna"
            binary.write_bytes(b"selected executable")
            explicit = root / "explicit.txt"
            explicit.write_bytes(b"explicit manifest")
            local = evidence / "source-sha256.txt"
            local.write_bytes(b"local manifest")
            (root / "source-sha256.txt").write_bytes(b"parent manifest")
            configuration = {"workers": 2, "mode": "warm"}

            # Only host metadata reads are synthetic; identity inputs remain real files.
            read_text = Path.read_text

            def host_text(path: Path) -> str:
                if path == Path("/proc/mounts") or path.is_relative_to("/sys/devices/system/cpu"):
                    return "fixture host metadata"
                return read_text(path)

            def check_identity(expected_manifest: bytes) -> None:
                identity = measurement_identity(evidence, configuration)
                self.assertEqual(
                    identity["source_manifest_sha256"],
                    hashlib.sha256(expected_manifest).hexdigest(),
                )
                self.assertEqual(
                    identity["binary_sha256"], hashlib.sha256(b"selected executable").hexdigest()
                )
                self.assertEqual(identity["configuration"], configuration)
                self.assertEqual(
                    identity["configuration_sha256"],
                    hashlib.sha256(b'{"mode": "warm", "workers": 2}').hexdigest(),
                )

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

    def test_compiler_inventory_hashes_all_restorable_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dependencies = root / "debug/deps"
            dependencies.mkdir(parents=True)
            restorable_outputs = {
                "lib.rlib": b"archive",
                "lib.rmeta": b"metadata",
                "lib.d": b"dependencies",
            }
            for name, content in restorable_outputs.items():
                (dependencies / name).write_bytes(content)
            (dependencies / "ignored.so").write_bytes(b"ignored")

            self.assertEqual(
                artifact_manifest(root),
                {
                    "debug/deps/" + name: hashlib.sha256(content).hexdigest()
                    for name, content in restorable_outputs.items()
                },
            )

    def test_shared_benchmark_process_observer_preserves_cpu_and_memory(self) -> None:
        stat_line = "42 (compiler with spaces) " + " ".join(["0"] * 11 + ["100", "50", "30", "20"])
        status_text = "VmRSS: 3 kB\nVmHWM: 7 kB\n"
        with (
            patch("kuna_tooling.measurement.Path.read_text", side_effect=[stat_line, status_text]),
            patch("kuna_tooling.measurement.os.sysconf", return_value=100),
        ):
            self.assertEqual(
                process_usage(42),
                {
                    "cpu_seconds": 1.5,
                    "reaped_children_cpu_seconds": 0.5,
                    "VmRSS_bytes": 3072,
                    "VmHWM_bytes": 7168,
                },
            )


class StoreObserverTests(unittest.TestCase):
    def test_store_observer_checks_literal_envelopes_and_body_corruption(self) -> None:
        digest = bytes.fromhex("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        envelope = b"KUNA0001" + (3).to_bytes(8, "little") + digest
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".kuna").write_bytes(b"not an object")
            path = root / ("a" * 64)
            path.write_bytes(envelope + b"abc")

            snapshot = store_snapshot(root)

            self.assertEqual(snapshot["metadata_records"], 1)
            self.assertEqual(snapshot["charged_bytes"], 51)
            self.assertEqual(
                snapshot["objects"], {path.name: {"body_bytes": 3, "sha256": digest.hex()}}
            )

            invalid_contents = (
                envelope + b"abd",  # Same length, wrong digest.
                envelope + b"ab",  # Short body.
                b"wrong!!!" + envelope[8:] + b"abc",  # Wrong magic, valid body.
            )
            for content in invalid_contents:
                path.write_bytes(content)
                with self.assertRaisesRegex(RuntimeError, "invalid envelope or body"):
                    store_snapshot(root)

    def test_private_upload_is_not_a_settled_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".kuna").touch()
            (root / ".upload-0-1").touch()
            with self.assertRaisesRegex(RuntimeError, "unsettled or unexpected files"):
                store_snapshot(root)

    def test_output_control_cannot_be_overridden_by_hit_counters(self) -> None:
        result: OutputWithHitCount = {"binary_sha256": "wrong", "cache_hits": 999999}
        with self.assertRaisesRegex(RuntimeError, "uncached control"):
            require_output(result, "independent-expected")


if __name__ == "__main__":
    unittest.main()
