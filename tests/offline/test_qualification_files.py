"""Exercise bounded reads without creating a qualification run."""

import json
import os
from pathlib import Path

import pytest
from kuna_tooling import evidence_files
from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import array, object_record, records


def test_read_budget_limits_each_file_and_counts_repeated_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "value").write_bytes(b"123")
    with (
        pytest.raises(ValueError, match="file exceeds byte bound"),
        EvidenceFiles(tmp_path).file("value", 2),
    ):
        pytest.fail("oversized file accepted")
    files = EvidenceFiles(tmp_path)
    monkeypatch.setattr(evidence_files, "FILE_READ_BYTES_TOTAL_MAX", 5)
    assert files.read("value") == b"123"
    with pytest.raises(ValueError, match="total byte bound"):
        files.read("value")
    assert files.file_read_count == 2
    monkeypatch.setattr(evidence_files, "FILE_READ_COUNT_MAX", 0)
    with pytest.raises(ValueError, match="file count"):
        EvidenceFiles(tmp_path).read("value")


def test_json_navigation_rejects_malformed_records_and_keeps_identity(tmp_path: Path) -> None:
    row = {"count": 1}
    values = [row]
    assert object_record(row) is row
    assert array(values) is values
    assert records(values)[0] is row
    with pytest.raises(ValueError, match="JSON object"):
        object_record({1: "not a JSON key"})
    malformed: list[object] = [None, False, 1, "object", []]
    for value in malformed:
        (tmp_path / "shape").write_text(json.dumps(value))
        with pytest.raises(ValueError, match="JSON object"):
            EvidenceFiles(tmp_path).json("shape")
    arrays: list[object] = [None, {}, [None], [1], ["record"], [[]]]
    for invalid in arrays:
        with pytest.raises(ValueError, match="expected JSON"):
            records(invalid)


def test_evidence_requires_unchanged_standalone_files_below_root(tmp_path: Path) -> None:
    root = tmp_path / "artifacts"
    root.mkdir()
    files = EvidenceFiles(root)
    for name in ("../escape", "/absolute", "a//b", "a/../b", "a\nb"):
        with pytest.raises(ValueError, match="unsafe evidence path"):
            files.read(name)

    target = tmp_path / "outside"
    target.write_text("not evidence")
    link = root / "link"
    link.symlink_to(target)
    with pytest.raises(OSError, match="link"):
        files.read("link")
    link.unlink()
    link.hardlink_to(target)
    with pytest.raises(ValueError, match="standalone regular"):
        files.read("link")
    link.unlink()
    os.mkfifo(link)
    with pytest.raises(ValueError, match="standalone regular"):
        files.read("link")

    saved = root / "saved"
    saved.mkdir()
    (saved / "value").write_bytes(b"before")
    (root / "nested").symlink_to(saved, target_is_directory=True)
    with pytest.raises(OSError, match="nested"):
        files.read("nested/value")
    with (
        pytest.raises(ValueError, match="changed during verification"),
        files.file("saved/value"),
    ):
        (saved / "value").write_bytes(b"changed length")
