"""Offline checks for worker isolation and independent client output controls."""

import hashlib
import json
import struct
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.client import (
    ClientSuite,
    artifact_manifest,
    client_processes,
    process_usage,
    require_artifacts,
    require_probe_output,
)
from kuna_tooling.client_history import (
    BuildInput,
    Revision,
    build_input_record,
    store_snapshot,
)
from kuna_tooling.client_records import BuildArtifacts
from kuna_tooling.client_reuse import prepare_workers, require_output


class ClientWorkerTests(unittest.TestCase):
    def test_process_observer_matches_the_exact_socket_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment_paths: list[Path] = []
            for pid, environment_bytes in (
                (101, b"SCCACHE_SERVER_UDS=/run/owned.sock\0"),
                (102, b"SCCACHE_SERVER_UDS=/run/owned.sock-extra\0"),
                (103, b"OTHER=SCCACHE_SERVER_UDS=/run/owned.sock\0"),
            ):
                path = root / str(pid) / "environ"
                path.parent.mkdir()
                path.write_bytes(environment_bytes)
                environment_paths.append(path)

            with patch("kuna_tooling.client.Path.glob", return_value=environment_paths):
                self.assertEqual(client_processes("/run/owned.sock"), [101])

    def test_process_usage_preserves_cpu_and_optional_memory_fields(self) -> None:
        stat_line = "42 (compiler with spaces) " + " ".join(["0"] * 11 + ["100", "50", "30", "20"])
        for status_text, expected_memory_fields in (
            ("Name: compiler\n", {}),
            (
                "VmRSS: 3 kB\nVmHWM: 7 kB\nRssAnon: 1 kB\nRssFile: 2 kB\nOther: 9 kB\n",
                {
                    "VmRSS_bytes": 3072,
                    "VmHWM_bytes": 7168,
                    "RssAnon_bytes": 1024,
                    "RssFile_bytes": 2048,
                },
            ),
        ):
            with (
                self.subTest(status=status_text),
                patch("kuna_tooling.client.Path.read_text", side_effect=[stat_line, status_text]),
                patch("kuna_tooling.client.os.sysconf", return_value=100),
            ):
                self.assertEqual(
                    process_usage(42),
                    {
                        "cpu_seconds": 1.5,
                        "reaped_children_cpu_seconds": 0.5,
                        **expected_memory_fields,
                    },
                )

    def test_command_uses_the_selected_source_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "source"
            source_root.mkdir()
            runtime_root = root / "runtime"
            runtime_root.mkdir()
            evidence = root / "evidence"
            evidence.mkdir()

            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch("kuna_tooling.client.unused_port", return_value=12345),
            ):
                suite = ClientSuite(runtime_root, evidence, mode="direct", source_root=source_root)

            process_counters = {"cpu_seconds": 0, "reaped_children_cpu_seconds": 0}
            with (
                patch("kuna_tooling.client.process_usage", return_value=process_counters),
                patch(
                    "kuna_tooling.client.process_tree_memory",
                    return_value={"rss_bytes": 0, "process_count": 0},
                ),
                patch("kuna_tooling.client.subprocess.Popen") as popen,
            ):
                process = popen.return_value.__enter__.return_value
                process.pid = 123
                process.returncode = 0
                process.wait.return_value = 0
                result = suite.command(["cargo", "build"], "selected-root")

            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(popen.call_args.kwargs["cwd"], source_root.resolve())
            self.assertEqual(suite.environment["CARGO_TARGET_DIR"], str(runtime_root / "target"))
            self.assertNotEqual(source_root, runtime_root)
            self.assertEqual(result["argv"], ["cargo", "build"])

    def test_worker_cleanup_stops_clients_before_removing_their_sockets(self) -> None:
        socket_present_at_close: list[bool] = []

        class CleanupSuite:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                self.environment: dict[str, str] = {}

            def close(self) -> None:
                socket_root = Path(self.environment["SCCACHE_SERVER_UDS"]).parent
                socket_present_at_close.append(socket_root.is_dir())

        def clone(arguments: list[str], **_kwargs: object) -> None:
            Path(arguments[-1]).mkdir()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "evidence"
            evidence.mkdir()
            with (
                patch("kuna_tooling.client_reuse.ClientSuite", side_effect=CleanupSuite),
                patch("kuna_tooling.client_reuse.subprocess.run", side_effect=clone),
                self.assertRaisesRegex(RuntimeError, "fixture interruption"),
                ExitStack() as cleanup,
            ):
                prepare_workers(root / "fixture", evidence, cleanup)
                raise RuntimeError("fixture interruption")

        self.assertEqual(socket_present_at_close, [True, True])


class ClientProcedureTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        evidence = self.root / "evidence"
        evidence.mkdir()

        with (
            patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
            patch("kuna_tooling.client.unused_port", return_value=12345),
        ):
            self.suite = ClientSuite(self.root, evidence, mode="direct")

    def test_renamed_client_is_rejected_before_starting_a_daemon(self) -> None:
        with (
            patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache-candidate"}),
            self.assertRaisesRegex(ValueError, "compiler-wrapper mode"),
        ):
            ClientSuite(self.root, self.suite.evidence)

    def test_client_cleanup_waits_for_the_fixture_owned_process_to_retire(self) -> None:
        self.suite.is_cache_active = True
        self.suite.sccache_pid = 123
        with (
            patch.object(self.suite, "command") as command,
            patch("kuna_tooling.client.client_processes", side_effect=[[123], []]) as processes,
            patch("kuna_tooling.client.time.sleep") as sleep,
        ):
            self.suite.stop_cache("cleanup")

        command.assert_called_once_with(
            [self.suite.sccache, "--stop-server"], "cleanup-stop", timeout_seconds=60
        )
        self.assertTrue(
            all(
                call.args == (self.suite.environment["SCCACHE_SERVER_UDS"],)
                for call in processes.call_args_list
            )
        )
        sleep.assert_called_once_with(0.01)
        self.assertFalse(self.suite.is_cache_active)
        self.assertIsNone(self.suite.sccache_pid)

    def test_client_cleanup_timeout_does_not_claim_process_retirement(self) -> None:
        self.suite.is_cache_active = True
        self.suite.sccache_pid = 123
        with (
            patch.object(self.suite, "command"),
            patch("kuna_tooling.client.client_processes", return_value=[123]),
            patch("kuna_tooling.client.time.monotonic", side_effect=[10, 71]),
            self.assertRaisesRegex(RuntimeError, "did not retire"),
        ):
            self.suite.stop_cache("cleanup")

        self.assertTrue(self.suite.is_cache_active)
        self.assertEqual(self.suite.sccache_pid, 123)

    def test_exited_process_has_unavailable_final_usage_not_zero_measurements(self) -> None:
        process_counters = {"cpu_seconds": 1, "reaped_children_cpu_seconds": 0}
        self.suite.sccache_pid = 321
        for process_exit_error in (FileNotFoundError(), ProcessLookupError()):
            with (
                self.subTest(error=type(process_exit_error).__name__),
                patch(
                    "kuna_tooling.client.process_usage",
                    side_effect=[
                        process_counters,
                        process_counters,
                        process_counters,
                        process_exit_error,
                    ],
                ),
                patch(
                    "kuna_tooling.client.process_tree_memory",
                    return_value={"rss_bytes": 0, "process_count": 0},
                ),
                patch("kuna_tooling.client.subprocess.Popen") as popen,
            ):
                process = popen.return_value.__enter__.return_value
                process.pid, process.returncode = 123, 0
                process.wait.return_value = 0
                result = self.suite.command(["sccache", "--stop-server"], "stop")

            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(
                result["processes"]["sccache"],
                {"unavailable": "process exited before final capture"},
            )

    def test_only_requested_builds_collect_artifact_inventories(self) -> None:
        for collect_artifacts in (False, True):
            with (
                self.subTest(collect=collect_artifacts),
                patch.object(
                    self.suite,
                    "command",
                    return_value={"seconds": 1, "command_children_cpu_seconds": 0, "processes": {}},
                ),
                patch.object(self.suite, "verify_binary", return_value="a" * 64) as verify_binary,
                patch(
                    "kuna_tooling.client.artifact_manifest", return_value={"crate.rlib": "b" * 64}
                ) as artifact_inventory,
            ):
                result = self.suite.build(
                    "control", cached=False, collect_artifacts=collect_artifacts
                )

                verify_binary.assert_called_once_with("control")
                if collect_artifacts:
                    artifact_inventory.assert_called_once_with(self.root / "target")
                    self.assertEqual(result.get("artifact_manifest"), {"crate.rlib": "b" * 64})
                else:
                    artifact_inventory.assert_not_called()
                    self.assertNotIn("artifact_manifest", result)

    def test_probe_reference_runs_rustc_without_the_cache(self) -> None:
        def compile_probe(arguments: list[str], _name: str, **_kwargs: object) -> dict[str, int]:
            self.assertEqual(arguments[0], "rustc")
            self.assertEqual(
                arguments[1:7],
                ["--crate-name", "cache_probe", "--crate-type", "lib", "--emit", "link,dep-info"],
            )
            self.assertEqual(
                (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
            )

            output_root = Path(arguments[-1])
            (output_root / "libcache_probe.rlib").write_bytes(b"uncached archive")
            (output_root / "cache_probe.d").write_bytes(b"dependencies")
            return {"exit_code": 0}

        with (
            patch.object(self.suite, "command", side_effect=compile_probe),
            patch.object(self.suite, "start_cache") as start_cache,
        ):
            reference = self.suite.probe_reference()

        start_cache.assert_not_called()
        self.assertEqual(
            reference["artifact_sha256"], hashlib.sha256(b"uncached archive").hexdigest()
        )
        self.assertEqual(
            reference, json.loads((self.suite.evidence / "probe-reference.json").read_text())
        )
        self.assertEqual(self.suite.results, [])
        require_probe_output(reference, reference)

        wrong_digest = reference.copy()
        wrong_digest["artifact_sha256"] = "a" * 64
        with self.assertRaisesRegex(RuntimeError, "uncached reference"):
            require_probe_output(wrong_digest, reference)

        missing_manifest = reference.copy()
        missing_manifest["artifact_manifest"] = {}
        with self.assertRaisesRegex(RuntimeError, "cache_probe.d"):
            require_probe_output(missing_manifest, reference)

    def test_invalid_probe_requires_compiler_failure_without_hits_or_artifacts(self) -> None:
        compiler_failure_result = {
            "exit_code": 1,
            "artifact_sha256": None,
            "artifact_manifest": {"cache_probe.d": "b" * 64},
            "stats": {"stats": {"cache_hits": {"counts": {"Rust": 0}}}},
        }
        compiler_log = self.suite.evidence / "invalid-source.log"
        compiler_log.write_text("error[E0425]: cannot find value")

        with patch.object(self.suite, "probe", return_value=compiler_failure_result) as probe:
            self.suite.qualify_invalid_source()
        probe.assert_called_once_with("invalid-source", expect_success=False)
        self.assertEqual(
            (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
        )

        for result_changes in [
            {"exit_code": 0},
            {"artifact_sha256": "a" * 64},
            {"artifact_manifest": {"libcache_probe.rlib": "a" * 64}},
            {"artifact_manifest": {"libcache_probe.rmeta": "a" * 64}},
            {"stats": {"stats": {"cache_hits": {"counts": {"Rust": 1}}}}},
        ]:
            with (
                self.subTest(changes=result_changes),
                patch.object(
                    self.suite, "probe", return_value=compiler_failure_result | result_changes
                ),
                self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
            ):
                self.suite.qualify_invalid_source()

        compiler_log.write_text("backend unavailable, not a compiler diagnostic")
        with (
            patch.object(self.suite, "probe", return_value=compiler_failure_result),
            self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
        ):
            self.suite.qualify_invalid_source()

    def test_statistics_validate_consumed_counters_and_retain_external_fields(self) -> None:
        stats = {
            "cache_hits": {"counts": {"Rust": 1}, "external_detail": "retained"},
            "cache_misses": {"counts": {"Rust": 0}},
            "cache_writes": 0,
            "cache_write_errors": 0,
            "compile_fails": 0,
            "non_cacheable_compilations": 0,
            "requests_not_cacheable": 0,
            "not_cached": {"crate-type": 2},
        }
        snapshot = {"stats": stats, "external_metadata": ["unchanged", 7]}
        stats_command = subprocess.CompletedProcess(
            ["sccache", "--show-stats"], 0, stdout=json.dumps(snapshot).encode()
        )

        with patch("kuna_tooling.client.subprocess.run", return_value=stats_command):
            observed_snapshot = self.suite.stats("valid", {})

        self.assertEqual(observed_snapshot, snapshot)

        invalid_counters: list[object] = [True, -1, "0", None, 0.5]
        malformed_stats: list[object] = [
            {**stats, "cache_writes": invalid} for invalid in invalid_counters
        ]
        malformed_stats.extend(
            [
                {**stats, "cache_hits": {"counts": {"Rust": "1"}}},
                {**stats, "cache_misses": {"counts": []}},
                {**stats, "not_cached": {"crate-type": False}},
                {name: value for name, value in stats.items() if name != "compile_fails"},
            ]
        )
        for invalid in malformed_stats:
            stats_command.stdout = json.dumps({**snapshot, "stats": invalid}).encode()
            with (
                self.subTest(stats=invalid),
                patch("kuna_tooling.client.subprocess.run", return_value=stats_command),
                self.assertRaisesRegex(RuntimeError, "invalid sccache statistics"),
            ):
                self.suite.stats("invalid", {})

    def test_statistics_keep_successful_write_settlement_separate_from_compile_failure(
        self,
    ) -> None:
        stats = {
            "cache_hits": {"counts": {"Rust": 0}},
            "cache_misses": {"counts": {"Rust": 1}},
            "cache_writes": 0,
            "cache_write_errors": 0,
            "compile_fails": 1,
            "non_cacheable_compilations": 0,
            "requests_not_cacheable": 0,
            "not_cached": {},
        }
        pending_snapshot = {"stats": stats}
        written_snapshot = {"stats": {**stats, "cache_writes": 1}}
        for successful_compilation in (False, True):
            responses = [
                subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
                for snapshot in (pending_snapshot, written_snapshot)
            ]

            with (
                self.subTest(successful_compilation=successful_compilation),
                patch("kuna_tooling.client.subprocess.run", side_effect=responses) as poll,
                patch("kuna_tooling.client.time.sleep") as wait,
            ):
                observed_snapshot = self.suite.stats(
                    "settlement", {}, successful_compilation=successful_compilation
                )

            self.assertEqual(
                observed_snapshot, written_snapshot if successful_compilation else pending_snapshot
            )
            self.assertEqual(poll.call_count, 2 if successful_compilation else 1)
            self.assertEqual(wait.call_count, 1 if successful_compilation else 0)

    def test_statistics_reject_missing_or_malformed_nested_counts(self) -> None:
        malformed_snapshots: list[object] = [
            None,
            [],
            {"stats": []},
            {"stats": {}},
            {"stats": {"cache_hits": {"counts": {"Rust": "1"}}}},
        ]
        for snapshot in malformed_snapshots:
            completed = subprocess.CompletedProcess(
                ["sccache", "--show-stats"], 0, stdout=json.dumps(snapshot).encode()
            )
            with (
                self.subTest(snapshot=snapshot),
                patch("kuna_tooling.client.subprocess.run", return_value=completed),
                self.assertRaisesRegex(RuntimeError, "invalid sccache statistics"),
            ):
                self.suite.stats("invalid", {})


class HistoryStoreObserverTests(unittest.TestCase):
    def test_input_record_preserves_the_existing_nested_serialization(self) -> None:
        build = BuildInput(Revision("release", "commit", "lock digest"), variant=3)
        self.assertEqual(
            build_input_record(build),
            {
                "revision": {
                    "version": "release",
                    "commit": "commit",
                    "lockfile_sha256": "lock digest",
                },
                "variant": 3,
                "rustflags": "--cfg=kuna_history_3",
            },
        )

    def test_empty_snapshot_has_no_probe_or_charge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(
                store_snapshot(Path(directory)),
                {
                    "objects": {},
                    "probe": None,
                    "metadata_records": 0,
                    "body_bytes": 0,
                    "charged_bytes": 0,
                    "allocated_file_bytes": 0,
                },
            )

    def test_snapshot_reads_independent_envelopes_and_counts_probe_charge(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".kuna").write_bytes(b"owned store marker")
            for name, body in (("a" * 64, b"compiler artifact"), ("probe", b"check")):
                # Literal envelope layout is independent of the snapshot parser.
                envelope = struct.pack(
                    "<8sQ32s", b"KUNA0001", len(body), hashlib.sha256(body).digest()
                )
                (root / name).write_bytes(envelope + body)

            snapshot = store_snapshot(root)

            self.assertEqual(
                snapshot["objects"],
                {
                    "a" * 64: {
                        "body_bytes": 17,
                        "sha256": hashlib.sha256(b"compiler artifact").hexdigest(),
                    }
                },
            )
            self.assertEqual(
                snapshot["probe"], {"body_bytes": 5, "sha256": hashlib.sha256(b"check").hexdigest()}
            )
            self.assertEqual(snapshot["metadata_records"], 2)
            self.assertEqual(snapshot["body_bytes"], 22)
            self.assertEqual(snapshot["charged_bytes"], 118)
            self.assertEqual(
                snapshot["allocated_file_bytes"],
                sum((root / name).stat().st_blocks * 512 for name in ("a" * 64, "probe")),
            )

    def test_snapshot_rejects_invalid_envelopes_and_unsettled_files(self) -> None:
        body = b"artifact"
        valid_header = struct.pack("<8sQ32s", b"KUNA0001", 8, hashlib.sha256(body).digest())
        for contents in (b"short", valid_header + b"wrong!!!", valid_header + body + b"extra"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / ("b" * 64)).write_bytes(contents)
                with self.assertRaisesRegex(RuntimeError, "envelope or body|short envelope"):
                    store_snapshot(root)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".upload-pending").write_bytes(b"")
            with self.assertRaisesRegex(RuntimeError, "unsettled or unexpected"):
                store_snapshot(root)


class ArtifactObserverTests(unittest.TestCase):
    def test_inventory_checks_cached_outputs_not_only_the_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            dependencies_root = target / "debug/deps"
            dependencies_root.mkdir(parents=True)
            for name, body in {
                "libcrate.rlib": b"archive",
                "libcrate.rmeta": b"metadata",
                "crate.d": b"dependencies",
            }.items():
                (dependencies_root / name).write_bytes(body)
            (dependencies_root / "noncacheable.so").write_bytes(b"not an eligible Rust output")

            expected_manifest = {
                "debug/deps/libcrate.rlib": hashlib.sha256(b"archive").hexdigest(),
                "debug/deps/libcrate.rmeta": hashlib.sha256(b"metadata").hexdigest(),
                "debug/deps/crate.d": hashlib.sha256(b"dependencies").hexdigest(),
            }
            self.assertEqual(artifact_manifest(target), expected_manifest)
            require_artifacts(expected_manifest, expected_manifest)

            (dependencies_root / "libcrate.rlib").write_bytes(b"wrong!!")
            with self.assertRaisesRegex(RuntimeError, "libcrate.rlib"):
                require_artifacts(artifact_manifest(target), expected_manifest)

            (dependencies_root / "libcrate.rmeta").unlink()
            with self.assertRaisesRegex(RuntimeError, "libcrate.rmeta"):
                require_artifacts(artifact_manifest(target), expected_manifest)

    def test_another_workers_output_cannot_supply_the_reference(self) -> None:
        reference: BuildArtifacts = {
            "binary_sha256": "a" * 64,
            "artifact_manifest": {"crate.rlib": "b" * 64},
        }
        require_output(reference, reference)

        wrong_binary = reference.copy()
        wrong_binary["binary_sha256"] = "c" * 64
        with self.assertRaisesRegex(RuntimeError, "executable"):
            require_output(wrong_binary, reference)

        wrong_artifact = reference.copy()
        wrong_artifact["artifact_manifest"] = {"crate.rlib": "c" * 64}
        with self.assertRaisesRegex(RuntimeError, "crate.rlib"):
            require_output(wrong_artifact, reference)


if __name__ == "__main__":
    unittest.main()
