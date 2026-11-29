"""Exercise live qualification entry points, independent outputs and owned lifetimes."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import ExitStack, nullcontext
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.client.compiler_probe import CompilerProbe
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import ClientSuite, run
from kuna_tooling.client.records import ProbeResult
from kuna_tooling.client.ripgrep import RipgrepWorkload
from kuna_tooling.protected_client import run as protected_run
from kuna_tooling.resources import FixtureResources
from kuna_tooling.trace_proxy import InterruptPut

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
                    patch("kuna_tooling.client.journey.Daemon") as daemon,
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
                patch("kuna_tooling.client.journey.unused_port", return_value=12345),
                patch("kuna_tooling.client.fixture.TraceProxy", side_effect=routes) as trace,
                patch("kuna_tooling.client.journey._exercise_workers", side_effect=exercise),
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
        proxy = Mock(records=[], interrupt_next_put=None)
        self.fixture.proxy = proxy
        suite.daemon = Mock(root=self.root)
        suite.daemon.request.return_value = (404, b"")
        events: list[str] = []
        suite.probe = Mock()
        suite.probe.compiler_settings.return_value = {}

        def start(phase: str, **_options: object) -> dict[str, str]:
            self.assertIsNone(proxy.interrupt_next_put)
            events.append("start-" + phase)
            return {"started": phase}

        def compile_probe(name: str, **options: object) -> None:
            events.append(name)
            if name == "interrupted":
                interruption = proxy.interrupt_next_put
                self.assertEqual(interruption.private_store, self.root)
                proxy.interrupt_next_put = None
                proxy.records.append(writer_fault_history()[2])
                events.append("physically-retired")
                interruption.recorded.set()
            else:
                self.assertIsNone(proxy.interrupt_next_put)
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
        ):
            suite.faults()
        self.assertEqual(
            events,
            [
                "start-interrupted",
                "interrupted",
                "physically-retired",
                "invisibility-captured",
                "repaired",
                "probe-warm",
                "invalid-source",
                "start-unavailable-runtime",
                "backend-stopped",
                "unavailable-runtime",
            ],
        )
        suite.daemon.request.assert_called_once_with("GET", "/incomplete")

    def test_interruption_requires_new_private_bytes_after_the_envelope(self) -> None:
        private = self.root / ".upload-0-1"
        interruption = InterruptPut(private_store=self.root)
        connection = Mock()
        # A matching prefix in either an old private file or the envelope is not a receipt.
        envelope = b"abcd" * 12
        private.write_bytes(envelope + b"abcd")
        with self.assertRaisesRegex(OSError, "idle private store"):
            interruption.send_prefix(connection, b"abcd")
        connection.endheaders.assert_not_called()
        private.unlink()

        def write_body(body: bytes, _argument: object) -> None:
            private.write_bytes(envelope + body)

        connection.send.side_effect = partial(write_body, b"dcba")
        with self.assertRaisesRegex(OSError, "wrong interrupted PUT prefix"):
            interruption.send_prefix(connection, b"abcd")
        private.unlink()

        connection.send.side_effect = partial(write_body, b"ab")
        with patch("kuna_tooling.trace_proxy.time.sleep") as pause:
            pause.side_effect = partial(write_body, b"abcd")
            self.assertEqual(interruption.send_prefix(connection, b"abcd"), 4)
        pause.assert_called_once()

    def test_repair_observes_physical_retirement_before_proceeding(self) -> None:
        private = self.root / ".upload-interrupted"
        interruption = InterruptPut(private_store=self.root)

        def retire(_delay: float) -> None:
            private.unlink()

        for elapsed_ns in (2_000_000_000, 2_000_000_001):
            private.write_bytes(b"private bytes")
            with patch("kuna_tooling.trace_proxy.time") as clock:
                clock.sleep.side_effect = retire
                clock.monotonic_ns.side_effect = [100, 100 + elapsed_ns]
                if elapsed_ns == 2_000_000_000:
                    self.assertEqual(interruption.observe_retirement(100), elapsed_ns)
                else:
                    # Even an empty directory first seen after the deadline cannot pass.
                    with self.assertRaisesRegex(TimeoutError, "of disconnect"):
                        interruption.observe_retirement(100)
            self.assertFalse(private.exists())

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


if __name__ == "__main__":
    unittest.main()
