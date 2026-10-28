"""Test evidence verification with independent saved files, without Linux lanes or clients."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import (
    array,
    object_record,
)
from kuna_tooling.evidence_json import (
    records as object_records,
)


class EvidenceFileTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.directory = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.artifacts = self.directory / "artifacts"
        self.artifacts.mkdir()

    def write(self, name: str, data: bytes) -> None:
        path = self.artifacts / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def json(self, name: str, value: object) -> None:
        self.write(name, json.dumps(value).encode())

    def test_reader_import_does_not_load_capability_acceptance(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from kuna_tooling.evidence_files import EvidenceFiles; "
                "unexpected = {'kuna_tooling.client_evidence', 'kuna_tooling.history_evidence', "
                "'kuna_tooling.reuse_evidence', 'kuna_tooling.benchmark_evidence', "
                "'kuna_tooling.verify_evidence'} & sys.modules.keys(); "
                "assert not unexpected, unexpected",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_repeated_reads_share_the_cumulative_budget(self) -> None:
        self.write("small", b"123")
        files = EvidenceFiles(self.artifacts)
        with patch("kuna_tooling.evidence_files.TOTAL_BYTES_MAX", 5):
            self.assertEqual(files.read("small"), b"123")
            with self.assertRaisesRegex(ValueError, "total byte bound"):
                files.read("small")
        self.assertEqual(files.file_read_count, 2)

    def test_json_navigation_validates_keys_and_retains_mutation_identity(self) -> None:
        with self.assertRaises(ValueError):
            object_record({1: "not a JSON key"})

        record = {"count": 1}
        values = [record]
        self.assertIs(object_record(record), record)
        self.assertIs(array(values), values)
        self.assertIs(object_records(values)[0], record)

    def test_json_boundaries_reject_wrong_container_shapes(self) -> None:
        files = EvidenceFiles(self.artifacts)
        malformed_objects: list[object] = [None, False, 1, "object", []]
        for value in malformed_objects:
            with self.subTest(value=value):
                self.json("shape.json", value)
                with self.assertRaises(ValueError):
                    files.json("shape.json")

        malformed_arrays: list[object] = [None, {}, [None], [1], ["record"], [[]]]
        for value in malformed_arrays:
            with self.subTest(value=value):
                self.json("shape.json", value)
                with self.assertRaises(ValueError):
                    files.records("shape.json")

    def test_paths_links_special_files_and_bounds(self) -> None:
        files = EvidenceFiles(self.artifacts)
        for name in ["../escape", "/absolute", "a//b", "a/../b", "a\nb"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                files.read(name)

        target = self.directory / "outside"
        target.write_text("not evidence")
        link = self.artifacts / "link"
        link.symlink_to(target)

        with self.assertRaises(OSError):
            files.read("link")

        link.unlink()
        os.link(target, link)

        with self.assertRaisesRegex(ValueError, "standalone regular"):
            files.read("link")

        link.unlink()
        os.mkfifo(link)

        with self.assertRaisesRegex(ValueError, "standalone regular"):
            files.read("link")

        self.write("bounded", b"12345")

        with self.assertRaisesRegex(ValueError, "byte bound"):
            with files.file("bounded", 4):
                self.fail("oversized file accepted")

        with patch("kuna_tooling.evidence_files.TOTAL_BYTES_MAX", 4):
            with self.assertRaisesRegex(ValueError, "total byte bound"):
                EvidenceFiles(self.artifacts).read("bounded")
        with patch("kuna_tooling.evidence_files.FILES_MAX", 0):
            with self.assertRaisesRegex(ValueError, "file count"):
                EvidenceFiles(self.artifacts).read("bounded")

    def test_directory_links_and_changing_evidence_fail(self) -> None:
        self.write("nested/value", b"before")
        directory = self.artifacts / "nested"
        directory.rename(self.artifacts / "saved")
        directory.symlink_to(self.artifacts / "saved", target_is_directory=True)
        files = EvidenceFiles(self.artifacts)

        with self.assertRaises(OSError):
            files.read("nested/value")

        with self.assertRaisesRegex(ValueError, "changed during verification"):
            with files.file("saved/value") as (stream, _):
                self.assertEqual(stream.read(), b"before")
                (self.artifacts / "saved/value").write_bytes(b"changed length")


if __name__ == "__main__":
    unittest.main()
