"""Check real command failure, artifact discovery and the reader retirement boundary."""

import hashlib
import os
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from kuna_tooling.client import journey
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.ripgrep import RipgrepWorkload, artifact_manifest
from kuna_tooling.measurement import store_snapshot
from kuna_tooling.protected_client import retire_reader


def test_plain_build_rejects_previous_completion_evidence(tmp_path: Path) -> None:
    marker = tmp_path / "client-completed.json"
    marker.write_text('{"completed": true}')
    with (
        patch.dict(os.environ, KUNA_ARTIFACT_DIR=str(tmp_path)),
        patch("sys.argv", ["client"]),
        patch.object(journey, "run", side_effect=AssertionError("reused evidence")),
        pytest.raises(RuntimeError, match="empty evidence"),
    ):
        journey.main()
    assert list(tmp_path.iterdir()) == [marker]


def test_uncached_build_discards_old_outputs_and_inherited_wrappers(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "old").touch()
    cargo = tmp_path / "cargo"
    cargo.write_text(
        '#!/bin/sh\n[ -z "$RUSTC_WRAPPER$RUSTC_WORKSPACE_WRAPPER" ] || exit 1\n'
        '[ ! -e "$CARGO_TARGET_DIR/old" ] || exit 2\nexit 17\n'
    )
    cargo.chmod(0o700)
    with patch.dict(
        os.environ,
        PATH=str(tmp_path),
        SCCACHE_BINARY=str(tmp_path / "sccache"),
        RUSTUP_TOOLCHAIN="1.98.0",
        RUSTC_WRAPPER="x",
        RUSTC_WORKSPACE_WRAPPER="y",
    ):
        fixture = ClientFixture(tmp_path, tmp_path, cache_endpoint="unused")
    with closing(fixture):
        with pytest.raises(RuntimeError, match="status 17"):
            RipgrepWorkload(fixture).build("uncached-clean", cached=False)
        assert not (target / "old").exists()
        assert not fixture.results


def test_manifest_hashes_each_restorable_output(tmp_path: Path) -> None:
    deps = tmp_path / "debug/deps"
    deps.mkdir(parents=True)
    outputs = {"lib.rlib": b"archive", "lib.rmeta": b"metadata", "lib.d": b"deps"}
    for name, data in outputs.items():
        (deps / name).write_bytes(data)
    (deps / "ignored.so").touch()
    assert artifact_manifest(tmp_path) == {
        f"debug/deps/{name}": hashlib.sha256(data).hexdigest() for name, data in outputs.items()
    }
    (deps / "lib.rmeta").write_bytes(b"")
    with pytest.raises(RuntimeError, match="empty compiler output"):
        artifact_manifest(tmp_path)


def test_ripgrep_requires_expected_match_count_even_on_success(tmp_path: Path) -> None:
    executable = tmp_path / "target/debug/rg"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"#!/bin/sh\necho 1\n")
    executable.chmod(0o700)
    workload = RipgrepWorkload(Mock(work=tmp_path))
    with pytest.raises(RuntimeError, match="wrong executable output"):
        workload.verify_binary("warm")
    correct = b"#!/bin/sh\necho 2\n"
    executable.write_bytes(correct)
    assert workload.verify_binary("warm") == hashlib.sha256(correct).hexdigest()


def test_writer_samples_allocation_after_writeback(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    key = root / ("a" * 64)
    probe = root / "probe"
    settled: set[int] = set()

    def populate_store() -> None:
        for path in (key, probe):
            body = path.name.encode()
            path.write_bytes(
                b"KUNA0001" + len(body).to_bytes(8, "little") + hashlib.sha256(body).digest() + body
            )

    def flush(fd: int) -> None:
        settled.add(os.fstat(fd).st_ino)

    def allocation(path: Path) -> os.stat_result:
        # Model a change in allocated blocks without changing any file contents.
        return Mock(st_blocks=16 if os.stat(path).st_ino in settled else 8)

    backend = Mock(root=root)
    backend.start.side_effect = populate_store
    with (
        patch.object(RipgrepWorkload, "build"),
        patch.object(os, "fsync", flush),
        patch.object(Path, "stat", allocation),
    ):
        before = journey.populate(Mock(), backend)
        assert before["allocated_file_bytes"] == 2 * 16 * 512
        retire_reader(Mock(), root, before)

        # Change only the key's reported block count, not its contents or logical charge.
        settled.remove(os.stat(key).st_ino)
        with pytest.raises(RuntimeError, match="changed independently observed"):
            retire_reader(Mock(), root, before)


def test_store_comparison_includes_changes_during_reader_shutdown(tmp_path: Path) -> None:
    def publish(body: bytes) -> None:
        (tmp_path / ("a" * 64)).write_bytes(
            b"KUNA0001" + len(body).to_bytes(8, "little") + hashlib.sha256(body).digest() + body
        )

    publish(b"version A")
    before = store_snapshot(tmp_path)
    reader = Mock()
    reader.close.side_effect = lambda: publish(b"version B")
    with pytest.raises(RuntimeError, match="changed independently observed"):
        retire_reader(reader, tmp_path, before)
