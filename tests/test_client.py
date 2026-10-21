"""Offline checks for worker isolation and independent client output controls."""

import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kuna_tooling.client import (
    ClientSuite,
    artifact_manifest,
    client_processes,
    require_artifacts,
    require_probe_output,
)
from kuna_tooling.client_reuse import prepare_workers, require_output


class ClientWorkerTests(unittest.TestCase):
    def test_process_observer_matches_the_exact_socket_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = []
            for pid, value in (
                (101, b"SCCACHE_SERVER_UDS=/run/owned.sock\0"),
                (102, b"SCCACHE_SERVER_UDS=/run/owned.sock-extra\0"),
                (103, b"OTHER=SCCACHE_SERVER_UDS=/run/owned.sock\0"),
            ):
                path = root / str(pid) / "environ"
                path.parent.mkdir()
                path.write_bytes(value)
                paths.append(path)
            with patch("kuna_tooling.client.Path.glob", return_value=paths):
                self.assertEqual(client_processes("/run/owned.sock"), [101])

    def test_command_uses_the_selected_source_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            source.mkdir()
            work = root / "runtime"
            work.mkdir()
            evidence = root / "evidence"
            evidence.mkdir()
            with (
                patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
                patch("kuna_tooling.client.unused_port", return_value=12345),
            ):
                suite = ClientSuite(work, evidence, mode="direct", source_root=source)
            usage = {"cpu_seconds": 0, "reaped_children_cpu_seconds": 0}
            with (
                patch("kuna_tooling.client.process_usage", return_value=usage),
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
            self.assertEqual(popen.call_args.kwargs["cwd"], source.resolve())
            self.assertEqual(suite.environment["CARGO_TARGET_DIR"], str(work / "target"))
            self.assertNotEqual(source, work)
            self.assertEqual(result["argv"], ["cargo", "build"])

    def test_worker_cleanup_stops_clients_before_removing_their_sockets(self):
        closed_with_socket = []

        def suite_for(*_args, **_kwargs):
            suite = SimpleNamespace(environment={})

            def close():
                socket_root = Path(suite.environment["SCCACHE_SERVER_UDS"]).parent
                closed_with_socket.append(socket_root.is_dir())

            suite.close = close
            return suite

        def clone(arguments, **_kwargs):
            Path(arguments[-1]).mkdir()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "evidence"
            evidence.mkdir()
            with (
                patch("kuna_tooling.client_reuse.ClientSuite", side_effect=suite_for),
                patch("kuna_tooling.client_reuse.subprocess.run", side_effect=clone),
                self.assertRaisesRegex(RuntimeError, "fixture interruption"),
                ExitStack() as cleanup,
            ):
                prepare_workers(root / "fixture", evidence, cleanup)
                raise RuntimeError("fixture interruption")
        self.assertEqual(closed_with_socket, [True, True])


class ClientProcedureTests(unittest.TestCase):
    def setUp(self):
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

    def test_exited_process_has_unavailable_final_usage_not_zero_measurements(self):
        usage = {"cpu_seconds": 1, "reaped_children_cpu_seconds": 0}
        self.suite.sccache_pid = 321
        for missing in (FileNotFoundError(), ProcessLookupError()):
            with (
                self.subTest(error=type(missing).__name__),
                patch(
                    "kuna_tooling.client.process_usage", side_effect=[usage, usage, usage, missing]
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

    def test_only_requested_builds_collect_artifact_inventories(self):
        for collect in (False, True):
            with (
                self.subTest(collect=collect),
                patch.object(
                    self.suite,
                    "command",
                    return_value=dict(seconds=1, command_children_cpu_seconds=0, processes={}),
                ),
                patch.object(self.suite, "verify_binary", return_value="a" * 64) as verify_binary,
                patch(
                    "kuna_tooling.client.artifact_manifest", return_value={"crate.rlib": "b" * 64}
                ) as inventory,
            ):
                result = self.suite.build("control", cached=False, collect_artifacts=collect)
                verify_binary.assert_called_once_with("control")
                if collect:
                    inventory.assert_called_once_with(self.root / "target")
                    self.assertEqual(result["artifact_manifest"], {"crate.rlib": "b" * 64})
                else:
                    inventory.assert_not_called()
                    self.assertNotIn("artifact_manifest", result)

    def test_probe_reference_runs_rustc_without_the_cache(self):
        def compile_probe(arguments, _name, **_kwargs):
            self.assertEqual(arguments[0], "rustc")
            self.assertEqual(
                arguments[1:7],
                ["--crate-name", "cache_probe", "--crate-type", "lib", "--emit", "link,dep-info"],
            )
            self.assertEqual(
                (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
            )
            output = Path(arguments[-1])
            (output / "libcache_probe.rlib").write_bytes(b"uncached archive")
            (output / "cache_probe.d").write_bytes(b"dependencies")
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
        with self.assertRaisesRegex(RuntimeError, "uncached reference"):
            require_probe_output({**reference, "artifact_sha256": "a" * 64}, reference)
        with self.assertRaisesRegex(RuntimeError, "cache_probe.d"):
            require_probe_output({**reference, "artifact_manifest": {}}, reference)

    def test_invalid_probe_requires_compiler_failure_without_hits_or_artifacts(self):
        baseline = dict(
            exit_code=1,
            artifact_sha256=None,
            artifact_manifest={"cache_probe.d": "b" * 64},
            stats={"stats": {"cache_hits": {"counts": {"Rust": 0}}}},
        )
        log = self.suite.evidence / "invalid-source.log"
        log.write_text("error[E0425]: cannot find value")
        with patch.object(self.suite, "probe", return_value=baseline) as probe:
            self.suite.qualify_invalid_source()
        probe.assert_called_once_with("invalid-source", expect_success=False)
        self.assertEqual(
            (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
        )
        for changes in [
            {"exit_code": 0},
            {"artifact_sha256": "a" * 64},
            {"artifact_manifest": {"libcache_probe.rlib": "a" * 64}},
            {"artifact_manifest": {"libcache_probe.rmeta": "a" * 64}},
            {"stats": {"stats": {"cache_hits": {"counts": {"Rust": 1}}}}},
        ]:
            with (
                self.subTest(changes=changes),
                patch.object(self.suite, "probe", return_value=baseline | changes),
                self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
            ):
                self.suite.qualify_invalid_source()
        log.write_text("backend unavailable, not a compiler diagnostic")
        with (
            patch.object(self.suite, "probe", return_value=baseline),
            self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
        ):
            self.suite.qualify_invalid_source()


class ArtifactObserverTests(unittest.TestCase):
    def test_inventory_checks_cached_outputs_not_only_the_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            deps = target / "debug/deps"
            deps.mkdir(parents=True)
            for name, body in {
                "libcrate.rlib": b"archive",
                "libcrate.rmeta": b"metadata",
                "crate.d": b"dependencies",
            }.items():
                (deps / name).write_bytes(body)
            (deps / "noncacheable.so").write_bytes(b"not an eligible Rust output")
            expected = {
                "debug/deps/libcrate.rlib": hashlib.sha256(b"archive").hexdigest(),
                "debug/deps/libcrate.rmeta": hashlib.sha256(b"metadata").hexdigest(),
                "debug/deps/crate.d": hashlib.sha256(b"dependencies").hexdigest(),
            }
            self.assertEqual(artifact_manifest(target), expected)
            require_artifacts(expected, expected)
            (deps / "libcrate.rlib").write_bytes(b"wrong!!")
            with self.assertRaisesRegex(RuntimeError, "libcrate.rlib"):
                require_artifacts(artifact_manifest(target), expected)
            (deps / "libcrate.rmeta").unlink()
            with self.assertRaisesRegex(RuntimeError, "libcrate.rmeta"):
                require_artifacts(artifact_manifest(target), expected)

    def test_another_workers_output_cannot_supply_the_reference(self):
        reference = {"binary_sha256": "a" * 64, "artifact_manifest": {"crate.rlib": "b" * 64}}
        require_output(reference, reference)
        with self.assertRaisesRegex(RuntimeError, "executable"):
            require_output({**reference, "binary_sha256": "c" * 64}, reference)
        with self.assertRaisesRegex(RuntimeError, "crate.rlib"):
            require_output({**reference, "artifact_manifest": {"crate.rlib": "c" * 64}}, reference)


if __name__ == "__main__":
    unittest.main()
