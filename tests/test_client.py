"""Offline checks for worker isolation and independent client output controls."""

import hashlib
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.client import ClientSuite
from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_history import build_input_record
from kuna_tooling.client_lookup import run as lookup_run
from kuna_tooling.client_outage import BuildObservation, prepare_workload
from kuna_tooling.client_outage import require_output as require_outage_output
from kuna_tooling.client_records import BuildArtifacts
from kuna_tooling.client_reuse import prepare_workers, require_output
from kuna_tooling.compiler_probe import CompilerProbe, require_probe_output
from kuna_tooling.history_inputs import BuildInput, Revision
from kuna_tooling.measurement import process_usage, require_artifacts, store_snapshot
from kuna_tooling.ripgrep import RipgrepWorkload, artifact_manifest
from kuna_tooling.sccache import SccacheSession, client_processes


class OutageWorkloadTests(unittest.TestCase):
    def test_graph_contains_four_independent_eight_library_chains(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("kuna_tooling.client_outage.subprocess.run") as cargo:
                prepare_workload(root)
            cargo.assert_called_once_with(
                ["cargo", "generate-lockfile", "--offline"], cwd=root, check=True, timeout=30
            )
            self.assertEqual(len(list(root.glob("lane*/src/lib.rs"))), 32)
            for lane in range(4):
                self.assertEqual(
                    (root / f"lane{lane}_level0/src/lib.rs").read_text(),
                    "pub fn value() -> u32 { 1 }\n",
                )
                for level in range(1, 8):
                    previous = f"lane{lane}_level{level - 1}"
                    self.assertIn(
                        f"{previous}::value() + 1",
                        (root / f"lane{lane}_level{level}/src/lib.rs").read_text(),
                    )
                    self.assertIn(
                        f'{previous} = {{ path = "../{previous}" }}',
                        (root / f"lane{lane}_level{level}/Cargo.toml").read_text(),
                    )

    def test_output_control_rejects_executable_and_compiler_artifact_changes(self) -> None:
        reference: BuildObservation = {
            "settled_seconds": 1,
            "binary_sha256": "a" * 64,
            "artifact_manifest": {"debug/deps/crate.d": "b" * 64},
            "daemon_pid": None,
        }
        require_outage_output(reference, reference)
        changed = reference.copy()
        changed["binary_sha256"] = "c" * 64
        with self.assertRaisesRegex(RuntimeError, "uncached control"):
            require_outage_output(changed, reference)
        changed = reference.copy()
        changed["artifact_manifest"] = {}
        with self.assertRaisesRegex(RuntimeError, "crate.d"):
            require_outage_output(changed, reference)


class ClientWorkerTests(unittest.TestCase):
    def test_lookup_and_probe_run_without_loading_ripgrep_or_conformance(self) -> None:
        program = Path(__file__).resolve().parent / "fixtures/probe_import_isolation.py"
        result = subprocess.run(
            [sys.executable, str(program)],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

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

            with patch("kuna_tooling.sccache.Path.glob", return_value=environment_paths):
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
                patch(
                    "kuna_tooling.measurement.Path.read_text", side_effect=[stat_line, status_text]
                ),
                patch("kuna_tooling.measurement.os.sysconf", return_value=100),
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
                patch("kuna_tooling.client_fixture.unused_port", return_value=12345),
            ):
                suite = ClientFixture(
                    runtime_root, evidence, mode="direct", source_root=source_root
                )
                workload = RipgrepWorkload(suite)

            process_counters = {"cpu_seconds": 0, "reaped_children_cpu_seconds": 0}
            with (
                patch("kuna_tooling.client_command.process_usage", return_value=process_counters),
                patch(
                    "kuna_tooling.client_command.process_tree_memory",
                    return_value={"rss_bytes": 0, "process_count": 0},
                ),
                patch("kuna_tooling.client_command.subprocess.Popen") as popen,
            ):
                process = popen.return_value
                process.pid = 123
                process.returncode = 0
                process.wait.return_value = 0
                result = suite.session.command(
                    ["cargo", "build"],
                    "selected-root",
                    environment=suite.session.environment(workload.compiler_settings()),
                )

            self.assertEqual(result["exit_code"], 0)
            self.assertEqual(popen.call_args.kwargs["cwd"], source_root.resolve())
            self.assertEqual(
                popen.call_args.kwargs["env"]["CARGO_TARGET_DIR"], str(runtime_root / "target")
            )
            self.assertNotEqual(source_root, runtime_root)
            self.assertEqual(result["argv"], ["cargo", "build"])

    def test_worker_cleanup_stops_clients_before_removing_their_sockets(self) -> None:
        socket_present_at_close: list[bool] = []

        constructed_ports: list[int] = []
        constructed_sockets: list[Path] = []

        class CleanupSuite:
            def __init__(
                self,
                *_args: object,
                socket_path: Path,
                backend_port: int | None,
                **_kwargs: object,
            ) -> None:
                self.socket_path = socket_path
                self.backend_port = backend_port if backend_port is not None else 12345
                constructed_ports.append(self.backend_port)
                constructed_sockets.append(socket_path)

            def close(self) -> None:
                socket_present_at_close.append(self.socket_path.parent.is_dir())

        def clone(arguments: list[str], **_kwargs: object) -> None:
            Path(arguments[-1]).mkdir()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evidence = root / "evidence"
            evidence.mkdir()
            with (
                patch("kuna_tooling.client_reuse.ClientFixture", side_effect=CleanupSuite),
                patch("kuna_tooling.client_reuse.subprocess.run", side_effect=clone),
                self.assertRaisesRegex(RuntimeError, "fixture interruption"),
                ExitStack() as cleanup,
            ):
                prepare_workers(root / "fixture", evidence, cleanup)
                raise RuntimeError("fixture interruption")

        self.assertEqual(socket_present_at_close, [True, True])
        self.assertEqual(constructed_ports, [12345, 12345])
        self.assertEqual(len(set(constructed_sockets)), 2)


class CommandLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        commands = ClientCommands(self.root, self.root, mode="direct")
        with patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}):
            self.session = SccacheSession(self.root, commands)

        # Only Linux resource sampling is substituted. Processes, sessions, signals and
        # reaping are real on both native CI platforms.
        cleanup.enter_context(
            patch(
                "kuna_tooling.client_command.process_usage",
                return_value={"cpu_seconds": 0, "reaped_children_cpu_seconds": 0},
            )
        )

    def stop_process(self, pid: int) -> None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def require_stopped(self, pid: int) -> None:
        deadline = time.monotonic() + 5
        while True:
            observation = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.assertIn(observation.returncode, (0, 1))
            self.assertEqual(observation.stderr, "")
            state = observation.stdout.strip()
            # Only a direct child can be reaped here. An orphaned zombie is stopped,
            # but its new parent controls reaping.
            if not state or state.startswith("Z"):
                return
            if time.monotonic() >= deadline:
                self.fail(f"command-owned process {pid} is still running: {state}")
            time.sleep(0.01)

    def test_timeout_and_interruption_stop_the_command_tree_not_the_managed_daemon(self) -> None:
        daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(daemon.wait, timeout=5)
        self.addCleanup(daemon.kill)
        self.session.pid = daemon.pid

        program = Path(__file__).resolve().parent / "fixtures/command_tree.py"
        for index, interruption in enumerate(
            (None, RuntimeError("sampling failed"), KeyboardInterrupt())
        ):
            with self.subTest(interruption=type(interruption).__name__):
                pid_record = self.root / f"processes-{index}"
                pids: list[int] = []

                def observe(
                    _roots: list[int],
                    *,
                    pids: list[int] = pids,
                    pid_record: Path = pid_record,
                    interruption: BaseException | None = interruption,
                ) -> dict[str, int]:
                    if not pids:
                        deadline = time.monotonic() + 5
                        while not pid_record.exists() or not pid_record.read_text():
                            if time.monotonic() >= deadline:
                                self.fail("command probe did not start")
                            time.sleep(0.01)
                        pids.extend(map(int, pid_record.read_text().split()))
                        for pid in pids:
                            self.addCleanup(self.stop_process, pid)
                        self.assertEqual(os.getsid(pids[0]), pids[0])
                        self.assertNotEqual(os.getpgid(daemon.pid), pids[0])
                    if interruption is not None:
                        raise interruption
                    return {"rss_bytes": 0, "process_count": 0}

                with (
                    patch("kuna_tooling.client_command.process_tree_memory", side_effect=observe),
                    self.assertRaises(
                        type(interruption)
                        if interruption is not None
                        else subprocess.TimeoutExpired
                    ),
                ):
                    self.session.command(
                        [sys.executable, str(program), "parent", str(pid_record)],
                        f"interrupted-{index}",
                        timeout_seconds=1,
                    )

                self.assertEqual(len(pids), 2)
                for pid in pids:
                    self.require_stopped(pid)
                with self.assertRaises(ChildProcessError):
                    os.waitpid(pids[0], os.WNOHANG)
                self.assertIsNone(daemon.poll())
                self.assertEqual(self.session.pid, daemon.pid)

    def test_command_snapshots_external_pids_and_samples_the_separate_client_tree(self) -> None:
        self.session.commands.observed_pids = {"fixture_proxy": 101, "server": 202}
        self.session.pid = 303
        counters = {"cpu_seconds": 0, "reaped_children_cpu_seconds": 0}
        observed_roots: list[list[int]] = []

        def sample(roots: list[int]) -> dict[str, int]:
            observed_roots.append(roots)
            self.session.commands.observed_pids["server"] = 404
            return {"rss_bytes": 17, "process_count": 3}

        with (
            patch("kuna_tooling.client_command.process_usage", return_value=counters) as usage,
            patch("kuna_tooling.client_command.process_tree_memory", side_effect=sample),
            patch("kuna_tooling.client_command.subprocess.Popen") as popen,
        ):
            process = popen.return_value
            process.pid, process.returncode = 123, 0
            process.wait.return_value = 0
            result = self.session.command(["compiler"], "attributed")

        self.assertEqual([call.args[0] for call in usage.call_args_list], [101, 202, 303] * 2)
        self.assertEqual(observed_roots, [[123, 303]])
        self.assertEqual(set(result["processes"]), {"fixture_proxy", "server", "sccache"})
        self.assertEqual(result["client_tree"]["sampled_peak_rss_bytes"], 17)
        self.assertEqual(result["client_tree"]["peak_process_count"], 3)
        self.assertEqual(result["client_tree"]["samples"], 1)

    def test_healthy_command_finishes_in_its_own_session(self) -> None:
        with patch(
            "kuna_tooling.client_command.process_tree_memory",
            return_value={"rss_bytes": 0, "process_count": 0},
        ):
            result = self.session.command(
                [sys.executable, "-c", "import os; print(os.getpid(), os.getsid(0))"], "healthy"
            )
        pid, session = map(int, (self.root / "healthy.log").read_text().split())
        self.assertEqual(pid, session)
        self.assertEqual(result["exit_code"], 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


class ClientProcedureTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        evidence = self.root / "evidence"
        evidence.mkdir()

        # Mock failures can print command environments. Keep credentials out while exercising
        # inherited Cargo settings that each operation must override without changing the baseline.
        cleanup.enter_context(
            patch.dict(os.environ, {"CARGO_TARGET_DIR": "/fixture/inherited-target"}, clear=True)
        )
        with (
            patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}),
            patch("kuna_tooling.client_fixture.unused_port", return_value=12345),
        ):
            self.suite = ClientFixture(self.root, evidence, mode="direct")
        self.workload = RipgrepWorkload(self.suite)
        self.probe = CompilerProbe(self.suite)
        self.session = self.suite.session

    def test_repair_waits_for_physical_retirement_not_just_client_failure(self) -> None:
        private_upload = self.root / ".upload-interrupted"
        private_upload.write_bytes(b"partial compiler archive")
        self.suite.daemon = Mock(root=self.root)
        conformance = ClientSuite(self.suite)

        def retire(_seconds: float) -> None:
            self.assertTrue(private_upload.is_file())
            private_upload.unlink()

        with patch("kuna_tooling.client.time.sleep", side_effect=retire) as wait:
            conformance.wait_for_interrupted_upload()
        wait.assert_called_once_with(0.01)
        self.assertFalse(private_upload.exists())

        private_upload.write_bytes(b"still owned")
        with (
            patch("kuna_tooling.client.time.monotonic", side_effect=[10, 12]),
            self.assertRaisesRegex(RuntimeError, "did not retire before repair"),
        ):
            conformance.wait_for_interrupted_upload()
        self.assertEqual(private_upload.read_bytes(), b"still owned")

    def test_renamed_client_is_rejected_before_starting_a_daemon(self) -> None:
        with (
            patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache-candidate"}),
            self.assertRaisesRegex(ValueError, "compiler-wrapper mode"),
        ):
            ClientFixture(self.root, self.suite.evidence)

    def test_conflicting_proxy_destination_is_rejected_before_session_acquisition(self) -> None:
        proxy = Mock(backend_port=12345)
        with (
            patch("kuna_tooling.client_fixture.SccacheSession") as session,
            self.assertRaisesRegex(ValueError, "backend destination differ"),
        ):
            ClientFixture(self.root, self.suite.evidence, proxy=proxy, backend_port=54321)
        session.assert_not_called()
        proxy.server_close.assert_not_called()

    def test_session_configuration_is_fixed_before_start_and_survives_returned_copy_mutation(
        self,
    ) -> None:
        socket_path = self.root / "selected-socket"
        with patch.dict("os.environ", {"SCCACHE_BINARY": "/fixture/sccache"}):
            session = SccacheSession(
                self.root,
                self.suite.commands,
                socket_path=socket_path,
                skip_cache_check=True,
                read_timeout_seconds=1,
            )
        snapshot = session.environment()
        snapshot["SCCACHE_SERVER_UDS"] = "/different/socket"
        snapshot["RUSTFLAGS"] = "leaked"
        self.assertEqual(session.environment()["SCCACHE_SERVER_UDS"], str(socket_path))
        self.assertEqual(session.environment()["SCCACHE_SKIP_CACHE_CHECK"], "1")
        self.assertEqual(session.environment()["SCCACHE_CACHE_READ_TIMEOUT_SECS"], "1")
        self.assertNotIn("SCCACHE_CACHE_READ_TIMEOUT_SECS", self.session.environment())
        # Failed assertions must not print inherited credentials with the whole environment.
        self.assertFalse("RUSTFLAGS" in session.environment())

        with (
            patch.object(session, "command") as command,
            patch("kuna_tooling.sccache.client_processes", side_effect=[[321], []]) as processes,
        ):
            environment = session.start(
                "variant", "http://127.0.0.1:12345", overrides={"RUSTFLAGS": "--cfg=selected"}
            )
            self.assertEqual(environment["SCCACHE_SERVER_UDS"], str(socket_path))
            self.assertEqual(environment["RUSTFLAGS"], "--cfg=selected")
            environment["SCCACHE_SERVER_UDS"] = "/different/socket"
            session.stop("cleanup")

        self.assertEqual(
            [call.args for call in processes.call_args_list], [(str(socket_path),)] * 2
        )
        self.assertEqual(
            command.call_args_list[-1].args, (["/fixture/sccache", "--stop-server"], "cleanup-stop")
        )
        self.assertFalse("RUSTFLAGS" in session.environment())
        self.assertFalse(session.is_active)

    def test_read_only_credentials_and_private_tls_trust_are_owned_session_configuration(
        self,
    ) -> None:
        certificate = self.root / "fixture-ca.pem"
        with patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}):
            session = SccacheSession(
                self.root,
                self.suite.commands,
                webdav_credentials=("reader", "synthetic-password"),
                webdav_read_only=True,
                tls_ca=certificate,
            )
        environment = session.environment()
        self.assertEqual(environment["SCCACHE_WEBDAV_RW_MODE"], "READ_ONLY")
        self.assertEqual(environment["SCCACHE_WEBDAV_USERNAME"], "reader")
        self.assertTrue(environment["SCCACHE_WEBDAV_PASSWORD"] == "synthetic-password")
        self.assertEqual(environment["SSL_CERT_FILE"], str(certificate.resolve()))
        self.assertNotIn("SCCACHE_WEBDAV_RW_MODE", self.session.environment())

    def test_read_timeout_rejects_nonpositive_or_boolean_values(self) -> None:
        for value in (0, -1, True):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "positive integer"),
            ):
                SccacheSession(self.root, self.suite.commands, read_timeout_seconds=value)

    def test_operation_overrides_cannot_change_owned_client_configuration(self) -> None:
        for name in (
            "SCCACHE_SERVER_UDS",
            "SCCACHE_CONF",
            "SCCACHE_WEBDAV_ENDPOINT",
            "SCCACHE_CACHE_READ_TIMEOUT_SECS",
        ):
            with (
                self.subTest(name=name),
                patch.object(self.session, "command") as command,
                self.assertRaisesRegex(ValueError, "session construction"),
            ):
                self.session.start("invalid", "http://127.0.0.1:12345", overrides={name: "wrong"})
            command.assert_not_called()
            self.assertFalse(self.session.is_active)

    def test_build_settings_are_explicit_and_do_not_leak_into_the_next_build_or_probe(self) -> None:
        with (
            patch.object(
                self.session,
                "command",
                return_value={"seconds": 1, "command_children_cpu_seconds": 0, "processes": {}},
            ) as command,
            patch.object(self.workload, "verify_binary", return_value="a" * 64),
            patch.object(self.suite, "save_result"),
        ):
            self.workload.build("variant", cached=False, rustflags="--cfg=selected")
            self.workload.build("baseline", cached=False)
        environments = [call.kwargs["environment"] for call in command.call_args_list]
        self.assertEqual(environments[0]["RUSTFLAGS"], "--cfg=selected")
        self.assertFalse("RUSTFLAGS" in environments[1])
        for environment in environments:
            self.assertEqual(environment["CARGO_TARGET_DIR"], str(self.root / "target"))
            self.assertEqual(environment["CARGO_INCREMENTAL"], "0")
        self.assertFalse("RUSTFLAGS" in self.session.environment(self.probe.compiler_settings()))
        self.assertEqual(
            self.session.environment().get("CARGO_TARGET_DIR"), os.environ.get("CARGO_TARGET_DIR")
        )

    def test_failed_build_conformance_retains_its_observed_statistics(self) -> None:
        statistics: dict[str, object] = {
            "stats": {"cache_hits": {"counts": {}}, "cache_write_errors": 7}
        }
        with (
            patch.object(self.suite, "start_cache", return_value={}),
            patch.object(
                self.session,
                "command",
                return_value={"seconds": 1, "command_children_cpu_seconds": 0, "processes": {}},
            ),
            patch.object(self.workload, "verify_binary", return_value="b" * 64),
            patch.object(self.session, "stats", return_value=statistics),
            patch.object(self.session, "stop"),
            patch("builtins.print"),
            self.assertRaisesRegex(RuntimeError, "client conformance failed"),
        ):
            self.workload.build("failed-conformance")
        retained = json.loads((self.suite.evidence / "results.json").read_text())
        self.assertEqual(retained[0]["name"], "failed-conformance")
        self.assertEqual(retained[0]["stats"], statistics)

    def test_session_start_uses_its_endpoint_and_observes_its_socket(self) -> None:
        with (
            patch.object(self.session, "command") as command,
            patch("kuna_tooling.sccache.client_processes", return_value=[321]) as processes,
        ):
            environment = self.session.start("populate", "http://127.0.0.1:12345")

        self.assertEqual(environment["SCCACHE_WEBDAV_ENDPOINT"], "http://127.0.0.1:12345")
        self.assertEqual(environment["SCCACHE_WEBDAV_KEY_PREFIX"], "rust-ci/v1")
        command.assert_called_once_with(
            ["/fixture/sccache", "--start-server"], "populate-start", environment=environment
        )
        processes.assert_called_once_with(self.session.environment()["SCCACHE_SERVER_UDS"])
        self.assertEqual(self.session.pid, 321)
        self.assertTrue(self.session.is_active)
        self.assertFalse("SCCACHE_WEBDAV_ENDPOINT" in self.session.environment())

    def test_local_session_has_no_remote_backend_and_keeps_its_own_disk_cache(self) -> None:
        with (
            patch.object(self.session, "command") as command,
            patch("kuna_tooling.sccache.client_processes", return_value=[321]),
        ):
            environment = self.session.start("local", None)

        self.assertFalse("SCCACHE_WEBDAV_ENDPOINT" in environment)
        self.assertFalse("SCCACHE_WEBDAV_KEY_PREFIX" in environment)
        self.assertEqual(environment["SCCACHE_DIR"], str(self.root / "disk-cache"))
        command.assert_called_once_with(
            ["/fixture/sccache", "--start-server"], "local-start", environment=environment
        )
        self.assertTrue(self.session.is_active)

    def test_failed_command_assertion_does_not_capture_inherited_credentials(self) -> None:
        original_start = SccacheSession.start

        def duplicate_start(
            session: SccacheSession,
            phase: str,
            endpoint: str,
            *,
            overrides: Mapping[str, str] | None = None,
        ) -> dict[str, str]:
            environment = original_start(session, phase, endpoint, overrides=overrides)
            session.command(
                [session.binary, "--start-server"], phase + "-duplicate", environment=environment
            )
            return environment

        # Exercise the real assertion's failure rendering with a fake secret only. The nested
        # fixture must exclude it before command arguments can reach mock diagnostics.
        with (
            patch.dict(os.environ, {"KUNA_TEST_SECRET": "synthetic-sensitive-value"}, clear=True),
            patch.object(SccacheSession, "start", duplicate_start),
        ):
            result = unittest.TestResult()
            ClientProcedureTests(
                "test_session_start_uses_its_endpoint_and_observes_its_socket"
            ).run(result)

        self.assertEqual(len(result.failures), 1)
        self.assertEqual(result.errors, [])
        diagnostics = result.failures[0][1]
        self.assertIn("SCCACHE_SERVER_UDS", diagnostics)
        self.assertIn("CARGO_TARGET_DIR", diagnostics)
        self.assertNotIn("KUNA_TEST_SECRET", diagnostics)
        self.assertNotIn("synthetic-sensitive-value", diagnostics)

    def test_unobservable_started_session_still_requires_cleanup(self) -> None:
        with (
            patch.object(self.session, "command"),
            patch("kuna_tooling.sccache.client_processes", return_value=[]),
            self.assertRaisesRegex(RuntimeError, "cannot observe"),
        ):
            self.session.start("populate", "http://127.0.0.1:12345")

        self.assertTrue(self.session.is_active)
        self.assertIsNone(self.session.pid)
        with (
            patch.object(self.session, "command") as command,
            patch("kuna_tooling.sccache.client_processes", return_value=[]),
        ):
            self.session.stop("cleanup")
        command.assert_called_once_with(
            ["/fixture/sccache", "--stop-server"], "cleanup-stop", timeout_seconds=60
        )
        self.assertFalse(self.session.is_active)

    def test_failed_stop_keeps_session_ownership_and_still_closes_the_fixture(self) -> None:
        self.session.is_active = True
        self.session.pid = 321
        with (
            patch.object(self.session, "command", side_effect=RuntimeError("stop failed")),
            patch.object(self.suite, "stop_backend") as stop_backend,
            self.assertRaisesRegex(RuntimeError, "stop failed"),
        ):
            self.suite.close()

        stop_backend.assert_called_once_with()
        self.assertTrue(self.session.is_active)
        self.assertEqual(self.session.pid, 321)

    def test_client_cleanup_waits_for_the_fixture_owned_process_to_retire(self) -> None:
        self.session.is_active = True
        self.session.pid = 123
        with (
            patch.object(self.session, "command") as command,
            patch("kuna_tooling.sccache.client_processes", side_effect=[[123], []]) as processes,
            patch("kuna_tooling.sccache.time.sleep") as sleep,
        ):
            self.session.stop("cleanup")

        command.assert_called_once_with(
            [self.session.binary, "--stop-server"], "cleanup-stop", timeout_seconds=60
        )
        self.assertTrue(
            all(
                call.args == (self.session.environment()["SCCACHE_SERVER_UDS"],)
                for call in processes.call_args_list
            )
        )
        sleep.assert_called_once_with(0.01)
        self.assertFalse(self.session.is_active)
        self.assertIsNone(self.session.pid)

    def test_client_cleanup_timeout_does_not_claim_process_retirement(self) -> None:
        self.session.is_active = True
        self.session.pid = 123
        with (
            patch.object(self.session, "command"),
            patch("kuna_tooling.sccache.client_processes", return_value=[123]),
            patch("kuna_tooling.sccache.time.monotonic", side_effect=[10, 71]),
            self.assertRaisesRegex(RuntimeError, "did not retire"),
        ):
            self.session.stop("cleanup")

        self.assertTrue(self.session.is_active)
        self.assertEqual(self.session.pid, 123)

    def test_exited_process_has_unavailable_final_usage_not_zero_measurements(self) -> None:
        process_counters = {"cpu_seconds": 1, "reaped_children_cpu_seconds": 0}
        self.session.pid = 321
        for process_exit_error in (FileNotFoundError(), ProcessLookupError()):
            with (
                self.subTest(error=type(process_exit_error).__name__),
                patch(
                    "kuna_tooling.client_command.process_usage",
                    side_effect=[
                        process_counters,
                        process_counters,
                        process_counters,
                        process_exit_error,
                    ],
                ),
                patch(
                    "kuna_tooling.client_command.process_tree_memory",
                    return_value={"rss_bytes": 0, "process_count": 0},
                ),
                patch("kuna_tooling.client_command.subprocess.Popen") as popen,
            ):
                process = popen.return_value
                process.pid, process.returncode = 123, 0
                process.wait.return_value = 0
                result = self.session.command(["sccache", "--stop-server"], "stop")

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
                    self.session,
                    "command",
                    return_value={"seconds": 1, "command_children_cpu_seconds": 0, "processes": {}},
                ),
                patch.object(
                    self.workload, "verify_binary", return_value="a" * 64
                ) as verify_binary,
                patch(
                    "kuna_tooling.ripgrep.artifact_manifest", return_value={"crate.rlib": "b" * 64}
                ) as artifact_inventory,
            ):
                result = self.workload.build(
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
            patch.object(self.session, "command", side_effect=compile_probe),
            patch.object(self.suite, "start_cache") as start_cache,
        ):
            reference = self.probe.reference()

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

        with patch.object(self.probe, "run", return_value=compiler_failure_result) as probe:
            self.probe.qualify_invalid_source()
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
                    self.probe, "run", return_value=compiler_failure_result | result_changes
                ),
                self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
            ):
                self.probe.qualify_invalid_source()

        compiler_log.write_text("backend unavailable, not a compiler diagnostic")
        with (
            patch.object(self.probe, "run", return_value=compiler_failure_result),
            self.assertRaisesRegex(RuntimeError, "independent compiler failure"),
        ):
            self.probe.qualify_invalid_source()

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

        with patch("kuna_tooling.sccache.subprocess.run", return_value=stats_command):
            observed_snapshot = self.session.stats("valid", {})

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
                patch("kuna_tooling.sccache.subprocess.run", return_value=stats_command),
                self.assertRaisesRegex(RuntimeError, "invalid sccache statistics"),
            ):
                self.session.stats("invalid", {})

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
                patch("kuna_tooling.sccache.subprocess.run", side_effect=responses) as poll,
                patch("kuna_tooling.sccache.time.sleep") as wait,
            ):
                observed_snapshot = self.session.stats(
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
                patch("kuna_tooling.sccache.subprocess.run", return_value=completed),
                self.assertRaisesRegex(RuntimeError, "invalid sccache statistics"),
            ):
                self.session.stats("invalid", {})


