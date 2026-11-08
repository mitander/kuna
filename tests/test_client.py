"""Exercise live qualification entry points, independent outputs and owned lifetimes."""

import hashlib
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock, patch

from kuna_tooling.client import ClientSuite, main, prepare_workers
from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.compiler_probe import CompilerProbe
from kuna_tooling.measurement import process_usage, store_snapshot
from kuna_tooling.protected_client import run as protected_run
from kuna_tooling.ripgrep import RipgrepWorkload, artifact_manifest
from kuna_tooling.sccache import SccacheSession, client_processes
from test_client_evidence import build, startup_trace


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}, clear=True)
        )
        self.fixture = ClientFixture(self.root, self.root, mode="direct", backend_port=12345)
        self.addCleanup(self.fixture.close)
        self.session = self.fixture.session

    def test_probe_import_and_uncached_compilation_do_not_load_workloads(self) -> None:
        result = subprocess.run(
            [sys.executable, str(Path(__file__).parent / "fixtures/probe_import_isolation.py")],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parent)},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_writer_entry_rejects_empty_wrong_or_missing_builds(self) -> None:
        for defect in (None, "empty", "wrong", "missing"):
            with self.subTest(defect=defect):
                self.fixture.results.clear()
                suite = ClientSuite(self.fixture)

                def observe(
                    name: str, *, defect: str | None = defect, **_options: object
                ) -> dict[str, object]:
                    record = build(name, hits=33 if name in ("warm", "crash-restart") else 0)
                    if defect == "empty":
                        record["artifact_manifest"] = {}
                    if defect == "wrong" and name == "warm":
                        record["binary_sha256"] = "b" * 64
                    if defect != "missing" or name != "crash-restart":
                        self.fixture.results.append(record)
                    return record

                with (
                    patch.object(suite.workload, "build", side_effect=observe),
                    patch.object(suite, "capture"),
                    patch.object(self.fixture, "start_backend"),
                    patch.object(self.fixture, "stop_backend"),
                ):
                    if defect is None:
                        suite.run()
                    else:
                        with self.assertRaises(ValueError):
                            suite.run()
                self.assertFalse((self.root / "client-completed.json").exists())

    def test_main_requires_actual_startup_traffic_and_retirement_before_completion(self) -> None:
        # Only the startup observer is under test here. Other independent observers
        # have their own entry-point and fact controls, without a full report replica.
        for defect in (None, "absent-traffic", "retirement"):
            with self.subTest(defect=defect):
                evidence = self.root / str(defect)
                evidence.mkdir()
                workers = [
                    Mock(work=self.root, evidence=evidence, source_root=self.root) for _ in range(2)
                ]
                (self.root / "Cargo.lock").write_bytes(b"fixture lock")
                (evidence / "invalid-source.log").write_bytes(b"E0425")
                for worker in workers:
                    worker.results = []
                    worker.proxy.records = [] if defect == "absent-traffic" else startup_trace()
                    worker.session.environment.return_value = {
                        "CARGO_TARGET_DIR": "target",
                        "SCCACHE_SERVER_UDS": "socket",
                        "SCCACHE_CONF": "config",
                    }
                    worker.session.binary = "/fixture/sccache"

                def prepare(
                    _source: Path,
                    _evidence: Path,
                    cleanup: ExitStack,
                    *,
                    workers: list[Mock] = workers,
                    evidence: Path = evidence,
                    defect: str | None = defect,
                ) -> list[Mock]:
                    for worker in workers:

                        def retire(worker: Mock = worker) -> None:
                            self.assertFalse((evidence / "client-completed.json").exists())
                            worker.close()
                            if defect == "retirement":
                                raise RuntimeError("client did not retire")

                        cleanup.callback(retire)
                    return workers

                with (
                    patch("kuna_tooling.client.prepare_workers", side_effect=prepare),
                    patch("kuna_tooling.client.verify_workers"),
                    patch("kuna_tooling.client.subprocess.check_output", return_value="fixture"),
                    patch("kuna_tooling.client.measurement_identity", return_value={}),
                    patch("kuna_tooling.client.Path.read_bytes", return_value=b"fixture"),
                    patch("kuna_tooling.client.ClientSuite"),
                    patch("kuna_tooling.client.RipgrepWorkload"),
                    patch("kuna_tooling.client.verify_worker"),
                    patch("kuna_tooling.client.verify_faults"),
                    patch("kuna_tooling.client.simultaneous_probes"),
                    patch.dict(os.environ, {"KUNA_ARTIFACT_DIR": str(evidence)}),
                    patch.object(sys, "argv", ["client"]),
                ):
                    if defect is None:
                        main()
                        self.assertTrue((evidence / "client-completed.json").exists())
                    else:
                        with self.assertRaises((ValueError, RuntimeError)):
                            main()
                        self.assertFalse((evidence / "client-completed.json").exists())
                for worker in workers:
                    worker.close.assert_called_once()

    def test_protected_entry_checks_reader_output_and_stored_byte_nonmutation(self) -> None:
        for defect in (None, "wrong-reader", "store-mutation", "missing-reader"):
            with self.subTest(defect=defect):
                evidence = self.root / str(defect)
                evidence.mkdir()
                writer, reader = Mock(), Mock()
                reader.results = []
                writer.daemon.root = self.root
                proxy = Mock()
                proxy.ca_certificate = self.root / "ca.pem"
                proxy.executable = self.root / "nginx"
                proxy.passwords = {"writer": "synthetic-writer", "reader": "synthetic-reader"}
                proxy.sensitive_values.return_value = []
                response = proxy.connection.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = b"{}"

                def observe(
                    name: str,
                    *,
                    defect: str | None = defect,
                    reader: Mock = reader,
                    **_options: object,
                ) -> dict[str, object]:
                    record = build(
                        name,
                        hits=33 if name == "reader-warm" else 0,
                        errors=33 if name == "reader-miss" else 0,
                    )
                    if defect == "wrong-reader" and name == "reader-warm":
                        record["binary_sha256"] = "b" * 64
                    if defect != "missing-reader" or name != "reader-miss":
                        reader.results.append(record)
                    return record

                with (
                    patch("kuna_tooling.protected_client.ProtectedNginx", return_value=proxy),
                    patch(
                        "kuna_tooling.protected_client.ClientFixture", side_effect=[writer, reader]
                    ),
                    patch("kuna_tooling.protected_client.ClientSuite") as suite,
                    patch("kuna_tooling.protected_client.RipgrepWorkload") as workload,
                    patch("kuna_tooling.protected_client.measurement_identity", return_value={}),
                    patch("kuna_tooling.protected_client.Path.read_bytes", return_value=b"fixture"),
                    patch(
                        "kuna_tooling.protected_client.store_snapshot",
                        side_effect=[{}, {"changed": True} if defect == "store-mutation" else {}],
                    ),
                    patch.dict(os.environ, {"NGINX_BINARY": "/fixture/nginx"}),
                ):
                    suite.return_value.run.return_value = build("uncached-clean")
                    workload.return_value.build.side_effect = observe
                    if defect is None:
                        protected_run(evidence)
                        self.assertTrue((evidence / "completed.json").exists())
                    else:
                        with self.assertRaises((ValueError, RuntimeError)):
                            protected_run(evidence)
                        self.assertFalse((evidence / "completed.json").exists())
                reader.close.assert_called_once()
                writer.close.assert_called_once()
                proxy.stop.assert_called_once()

    def test_faults_follow_startup_and_observe_invisibility_and_cleanup_before_repair(self) -> None:
        suite = ClientSuite(self.fixture)
        proxy = Mock(records=[{"fault": "interrupted_upstream_put", "path": "/incomplete"}])
        proxy.should_interrupt_next_put = False
        self.fixture.proxy = proxy
        self.fixture.daemon = Mock()
        self.fixture.daemon.request.return_value = (404, b"")
        events: list[str] = []
        suite.probe = Mock()
        suite.probe.compiler_settings.return_value = {}

        def start(phase: str, **_options: object) -> dict[str, str]:
            self.assertFalse(proxy.should_interrupt_next_put)
            events.append("start-" + phase)
            return {"started": phase}

        def compile_probe(name: str, **options: object) -> None:
            events.append(name)
            self.assertEqual(proxy.should_interrupt_next_put, name == "interrupted")
            if name in ("interrupted", "unavailable-runtime"):
                self.assertEqual(options, {"environment": {"started": name}})

        def capture(_name: str) -> None:
            events.append("invisibility-captured")

        suite.probe.run.side_effect = compile_probe
        suite.probe.invalid_source.side_effect = lambda: events.append("invalid-source")
        with (
            patch.object(self.fixture, "start_cache", side_effect=start),
            patch.object(
                self.fixture, "stop_backend", side_effect=lambda: events.append("backend-stopped")
            ),
            patch.object(self.session, "command", return_value={"exit_code": 1}),
            patch.object(self.fixture, "save_result"),
            patch.object(suite, "capture", side_effect=capture),
            patch.object(
                suite,
                "wait_for_interrupted_upload",
                side_effect=lambda: events.append("physically-retired"),
            ),
        ):
            suite.faults()
        self.assertEqual(
            events,
            [
                "start-interrupted",
                "interrupted",
                "invisibility-captured",
                "physically-retired",
                "repaired",
                "probe-warm",
                "invalid-source",
                "start-unavailable-runtime",
                "backend-stopped",
                "unavailable-runtime",
            ],
        )
        self.fixture.daemon.request.assert_called_once_with("GET", "/incomplete")

    def test_repair_observes_physical_retirement_before_proceeding(self) -> None:
        private = self.root / ".upload-interrupted"
        private.write_bytes(b"private bytes")
        self.fixture.daemon = Mock(root=self.root)
        suite = ClientSuite(self.fixture)

        def retire(_delay: float) -> None:
            private.unlink()

        with patch("kuna_tooling.client.time.sleep", side_effect=retire):
            suite.wait_for_interrupted_upload()
        self.assertFalse(private.exists())
        private.write_bytes(b"still owned")
        with (
            patch("kuna_tooling.client.time.monotonic", side_effect=[10, 12]),
            self.assertRaisesRegex(RuntimeError, "before repair"),
        ):
            suite.wait_for_interrupted_upload()
        self.assertEqual(private.read_bytes(), b"still owned")

    def test_workers_close_before_socket_directories_are_removed(self) -> None:
        evidence = self.root / "evidence"
        evidence.mkdir()
        closed: list[Path] = []
        ports: list[int] = []

        def construct(
            *_args: object, socket_path: Path, backend_port: int | None, **_kwargs: object
        ) -> Mock:
            self.assertTrue(socket_path.parent.is_dir())
            ports.append(12345 if backend_port is None else backend_port)
            worker = Mock(backend_port=12345)

            def close() -> None:
                self.assertTrue(socket_path.parent.is_dir())
                closed.append(socket_path)

            worker.close.side_effect = close
            return worker

        def clone(argv: list[str], **_options: object) -> None:
            Path(argv[-1]).mkdir()

        with (
            patch("kuna_tooling.client.ClientFixture", side_effect=construct),
            patch("kuna_tooling.client.subprocess.run", side_effect=clone),
            ExitStack() as cleanup,
        ):
            prepare_workers(self.root / "fixture", evidence, cleanup)
        self.assertEqual(ports, [12345, 12345])
        self.assertEqual(len(set(closed)), 2)
        self.assertTrue(all(not path.parent.exists() for path in closed))

    def test_session_configuration_is_owned_and_operation_overrides_do_not_leak(self) -> None:
        session = SccacheSession(
            self.root,
            self.fixture.commands,
            socket_path=self.root / "owned.sock",
            webdav_credentials=("reader", "synthetic"),
            webdav_read_only=True,
            tls_ca=self.root / "ca.pem",
        )
        environment = session.environment({"RUSTFLAGS": "--cfg=selected"})
        self.assertEqual(environment["SCCACHE_WEBDAV_RW_MODE"], "READ_ONLY")
        self.assertEqual(environment["SSL_CERT_FILE"], str((self.root / "ca.pem").resolve()))
        environment["SCCACHE_SERVER_UDS"] = "changed"
        self.assertEqual(session.environment()["SCCACHE_SERVER_UDS"], str(self.root / "owned.sock"))
        self.assertNotIn("RUSTFLAGS", session.environment())
        for key in (
            "SCCACHE_SERVER_UDS",
            "SCCACHE_CONF",
            "SCCACHE_WEBDAV_ENDPOINT",
            "SCCACHE_WEBDAV_RW_MODE",
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                session.start("invalid", "http://127.0.0.1", overrides={key: "wrong"})
        for mode, port in (("trace", None), ("direct", 12345)):
            with (
                self.subTest(mode=mode),
                patch("kuna_tooling.client_fixture.SccacheSession") as start,
                self.assertRaises(ValueError),
            ):
                ClientFixture(
                    self.root,
                    self.root,
                    mode=mode,
                    backend_port=port,
                    backend_socket=self.root / "backend.sock",
                )
            start.assert_not_called()
        with (
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/renamed"}),
            self.assertRaises(ValueError),
        ):
            ClientFixture(self.root, self.root)

    def test_client_process_identity_requires_exact_socket_marker(self) -> None:
        paths: list[Path] = []
        for pid, value in (
            (101, b"SCCACHE_SERVER_UDS=/owned.sock\0"),
            (102, b"SCCACHE_SERVER_UDS=/owned.sock-extra\0"),
            (103, b"OTHER=SCCACHE_SERVER_UDS=/owned.sock\0"),
        ):
            path = self.root / str(pid) / "environ"
            path.parent.mkdir()
            path.write_bytes(value)
            paths.append(path)
        with patch("kuna_tooling.sccache.Path.glob", return_value=paths):
            self.assertEqual(client_processes("/owned.sock"), [101])

    def test_unobservable_start_still_owns_cleanup_and_stop_waits_for_retirement(self) -> None:
        with (
            patch.object(self.session, "command"),
            patch("kuna_tooling.sccache.client_processes", return_value=[]),
            self.assertRaises(RuntimeError),
        ):
            self.session.start("start", "http://127.0.0.1:12345")
        self.assertTrue(self.session.is_active)
        with (
            patch.object(self.session, "command"),
            patch("kuna_tooling.sccache.client_processes", side_effect=[[123], []]),
            patch("kuna_tooling.sccache.time.sleep") as wait,
        ):
            self.session.stop("cleanup")
        wait.assert_called_once_with(0.01)
        self.assertFalse(self.session.is_active)
        self.session.is_active = True
        self.session.pid = 123
        with (
            patch.object(self.session, "command"),
            patch("kuna_tooling.sccache.client_processes", return_value=[123]),
            patch("kuna_tooling.sccache.time.monotonic", side_effect=[10, 71]),
            self.assertRaises(RuntimeError),
        ):
            self.session.stop("cleanup")
        self.assertTrue(self.session.is_active)
        self.assertEqual(self.session.pid, 123)
        with (
            patch.object(self.session, "command", side_effect=RuntimeError("stop failed")),
            patch.object(self.fixture, "stop_backend") as stop,
            self.assertRaises(RuntimeError),
        ):
            self.fixture.close()
        stop.assert_called_once()
        self.session.is_active = False

    def test_statistics_validate_external_fields_and_wait_for_successful_writes(self) -> None:
        statistics = {
            "cache_hits": {"counts": {"Rust": 0}},
            "cache_misses": {"counts": {"Rust": 1}},
            "cache_writes": 0,
            "cache_write_errors": 0,
            "compile_fails": 1,
            "non_cacheable_compilations": 0,
            "requests_not_cacheable": 0,
            "not_cached": {},
        }
        snapshots = [
            {"stats": statistics, "external": [7]},
            {"stats": {**statistics, "cache_writes": 1}, "external": [7]},
        ]
        for successful in (False, True):
            responses = [
                subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
                for snapshot in snapshots
            ]
            with (
                patch("kuna_tooling.sccache.subprocess.run", side_effect=responses) as poll,
                patch("kuna_tooling.sccache.time.sleep"),
            ):
                self.assertEqual(
                    self.session.stats("settlement", {}, successful_compilation=successful),
                    snapshots[1 if successful else 0],
                )
                self.assertEqual(poll.call_count, 2 if successful else 1)
        for invalid in (True, -1, "0", None, 0.5, 2**63):
            snapshot = {"stats": {**statistics, "cache_writes": invalid}}
            response = subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
            with (
                self.subTest(invalid=invalid),
                patch("kuna_tooling.sccache.subprocess.run", return_value=response),
                self.assertRaises(RuntimeError),
            ):
                self.session.stats("invalid", {})
        malformed: list[object] = [
            None,
            [],
            {"stats": []},
            {"stats": {}},
            {"stats": {**statistics, "cache_hits": {"counts": {"Rust": "1"}}}},
        ]
        for snapshot in malformed:
            response = subprocess.CompletedProcess([], 0, stdout=json.dumps(snapshot).encode())
            with (
                patch("kuna_tooling.sccache.subprocess.run", return_value=response),
                self.assertRaises(RuntimeError),
            ):
                self.session.stats("invalid", {})

    def test_workload_collects_full_outputs_and_retains_failed_acceptance_statistics(self) -> None:
        workload = RipgrepWorkload(self.fixture)
        with (
            patch.object(
                self.session, "command", return_value={"exit_code": 0, "seconds": 1, "argv": []}
            ) as command,
            patch.object(workload, "verify_binary", return_value="a" * 64),
            patch(
                "kuna_tooling.ripgrep.artifact_manifest", return_value={"crate.rlib": "b" * 64}
            ) as inventory,
            patch.object(self.fixture, "start_cache", return_value={}),
            patch.object(self.session, "stats", return_value={"stats": {"cache_write_errors": 7}}),
            patch.object(self.session, "stop"),
            patch("builtins.print"),
        ):
            workload.build("variant", cached=False, rustflags="--cfg=selected")
            workload.build("baseline", cached=False)
            result = workload.build("failed-conformance")
        self.assertEqual(inventory.call_count, 3)
        self.assertEqual(
            command.call_args_list[0].kwargs["environment"]["RUSTFLAGS"], "--cfg=selected"
        )
        self.assertNotIn("RUSTFLAGS", command.call_args_list[1].kwargs["environment"])
        retained = json.loads((self.root / "results.json").read_text())
        self.assertEqual(retained[-1]["stats"], result["stats"])
        self.assertNotIn("client_tree", retained[-1])

    def test_invalid_probe_restores_source_even_when_command_fails(self) -> None:
        probe = CompilerProbe(self.fixture)
        with (
            patch.object(probe, "run", side_effect=RuntimeError("command failed")),
            self.assertRaises(RuntimeError),
        ):
            probe.invalid_source()
        self.assertEqual(
            (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
        )


class CommandLifecycleTests(unittest.TestCase):
    def test_timeout_and_interruption_retire_command_tree_not_managed_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = ClientCommands(root, root)
            daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                real_popen = subprocess.Popen
                for index, interruption in enumerate(
                    (None, RuntimeError("observation interrupted"), KeyboardInterrupt())
                ):
                    pid_record = root / f"pids-{index}"
                    pids: list[int] = []
                    with ExitStack() as cleanup:

                        def start(
                            arguments: list[str],
                            *,
                            cwd: Path,
                            env: dict[str, str],
                            stdout: BinaryIO,
                            stderr: int,
                            start_new_session: bool,
                            pid_record: Path = pid_record,
                            pids: list[int] = pids,
                            interruption: BaseException | None = interruption,
                            cleanup: ExitStack = cleanup,
                        ) -> subprocess.Popen[bytes]:
                            process = real_popen(
                                arguments,
                                cwd=cwd,
                                env=env,
                                stdout=stdout,
                                stderr=stderr,
                                start_new_session=start_new_session,
                            )
                            original_wait = process.wait
                            first = True

                            def wait(timeout: float | None = None) -> int:
                                nonlocal first
                                if first:
                                    first = False
                                    deadline = time.monotonic() + 5
                                    while not pid_record.exists() or not pid_record.read_text():
                                        if time.monotonic() >= deadline:
                                            self.fail("command tree did not start")
                                        time.sleep(0.01)
                                    pids.extend(map(int, pid_record.read_text().split()))
                                    if interruption is not None:
                                        raise interruption
                                return original_wait(timeout=timeout)

                            cleanup.enter_context(patch.object(process, "wait", side_effect=wait))
                            return process

                        with (
                            patch(
                                "kuna_tooling.client_command.subprocess.Popen", side_effect=start
                            ),
                            self.assertRaises(
                                type(interruption) if interruption else subprocess.TimeoutExpired
                            ),
                        ):
                            commands.run(
                                [
                                    sys.executable,
                                    str(Path(__file__).parent / "fixtures/command_tree.py"),
                                    "parent",
                                    str(pid_record),
                                ],
                                str(index),
                                environment=dict(os.environ),
                                timeout_seconds=1,
                            )
                    self.assertEqual(len(pids), 2)
                    for pid in pids:
                        deadline = time.monotonic() + 5
                        while True:
                            observation = subprocess.run(
                                ["ps", "-o", "stat=", "-p", str(pid)],
                                capture_output=True,
                                text=True,
                                timeout=5,
                                check=False,
                            )
                            state = observation.stdout.strip()
                            if not state or state.startswith("Z"):
                                break
                            if time.monotonic() >= deadline:
                                os.kill(pid, signal.SIGKILL)
                                self.fail("command-owned process is still running")
                            time.sleep(0.01)
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(pids[0], os.WNOHANG)
                    self.assertIsNone(daemon.poll())
            finally:
                daemon.kill()
                daemon.wait(timeout=5)

    def test_healthy_command_has_own_session_selected_source_root_and_is_reaped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = ClientCommands(root, root).run(
                [sys.executable, "-c", "import os; print(os.getpid(), os.getsid(0), os.getcwd())"],
                "healthy",
                environment=dict(os.environ),
            )
            pid, session, cwd = (root / "healthy.log").read_text().split()
            self.assertEqual(pid, session)
            self.assertEqual(Path(cwd), root.resolve())
            self.assertEqual(result["exit_code"], 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(int(pid), os.WNOHANG)


class ResourceObservationTests(unittest.TestCase):
    def test_compiler_inventory_hashes_all_restorable_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dependencies = root / "debug/deps"
            dependencies.mkdir(parents=True)
            values = {"lib.rlib": b"archive", "lib.rmeta": b"metadata", "lib.d": b"dependencies"}
            for name, value in values.items():
                (dependencies / name).write_bytes(value)
            (dependencies / "ignored.so").write_bytes(b"ignored")
            self.assertEqual(
                artifact_manifest(root),
                {
                    "debug/deps/" + name: hashlib.sha256(value).hexdigest()
                    for name, value in values.items()
                },
            )

    def test_store_snapshot_reads_literal_envelopes_and_rejects_unsettled_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".kuna").write_bytes(b"marker")
            body = b"compiler artifact"
            envelope = struct.pack("<8sQ32s", b"KUNA0001", len(body), hashlib.sha256(body).digest())
            path = root / ("a" * 64)
            path.write_bytes(envelope + body)
            snapshot = store_snapshot(root)
            self.assertEqual(
                snapshot["objects"],
                {"a" * 64: {"body_bytes": 17, "sha256": hashlib.sha256(body).hexdigest()}},
            )
            self.assertEqual(snapshot["charged_bytes"], 65)
            path.write_bytes(envelope + b"wrong output")
            with self.assertRaises(RuntimeError):
                store_snapshot(root)
            path.unlink()
            (root / ".upload-pending").write_bytes(b"")
            with self.assertRaises(RuntimeError):
                store_snapshot(root)

    def test_shared_benchmark_process_observer_preserves_cpu_and_memory(self) -> None:
        stat = "42 (compiler with spaces) " + " ".join(["0"] * 11 + ["100", "50", "30", "20"])
        with (
            patch(
                "kuna_tooling.measurement.Path.read_text",
                side_effect=[stat, "VmRSS: 3 kB\nVmHWM: 7 kB\n"],
            ),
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


if __name__ == "__main__":
    unittest.main()
