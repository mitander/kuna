"""Exercise live qualification entry points, independent outputs and owned lifetimes."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock, patch

from kuna_tooling.client import ClientSuite, run
from kuna_tooling.client_command import ClientCommands
from kuna_tooling.client_fixture import ClientFixture
from kuna_tooling.client_records import ProbeResult
from kuna_tooling.compiler_probe import CompilerProbe
from kuna_tooling.protected_client import run as protected_run
from kuna_tooling.resources import FixtureResources
from kuna_tooling.ripgrep import RipgrepWorkload
from kuna_tooling.sccache import SccacheSession, client_processes

from .test_client_evidence import build, startup_trace, writer_fault_history


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}, clear=True)
        )
        self.fixture = ClientFixture(self.root, self.root, cache_endpoint="http://127.0.0.1:12345")
        self.addCleanup(self.fixture.close)
        self.session = self.fixture.session

    def test_direct_client_endpoint_bypasses_proxy(self) -> None:
        with patch("socket.socket", side_effect=AssertionError("unexpected port selection")):
            reader = ClientFixture(self.root, self.root, cache_endpoint="https://127.0.0.1:12345")
        self.addCleanup(reader.close)
        self.assertEqual(reader.cache_endpoint, "https://127.0.0.1:12345")

    def test_probe_import_and_uncached_compilation_do_not_load_workloads(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parents[1] / "fixtures/probe_import_isolation.py"),
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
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
                suite = ClientSuite(self.fixture, backend=12345)

                def observe(
                    name: str, *, defect: str | None = defect, cached: bool = True
                ) -> dict[str, object]:
                    self.assertEqual(cached, name != "uncached-clean")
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
                    patch("kuna_tooling.client.Daemon") as daemon,
                    FixtureResources() as resources,
                ):
                    resources.callback(suite.stop_backend)
                    daemon.return_value.request.return_value = (200, b"{}")
                    if defect is None:
                        suite.run()
                    else:
                        with self.assertRaises(ValueError):
                            suite.run()
                self.assertFalse((self.root / "client-completed.json").exists())

    def test_completion_requires_observed_startups_and_retirement(self) -> None:
        source = self.root / "source"
        subprocess.run(["git", "init", "--quiet", "--bare", str(source)], check=True)

        def check(defect: str | None) -> None:
            evidence = self.root / str(defect)
            evidence.mkdir()
            completion_path = evidence / "client-completed.json"
            worker_roots: list[Path] = []
            backend_daemon = Mock()
            writer_records, probe_reference, fault = writer_fault_history()
            writer_startup = [] if defect == "missing-writer-startup" else startup_trace()
            peer_startup = [] if defect == "missing-peer-startup" else startup_trace(409)
            if peer_startup:
                peer_startup.append(
                    {**peer_startup[0], "method": "PROPFIND", "path": "/rust-ci/v1/"}
                )
            if defect == "peer-compiler-traffic":
                peer_startup.append(fault)
            if defect == "peer-compiler-traffic-in-startup":
                peer_startup.append(
                    {
                        **peer_startup[0],
                        "path": "/rust-ci/v1/a/a/a/" + "a" * 64,
                        "method": "GET",
                    }
                )
            routes = [Mock(records=[*writer_startup, fault]), Mock(records=peer_startup)]

            def retire(**_options: object) -> None:
                self.assertFalse(completion_path.exists())
                self.assertTrue(all(root.exists() for root in worker_roots))
                if defect == "retirement":
                    raise RuntimeError("backend retirement unavailable")

            def exercise(
                writer_suite: ClientSuite, second_worker: ClientFixture, _evidence: Path
            ) -> ProbeResult:
                if defect is None:
                    observed_roots: set[Path] = set()
                    for worker in (writer_suite.fixture, second_worker):
                        worker.commands.run(
                            [sys.executable, "-c", "import os; print(os.getcwd())"],
                            "cwd",
                            environment=worker.session.environment(),
                        )
                        cwd = Path((worker.evidence / "cwd.log").read_text().rstrip("\n"))
                        self.assertEqual(cwd, worker.source_root)
                        self.assertTrue((cwd / ".git").exists(), f"not a worker checkout: {cwd}")
                        observed_roots.add(cwd)
                    self.assertEqual(len(observed_roots), 2)
                for worker in (writer_suite.fixture, second_worker):
                    socket_root = Path(worker.session.environment()["SCCACHE_SERVER_UDS"]).parent
                    worker_roots.extend((socket_root, worker.source_root))
                    self.addCleanup(shutil.rmtree, socket_root, ignore_errors=True)
                writer_suite.fixture.results.extend(writer_records)
                if defect == "peer-compiler-command":
                    second_worker.results.append({"name": "peer-build"})
                (writer_suite.fixture.evidence / "invalid-source.log").write_bytes(b"E0425")
                writer_suite.daemon = backend_daemon
                return probe_reference

            backend_daemon.stop.side_effect = retire
            with (
                patch("kuna_tooling.client.unused_port", return_value=12345),
                patch("kuna_tooling.client_fixture.TraceProxy", side_effect=routes) as trace,
                patch("kuna_tooling.client._exercise_workers", side_effect=exercise),
                self.assertRaisesRegex(RuntimeError, "retirement unavailable")
                if defect == "retirement"
                else self.assertRaisesRegex(ValueError, "simultaneous")
                if defect in ("missing-writer-startup", "missing-peer-startup")
                else self.assertRaisesRegex(RuntimeError, "startup-only worker recorded")
                if defect == "peer-compiler-command"
                else self.assertRaisesRegex(ValueError, "startup-only worker sent")
                if defect in ("peer-compiler-traffic", "peer-compiler-traffic-in-startup")
                else nullcontext(),
            ):
                run(source, evidence)

            backend_daemon.stop.assert_called_once()
            self.assertEqual(completion_path.exists(), defect is None)
            should_retain_roots = defect == "retirement"
            self.assertTrue(all(root.exists() == should_retain_roots for root in worker_roots))
            self.assertEqual([call.args[0] for call in trace.call_args_list], [12345, 12345])
            for route in routes:
                route.stop.assert_called_once()

        for defect in (
            None,
            "missing-writer-startup",
            "missing-peer-startup",
            "peer-compiler-command",
            "peer-compiler-traffic",
            "peer-compiler-traffic-in-startup",
            "retirement",
        ):
            with self.subTest(defect=defect):
                check(defect)

    def test_protected_entry_checks_reader_output_and_stored_byte_nonmutation(self) -> None:
        binary = self.root / "sccache"
        binary.write_bytes(b"fixture")
        for defect in (
            None,
            "wrong-reader",
            "empty-store",
            "marker-only",
            "store-mutation",
            "missing-reader",
            "reader-retirement",
            "writer-retirement",
            "proxy-retirement",
            "backend-retirement",
        ):
            with self.subTest(defect=defect):
                evidence = self.root / str(defect)
                evidence.mkdir()
                completion_path = evidence / "completed.json"
                store = evidence / "store"
                store.mkdir()
                body_bytes = b"writer object"
                value = store / ("a" * 64)
                value.write_bytes(
                    b"KUNA0001"
                    + len(body_bytes).to_bytes(8, "little")
                    + hashlib.sha256(body_bytes).digest()
                    + body_bytes
                )
                if defect in ("empty-store", "marker-only"):
                    value.unlink()
                if defect == "marker-only":
                    (store / ".kuna").touch()
                writer_fixture, reader_fixture = Mock(), Mock()
                reader_fixture.results = []
                client_fixtures = iter((writer_fixture, reader_fixture))

                proxy = Mock(port=43210)
                proxy.ca_certificate = self.root / "ca.pem"
                proxy.executable = binary
                proxy.passwords = {"writer": "synthetic-writer", "reader": "synthetic-reader"}
                proxy.sensitive_values.return_value = []
                response = proxy.connection.return_value.getresponse.return_value
                response.status = 200
                response.read.return_value = b"{}"
                fixture_roots: list[Path] = []

                if defect == "reader-retirement":
                    reader_fixture.close.side_effect = RuntimeError("reader retirement unresolved")
                elif defect == "store-mutation":
                    reader_fixture.close.side_effect = partial(value.unlink, missing_ok=True)
                elif defect == "writer-retirement":
                    writer_fixture.close.side_effect = RuntimeError("writer retirement unresolved")
                elif defect == "proxy-retirement":
                    proxy.stop.side_effect = RuntimeError("proxy retirement unresolved")

                def construct_proxy(
                    *_args: object,
                    workspace: Path,
                    proxy: Mock = proxy,
                    fixture_roots: list[Path] = fixture_roots,
                    **_options: object,
                ) -> Mock:
                    fixture_roots.append(workspace)
                    self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
                    proxy.ca_certificate = workspace / "ca.pem"
                    proxy.ca_certificate.write_bytes(b"fixture trust root")
                    return proxy

                def construct_client(
                    work: Path,
                    *_args: object,
                    cache_endpoint: str,
                    client_fixtures: Iterator[Mock] = client_fixtures,
                    fixture_roots: list[Path] = fixture_roots,
                    **_options: object,
                ) -> Mock:
                    self.assertEqual(cache_endpoint, "https://127.0.0.1:43210")
                    fixture_roots.append(work)
                    self.addCleanup(shutil.rmtree, work, ignore_errors=True)
                    return next(client_fixtures)

                def observe(
                    name: str,
                    *,
                    defect: str | None = defect,
                    reader_fixture: Mock = reader_fixture,
                    cached: bool = True,
                    rustflags: str | None = None,
                ) -> dict[str, object]:
                    self.assertEqual(cached, name != "reader-miss-control")
                    self.assertEqual(
                        rustflags, None if name == "reader-warm" else "--cfg=access_reader_miss"
                    )
                    record = build(
                        name,
                        hits=33 if name == "reader-warm" else 0,
                        errors=33 if name == "reader-miss" else 0,
                    )
                    if defect == "wrong-reader" and name == "reader-warm":
                        record["binary_sha256"] = "b" * 64
                    if defect != "missing-reader" or name != "reader-miss":
                        reader_fixture.results.append(record)
                    return record

                with (
                    patch(
                        "kuna_tooling.protected_client.ProtectedNginx", side_effect=construct_proxy
                    ),
                    patch(
                        "kuna_tooling.protected_client.ClientFixture", side_effect=construct_client
                    ),
                    patch("kuna_tooling.protected_client.ClientSuite") as writer_suite,
                    patch("kuna_tooling.protected_client.RipgrepWorkload") as reader_workload,
                    patch("kuna_tooling.protected_client.measurement_identity", return_value={}),
                    patch.dict(
                        os.environ, {"NGINX_BINARY": str(binary), "SCCACHE_BINARY": str(binary)}
                    ),
                ):
                    writer_suite.return_value.daemon.root = store
                    if defect == "backend-retirement":
                        writer_suite.return_value.stop_backend.side_effect = RuntimeError(
                            "backend unresolved"
                        )
                    writer_suite.return_value.run.return_value = build("uncached-clean")
                    reader_workload.return_value.build.side_effect = observe
                    if defect is None:
                        protected_run(evidence)
                        self.assertTrue(completion_path.exists())
                    else:
                        reason = {
                            "empty-store": "requires stored writer objects",
                            "marker-only": "requires stored writer objects",
                            "wrong-reader": "uncached control",
                            "missing-reader": "reader build inventory",
                            "store-mutation": "changed independently observed",
                        }.get(defect, "unresolved")
                        with self.assertRaisesRegex((ValueError, RuntimeError), reason):
                            protected_run(evidence)
                        self.assertFalse(completion_path.exists())

                if defect in ("empty-store", "marker-only"):
                    reader_workload.assert_not_called()
                    self.assertFalse((evidence / "reader").exists())
                else:
                    reader_fixture.close.assert_called()
                writer_fixture.close.assert_called_once()
                proxy.stop.assert_called_once()
                writer_suite.return_value.stop_backend.assert_called_once()
                should_retain_roots = defect is not None and defect.endswith("-retirement")
                self.assertTrue(all(root.exists() == should_retain_roots for root in fixture_roots))
                if should_retain_roots:
                    self.assertEqual(
                        (fixture_roots[0] / "ca.pem").read_bytes(), b"fixture trust root"
                    )

    def test_faults_follow_startup_and_observe_invisibility_and_cleanup_before_repair(self) -> None:
        suite = ClientSuite(self.fixture, backend=12345)
        proxy = Mock(records=[{"fault": "interrupted_upstream_put", "path": "/incomplete"}])
        proxy.should_interrupt_next_put = False
        self.fixture.proxy = proxy
        suite.daemon = Mock()
        suite.daemon.request.return_value = (404, b"")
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
                suite, "stop_backend", side_effect=lambda: events.append("backend-stopped")
            ),
            patch.object(self.session, "start", return_value={"exit_code": 1}),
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
        suite.daemon.request.assert_called_once_with("GET", "/incomplete")

    def test_repair_observes_physical_retirement_before_proceeding(self) -> None:
        private = self.root / ".upload-interrupted"
        private.write_bytes(b"private bytes")
        suite = ClientSuite(self.fixture, backend=12345)
        suite.daemon = Mock(root=self.root)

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
        with (
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/renamed"}),
            self.assertRaises(ValueError),
        ):
            ClientFixture(self.root, self.root)

    def test_unavailable_process_inventory_keeps_shutdown_and_observation_obligations(self) -> None:
        with (
            patch.object(self.session, "command", return_value={"exit_code": 0}) as command,
            patch(
                "kuna_tooling.sccache.client_processes", side_effect=PermissionError("unobservable")
            ),
        ):
            with self.assertRaises(PermissionError):
                self.session.start("start", self.fixture.cache_endpoint)
            with self.assertRaises(PermissionError):
                self.session.stop("cleanup")
            self.assertEqual(
                [call.args[0] for call in command.call_args_list],
                [["/fixture/sccache", "--start-server"], ["/fixture/sccache", "--stop-server"]],
            )
        with (
            patch.object(self.session, "command", return_value={"exit_code": 1}) as retry,
            patch("kuna_tooling.sccache.client_processes", return_value=[]),
        ):
            self.session.stop("observed-absent")
        retry.assert_called_once()

    def test_failed_and_unobservable_startups_still_own_retirement(self) -> None:
        for failure in (
            RuntimeError("start failed"),
            subprocess.TimeoutExpired("start", 1),
            KeyboardInterrupt(),
            None,
        ):
            with (
                self.subTest(failure=failure),
                patch.object(
                    self.session, "command", side_effect=failure, return_value={"exit_code": 0}
                ),
                patch("kuna_tooling.sccache.client_processes", return_value=[]),
                self.assertRaises(type(failure) if failure is not None else RuntimeError),
            ):
                self.session.start("start", self.fixture.cache_endpoint)

            with (
                patch.object(self.session, "command") as stop,
                patch("kuna_tooling.sccache.client_processes", side_effect=[[123], []]),
                patch("kuna_tooling.sccache.time.sleep") as wait,
            ):
                self.session.stop("cleanup")
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[0], ["/fixture/sccache", "--stop-server"])
            wait.assert_called_once_with(0.01)
            with (
                patch.object(self.session, "command") as stopped,
                patch("kuna_tooling.sccache.client_processes") as observe,
            ):
                self.session.stop("again")
            stopped.assert_not_called()
            observe.assert_not_called()

    def test_failed_retirement_keeps_ownership_until_a_later_physical_absence(self) -> None:
        with patch.object(self.session, "command", return_value={"exit_code": 1}):
            self.session.start(
                "expected-failure", self.fixture.cache_endpoint, expect_success=False
            )
        for failure in ("command", "deadline"):
            with (
                self.subTest(failure=failure),
                patch.object(
                    self.session,
                    "command",
                    side_effect=RuntimeError("stop failed") if failure == "command" else None,
                ),
                patch("kuna_tooling.sccache.client_processes", return_value=[123]),
                patch("kuna_tooling.sccache.time.monotonic", side_effect=[10, 71]),
                self.assertRaises(RuntimeError),
            ):
                self.session.stop("cleanup")
        with (
            patch.object(self.session, "command", return_value={"exit_code": 1}) as stop,
            patch("kuna_tooling.sccache.client_processes", return_value=[]) as observe,
        ):
            self.session.stop("absent")
        stop.assert_called_once()
        self.assertGreater(observe.call_count, 0)

    @unittest.skipUnless(sys.platform == "linux", "physical sccache identity uses /proc")
    def test_failed_startup_retires_the_observed_daemon_process(self) -> None:
        processes: list[subprocess.Popen[bytes]] = []
        calls: list[str] = []

        def command(arguments: list[str], _name: str, **_options: object) -> dict[str, object]:
            calls.append(arguments[1])
            if arguments[1] == "--start-server":
                processes.append(
                    subprocess.Popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        env=self.session.cache_environment(self.fixture.cache_endpoint),
                        start_new_session=True,
                    )
                )
                raise subprocess.TimeoutExpired("startup reply", 1)
            processes[0].terminate()
            processes[0].wait(timeout=5)
            return {"argv": arguments, "exit_code": 0, "seconds": 0}

        try:
            with patch.object(self.session, "command", side_effect=command):
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.session.start("start", self.fixture.cache_endpoint)
                self.assertIn(processes[0].pid, client_processes(str(self.root / "sccache.sock")))
                self.session.stop("cleanup")
            self.assertEqual(calls, ["--start-server", "--stop-server"])
            self.assertIsNotNone(processes[0].poll())
            with self.assertRaises(ChildProcessError):
                os.waitpid(processes[0].pid, os.WNOHANG)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)

    def test_fixture_attempts_every_cleanup_after_an_independent_failure(self) -> None:
        events: list[str] = []
        for failing in ("session", "proxy", "commands"):
            proxy = Mock()
            self.fixture.proxy = proxy

            def retire(
                name: str, *_arguments: object, failing: str = failing, **_options: object
            ) -> None:
                events.append(name)
                if name == failing:
                    raise RuntimeError(name + " failed")

            try:
                events.clear()
                with (
                    self.subTest(failing=failing),
                    patch.object(self.session, "stop", side_effect=partial(retire, "session")),
                    patch.object(
                        self.fixture.commands, "close", side_effect=partial(retire, "commands")
                    ),
                    patch.object(proxy, "stop", side_effect=partial(retire, "proxy")),
                    self.assertRaisesRegex(RuntimeError, failing + " failed"),
                ):
                    self.fixture.close()
                self.assertEqual(events, ["session", "proxy", "commands"])
            finally:
                self.fixture.proxy = None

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
        with patch.dict(os.environ, RUSTC_WRAPPER="inherited", RUSTC_WORKSPACE_WRAPPER="inherited"):
            fixture = ClientFixture(
                self.root, self.root, cache_endpoint=self.fixture.cache_endpoint
            )
        self.addCleanup(fixture.close)
        workload = RipgrepWorkload(fixture)
        executable_bytes = b'#!/bin/sh\nexec grep -F -c "$4" "$5"\n'

        def build_command(
            arguments: list[str], name: str, *, environment: dict[str, str], **_options: object
        ) -> dict[str, object]:
            self.assertEqual(
                arguments, ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"]
            )
            self.assertNotIn("RUSTC_WORKSPACE_WRAPPER", environment)
            if name == "failed-conformance":
                self.assertEqual(environment["RUSTC_WRAPPER"], "/fixture/sccache")
            else:
                self.assertNotIn("RUSTC_WRAPPER", environment)
            self.assertEqual(
                environment.get("RUSTFLAGS"), "--cfg=selected" if name == "variant" else None
            )
            self.assertEqual(Path(environment["CARGO_TARGET_DIR"]), self.root / "target")
            debug = self.root / "target/debug"
            (debug / "deps").mkdir(parents=True)
            (debug / "deps/crate.rlib").write_bytes(b"archive")
            binary = debug / "rg"
            binary.write_bytes(
                b"#!/bin/sh\necho 1\n" if name == "wrong-count" else executable_bytes
            )
            binary.chmod(0o700)
            return {"exit_code": 0, "seconds": 1, "argv": arguments}

        with (
            patch.object(fixture.commands, "run", side_effect=build_command),
            patch.object(fixture.session, "start"),
            patch.object(
                fixture.session, "stats", return_value={"stats": {"cache_write_errors": 7}}
            ),
            patch("builtins.print"),
        ):
            workload.build("variant", cached=False, rustflags="--cfg=selected")
            baseline = workload.build("baseline", cached=False)
            result = workload.build("failed-conformance")
            with self.assertRaisesRegex(RuntimeError, "wrong executable output"):
                workload.build("wrong-count", cached=False)
        for record in (baseline, result):
            self.assertEqual(record["binary_sha256"], hashlib.sha256(executable_bytes).hexdigest())
            self.assertEqual(
                record["artifact_manifest"],
                {"debug/deps/crate.rlib": hashlib.sha256(b"archive").hexdigest()},
            )
        retained = json.loads((self.root / "results.json").read_text())
        self.assertEqual(retained[-1]["stats"], {"stats": {"cache_write_errors": 7}})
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
    def setUp(self) -> None:
        environment = patch.dict(os.environ, SCCACHE_BINARY="/fixture/sccache")
        environment.start()
        self.addCleanup(environment.stop)

    def process_retired(self, pid: int) -> bool:
        observation = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if observation.stdout.strip():
            observation.check_returncode()
            return observation.stdout.strip().startswith("Z")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        self.fail(f"ps did not report the state of existing process {pid}: {observation.stderr}")

    def test_timeout_and_interruption_retire_command_tree_not_managed_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            commands = ClientCommands(root, root)
            daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                for index, interruption in enumerate(
                    (None, RuntimeError("observation interrupted"), KeyboardInterrupt())
                ):
                    pid_record = root / f"pids-{index}"
                    with self.subTest(index=index):

                        def interrupt_after_launch(
                            _leader_pid: int,
                            _timeout_seconds: float,
                            pid_record: Path = pid_record,
                            interruption: BaseException | None = interruption,
                        ) -> None:
                            deadline = time.monotonic() + 5
                            while not pid_record.exists() or not pid_record.read_text():
                                if time.monotonic() >= deadline:
                                    self.fail("command tree did not start")
                                time.sleep(0.01)
                            if interruption is not None:
                                raise interruption
                            self.fail("no interruption requested")

                        with (
                            patch(
                                "kuna_tooling.client_command._await_exit",
                                side_effect=interrupt_after_launch,
                            )
                            if interruption is not None
                            else nullcontext(),
                            self.assertRaises(
                                type(interruption) if interruption else subprocess.TimeoutExpired
                            ),
                        ):
                            commands.run(
                                [
                                    sys.executable,
                                    str(
                                        Path(__file__).resolve().parents[1]
                                        / "fixtures/command_tree.py"
                                    ),
                                    "parent",
                                    str(pid_record),
                                ],
                                str(index),
                                environment=dict(os.environ),
                                timeout_seconds=1,
                            )

                        command_pids = list(map(int, pid_record.read_text().split()))
                        self.assertEqual(len(command_pids), 2)
                        for pid in command_pids:
                            deadline = time.monotonic() + 5
                            while True:
                                if self.process_retired(pid):
                                    break
                                if time.monotonic() >= deadline:
                                    os.kill(pid, signal.SIGKILL)
                                    self.fail("command-owned process is still running")
                                time.sleep(0.01)

                        leader_pid = command_pids[0]
                        with self.assertRaises(ChildProcessError):
                            os.waitpid(leader_pid, os.WNOHANG)
                        self.assertIsNone(daemon.poll())
            finally:
                daemon.kill()
                daemon.wait(timeout=5)

    def test_leader_exit_retires_child_before_dependent_root_removal(self) -> None:
        script = Path(__file__).resolve().parents[1] / "fixtures/command_tree.py"
        for status, expected_success in ((0, True), (7, True), (7, False)):
            with FixtureResources() as cleanup:
                root = cleanup.directory(prefix="kuna-command-")
                fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
                cleanup.callback(fixture.close)
                record = root / "pids"
                with (
                    self.assertRaisesRegex(RuntimeError, "status 7")
                    if status and expected_success
                    else nullcontext()
                ):
                    result = fixture.commands.run(
                        [
                            sys.executable,
                            str(script),
                            "parent",
                            str(record),
                            "--exit-status",
                            str(status),
                        ],
                        "leader",
                        environment=dict(os.environ),
                        expect_success=expected_success,
                    )

                    self.assertEqual(result["exit_code"], status)

                child_pid = int(record.read_text().split()[1])
                self.assertTrue(record.with_suffix(".ready").exists())
                record.with_suffix(".release").touch()
                self.assertTrue(self.process_retired(child_pid))
                self.assertFalse(record.with_suffix(".witness").exists())
            self.assertFalse(root.exists())

    def test_sigint_after_launch_before_registration_retires_the_live_group(self) -> None:
        with FixtureResources() as cleanup:
            root = cleanup.directory(prefix="kuna-command-")
            fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
            cleanup.callback(fixture.close)
            leaders: list[int] = []

            def launch(
                arguments: list[str],
                *,
                cwd: Path,
                env: dict[str, str],
                stdout: BinaryIO,
                stderr: int,
                start_new_session: bool,
            ) -> subprocess.Popen[bytes]:
                process = subprocess.Popen(
                    arguments,
                    cwd=cwd,
                    env=env,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=start_new_session,
                )
                leaders.append(process.pid)
                signal.raise_signal(signal.SIGINT)
                return process

            with (
                patch("kuna_tooling.client_command.Popen", side_effect=launch),
                self.assertRaises(KeyboardInterrupt),
            ):
                fixture.commands.run(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    "acquire",
                    environment=dict(os.environ),
                )
            self.assertEqual(len(leaders), 1)
            with self.assertRaises(ChildProcessError):
                os.waitpid(leaders[0], os.WNOHANG)
            self.assertTrue(root.exists())
        self.assertFalse(root.exists())

    def test_failed_group_observation_keeps_root_and_waitable_leader_for_retry(self) -> None:
        cleanup = FixtureResources()
        root = cleanup.directory(prefix="kuna-command-")
        fixture = ClientFixture(root, root, cache_endpoint="http://127.0.0.1:12345")
        cleanup.callback(fixture.close)
        self.addCleanup(cleanup.close)
        with patch(
            "kuna_tooling.client_command._group_retired", side_effect=RuntimeError("no inventory")
        ) as inventory:
            for index in range(2):
                with self.assertRaisesRegex(RuntimeError, "no inventory"):
                    fixture.commands.run(
                        [sys.executable, "-c", "pass"], str(index), environment=dict(os.environ)
                    )
            leaders = {call.args[0] for call in inventory.call_args_list}
            self.assertEqual(len(leaders), 2)
            inventory.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "no inventory"):
                cleanup.close()
            self.assertEqual({call.args[0] for call in inventory.call_args_list}, leaders)
        self.assertTrue(root.exists())
        cleanup.close()
        self.assertFalse(root.exists())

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


if __name__ == "__main__":
    unittest.main()