class LookupDiagnosticTests(unittest.TestCase):
    def test_watchdog_assistance_fails_even_when_probe_artifacts_match(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "sccache"
            binary.write_bytes(b"client identity")
            proxy = Mock(stall_release=threading.Event())
            fixture = Mock(work=root)
            fixture.session.binary = str(binary)
            fixture.cache_environment.return_value = {}
            probe = Mock()
            reference: dict[str, object] = {
                "artifact_sha256": "a" * 64,
                "artifact_manifest": {"libcache_probe.rlib": "a" * 64},
                "seconds": 1.0,
            }

            def prepare_reference() -> dict[str, object]:
                (root / "probe.rs").write_text("pub fn cached_value() -> u32 { 42 }\n")
                return reference

            def compile_probe(name: str) -> dict[str, object]:
                if name == "stalled-lookup":
                    self.assertTrue(proxy.stall_release.wait(5))
                return reference

            probe.reference.side_effect = prepare_reference
            probe.run.side_effect = compile_probe
            with (
                patch("kuna_tooling.client_lookup.unused_port", return_value=12345),
                patch("kuna_tooling.client_lookup.LookupProxy", return_value=proxy),
                patch("kuna_tooling.client_lookup.ClientFixture", return_value=fixture),
                patch("kuna_tooling.client_lookup.CompilerProbe", return_value=probe),
                patch("kuna_tooling.client_lookup.subprocess.check_output", return_value="tool"),
                patch("kuna_tooling.client_lookup.STALL_WATCHDOG_SECONDS", 0.01),
                self.assertRaisesRegex(RuntimeError, "watchdog assistance"),
            ):
                lookup_run(root)

            self.assertTrue((root / "watchdog-release.json").is_file())
            self.assertFalse((root / "observations-completed.json").exists())
            fixture.close.assert_called_once_with()
            proxy.server_close.assert_called_once_with()

    def test_fixture_construction_failure_closes_the_investigation_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            proxy = Mock()
            with (
                patch("kuna_tooling.client_lookup.unused_port", return_value=12345),
                patch("kuna_tooling.client_lookup.LookupProxy", return_value=proxy),
                patch(
                    "kuna_tooling.client_lookup.ClientFixture",
                    side_effect=RuntimeError("fixture construction failed"),
                ),
                self.assertRaisesRegex(RuntimeError, "fixture construction failed"),
            ):
                lookup_run(Path(directory))
            proxy.server_close.assert_called_once_with()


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
