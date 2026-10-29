"""Offline controls for the opt-in matching-path Myran pilot."""

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import StatisticsSnapshot
from kuna_tooling.myran_runner import (
    artifacts,
    pilot_filesystem,
    prepare_source,
    run,
    settled_workload,
    source_inventory,
    trial,
)


class MyranRunnerTests(unittest.TestCase):
    def test_artifacts_include_depinfo_metadata_libraries_and_the_correct_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            deps = target / "debug/deps"
            deps.mkdir(parents=True)
            for name in ("liba.rlib", "liba.rmeta", "a.d", "a.o"):
                (deps / name).write_text(name)
            (target / "debug/myran").write_bytes(b"independent executable")
            with patch(
                "kuna_tooling.myran_runner.subprocess.check_output", return_value=b"Usage: myran"
            ):
                observed = artifacts(target)
            self.assertEqual(
                set(observed),
                {"debug/deps/liba.rlib", "debug/deps/liba.rmeta", "debug/deps/a.d", "debug/myran"},
            )
            with (
                patch(
                    "kuna_tooling.myran_runner.subprocess.check_output",
                    return_value=b"Usage: wrong",
                ),
                self.assertRaisesRegex(RuntimeError, "expected help"),
            ):
                artifacts(target)

    def test_source_inventory_keeps_hidden_configuration_but_not_generated_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (
                "Cargo.lock",
                ".cargo/config.toml",
                "src/main.rs",
                "target/output",
                ".git/HEAD",
                ".tmp/state",
            ):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(name)
            self.assertEqual(
                set(source_inventory(root)), {"Cargo.lock", ".cargo/config.toml", "src/main.rs"}
            )

    def test_export_has_git_discovery_without_staging_or_committing_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, runner = root / "source", root / "runner"
            source.mkdir()
            runner.mkdir()
            (source / "Cargo.lock").write_text("fixture")
            (source / "helper.py").write_text("pass\n")
            expected = source_inventory(source)
            self.assertEqual(prepare_source(source, runner), expected)
            self.assertEqual(source_inventory(runner), expected)
            self.assertTrue((runner / ".git/HEAD").is_file())
            self.assertFalse((runner / ".git/index").exists())
            self.assertEqual(list((runner / ".git/refs/heads").iterdir()), [])
            maintained = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(runner),
                    "ls-files",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "-z",
                    "--",
                    "*.py",
                ],
                timeout=20,
            )
            self.assertEqual(maintained, b"helper.py\0")

    def test_uncached_control_removes_targets_and_cached_output_must_match_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, evidence = root / "work", root / "evidence"
            work.mkdir()
            evidence.mkdir()
            target = root / "target"
            target.mkdir()
            (target / "restored-artifact").write_text("not a cache hit")
            with patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}):
                fixture = ClientFixture(work, evidence, mode="direct", source_root=root)
            with (
                patch.object(fixture.session, "command", return_value={}) as command,
                patch("kuna_tooling.myran_runner.artifacts", return_value={"a.rlib": "control"}),
            ):
                trial(fixture, "compile", "base", "uncached", None)
            self.assertFalse(target.exists())
            environment = command.call_args.kwargs["environment"]
            self.assertEqual(environment["CARGO_INCREMENTAL"], "0")
            self.assertEqual(environment["RUSTUP_TOOLCHAIN"], "1.96.1")
            self.assertEqual(environment["CARGO_TARGET_DIR"], str(target.resolve()))
            self.assertFalse("RUSTC_WRAPPER" in environment)
            with (
                patch.object(fixture.session, "command", return_value={}),
                patch("kuna_tooling.myran_runner.artifacts", return_value={"a.rlib": "wrong"}),
                self.assertRaisesRegex(RuntimeError, "differ"),
            ):
                trial(fixture, "compile", "base", "uncached", {"a.rlib": "control"})

    def test_successful_cargo_keeps_failed_probe_counters_and_checks_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work, evidence = root / "work", root / "evidence"
            work.mkdir()
            evidence.mkdir()
            with patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}):
                fixture = ClientFixture(work, evidence, mode="direct", source_root=root)
            stats: StatisticsSnapshot = {
                "stats": {
                    "cache_hits": {"counts": {}},
                    "cache_misses": {"counts": {"Rust": 1}},
                    "cache_writes": 1,
                    "cache_write_errors": 0,
                    "compile_fails": 2,
                    "non_cacheable_compilations": 0,
                    "requests_not_cacheable": 1,
                    "not_cached": {"crate-type": 1},
                }
            }
            with (
                patch.object(fixture.session, "command", return_value={}),
                patch.object(fixture.session, "stats", return_value=stats),
                patch("kuna_tooling.sccache.client_processes", side_effect=[[321], []]),
                patch("kuna_tooling.myran_runner.artifacts", return_value={"a.rlib": "control"}),
            ):
                trial(fixture, "compile", "base", "local", {"a.rlib": "control"})
            result = json.loads((evidence / "compile-base-local.json").read_text())
            self.assertEqual(result["stats"]["stats"]["compile_fails"], 2)
            self.assertTrue(result["matches_uncached"])
            self.assertFalse(fixture.session.is_active)
            self.assertTrue((evidence / "compile-base-local-stats.json").is_file())

    def test_trace_settlement_counts_repeated_writes_not_just_distinct_keys(self) -> None:
        fixture = MagicMock(spec=ClientFixture)
        proxy = MagicMock()
        proxy.lock = threading.Lock()
        proxy.records = [
            {
                "phase": "build",
                "method": method,
                "path": "/" + "a" * 64,
                "status": status,
                "request_bytes": 3,
                "request_sha256": "b" * 64,
            }
            for method, status in (("GET", 404), ("PUT", 201), ("GET", 404), ("PUT", 201))
        ]
        fixture.proxy = proxy
        with patch("kuna_tooling.myran_runner.time.sleep") as sleep:
            result = settled_workload(fixture, "build", 2, 2)
        self.assertEqual(len(result["uploads"]), 1)
        self.assertEqual(result["get_statuses"], {"404": 2})
        sleep.assert_not_called()

    def test_tmpfs_is_rejected_before_expensive_compiler_work(self) -> None:
        with (
            patch("kuna_tooling.myran_runner.subprocess.check_output", return_value="tmpfs\n"),
            patch("kuna_tooling.myran_runner.os.statvfs") as space,
            self.assertRaisesRegex(ValueError, "ext4 scratch"),
        ):
            pilot_filesystem(Path("/fixture"))
        space.assert_not_called()

    def test_existing_runner_is_not_adopted_or_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "runner"
            runner.mkdir()
            marker = runner / "valuable"
            marker.write_text("keep")
            with self.assertRaises(FileExistsError):
                run(root / "source", runner, root / "evidence", None)
            self.assertEqual(marker.read_text(), "keep")

    def test_failure_retains_owned_root_for_retirement_triage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "runner"
            with (
                patch(
                    "kuna_tooling.myran_runner.run_owned",
                    side_effect=RuntimeError("retirement failed"),
                ),
                self.assertRaisesRegex(RuntimeError, "retirement failed"),
            ):
                run(root / "source", runner, root / "evidence", None)
            self.assertTrue(runner.is_dir())

    def test_success_releases_the_path_for_the_next_independent_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "runner"
            with patch("kuna_tooling.myran_runner.run_owned") as owned:
                run(root / "source", runner, root / "a", None)
                run(root / "source", runner, root / "b", root / "a")
            self.assertEqual(owned.call_count, 2)
            self.assertFalse(runner.exists())

    def test_overlapping_source_or_evidence_is_rejected_before_creation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for source, runner, evidence in (
                (root, root / "runner", root / "output"),
                (root / "runner/source", root / "runner", root / "output"),
                (root / "source", root / "runner", root / "runner/evidence"),
            ):
                with (
                    self.subTest(source=source, runner=runner, evidence=evidence),
                    self.assertRaises(ValueError),
                ):
                    run(source, runner, evidence, None)
            self.assertFalse((root / "runner").exists())


if __name__ == "__main__":
    unittest.main()
