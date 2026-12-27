"""Check real command failure, artifact discovery and the reader retirement boundary."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import main
from kuna_tooling.client.ripgrep import RipgrepWorkload, artifact_manifest
from kuna_tooling.measurement import store_snapshot
from kuna_tooling.protected_client import retire_reader


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_plain_rerun_refuses_previous_completion_evidence(self) -> None:
        marker = self.root / "client-completed.json"
        marker.write_text('{"completed": true}')
        with (
            patch.dict(os.environ, KUNA_ARTIFACT_DIR=str(self.root)),
            patch("sys.argv", ["client"]),
            self.assertRaisesRegex(RuntimeError, "empty evidence directory"),
        ):
            main()
        self.assertEqual(list(self.root.iterdir()), [marker])

    def test_failed_uncached_build_cannot_reuse_old_outputs_or_inherited_wrappers(self) -> None:
        target = self.root / "target"
        target.mkdir()
        (target / "old").touch()
        cargo = self.root / "cargo"
        cargo.write_text(
            '#!/bin/sh\n[ -z "$RUSTC_WRAPPER$RUSTC_WORKSPACE_WRAPPER" ] || exit 1\n'
            '[ ! -e "$CARGO_TARGET_DIR/old" ] || exit 2\nexit 17\n'
        )
        cargo.chmod(0o700)
        with patch.dict(
            os.environ,
            PATH=str(self.root),
            SCCACHE_BINARY="/fixture/sccache",
            RUSTUP_TOOLCHAIN="1.98.0",
            RUSTC_WRAPPER="x",
            RUSTC_WORKSPACE_WRAPPER="y",
        ):
            fixture = ClientFixture(self.root, self.root, cache_endpoint="http://127.0.0.1:12345")
        self.addCleanup(fixture.close)
        with self.assertRaisesRegex(RuntimeError, "status 17"):
            RipgrepWorkload(fixture).build("uncached-clean", cached=False)
        self.assertEqual(fixture.results, [])

    def test_manifest_hashes_each_restorable_output(self) -> None:
        deps = self.root / "debug/deps"
        deps.mkdir(parents=True)
        outputs = {"lib.rlib": b"archive", "lib.rmeta": b"metadata", "lib.d": b"deps"}
        for name, data in outputs.items():
            (deps / name).write_bytes(data)
        (deps / "ignored.so").touch()
        self.assertEqual(
            artifact_manifest(self.root),
            {
                f"debug/deps/{name}": hashlib.sha256(data).hexdigest()
                for name, data in outputs.items()
            },
        )
        (deps / "lib.rmeta").write_bytes(b"")
        with self.assertRaisesRegex(RuntimeError, "empty compiler output"):
            artifact_manifest(self.root)

    def test_binary_requires_the_expected_count_not_just_success(self) -> None:
        executable = self.root / "target/debug/rg"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"#!/bin/sh\necho 1\n")
        executable.chmod(0o700)
        workload = RipgrepWorkload(Mock(work=self.root))
        with self.assertRaisesRegex(RuntimeError, "wrong executable output"):
            workload.verify_binary("warm")
        correct = b"#!/bin/sh\necho 2\n"
        executable.write_bytes(correct)
        self.assertEqual(workload.verify_binary("warm"), hashlib.sha256(correct).hexdigest())

    def test_store_comparison_includes_changes_during_reader_shutdown(self) -> None:
        def publish(body: bytes) -> None:
            (self.root / ("a" * 64)).write_bytes(
                b"KUNA0001" + len(body).to_bytes(8, "little") + hashlib.sha256(body).digest() + body
            )

        publish(b"version A")
        before = store_snapshot(self.root)
        reader = Mock()
        reader.close.side_effect = lambda: publish(b"version B")
        with self.assertRaisesRegex(RuntimeError, "changed independently observed"):
            retire_reader(reader, self.root, before)
