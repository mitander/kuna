"""Exercise live qualification entry points, independent outputs and owned lifetimes."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from unittest.mock import Mock, call, patch

from kuna_tooling.client.compiler_probe import CompilerProbe
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import ClientSuite, run
from kuna_tooling.client.records import CommandResult, ProbeResult
from kuna_tooling.client.ripgrep import RipgrepWorkload
from kuna_tooling.protected_client import run as protected_run
from kuna_tooling.resources import FixtureResources
from kuna_tooling.trace_proxy import InterruptPut

from .test_client_evidence import (
    build,
    reader_builds,
    repair_trace,
    startup_trace,
    writer_builds,
    writer_fault_history,
)


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cleanup.enter_context(
            patch.dict(os.environ, {"SCCACHE_BINARY": "/fixture/sccache"}, clear=True)
        )

    def _fixture(self, *, cache_endpoint: str = "http://127.0.0.1:12345") -> ClientFixture:
        fixture = ClientFixture(self.root, self.root, cache_endpoint=cache_endpoint)
        self.addCleanup(fixture.close)
        return fixture

    def test_saving_an_expected_rejection_is_not_a_qualification_verdict(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            self._fixture().save_result(
                "unavailable-startup", {"exit_code": 1, "seconds": 1, "argv": ["private"]}
            )
        self.assertEqual(output.getvalue(), "saved    unavailable-startup  exit 1\n")

    def test_setup_errors_keep_their_status_and_do_not_echo_arguments(self) -> None:
        script = Path(__file__).resolve().parents[1] / "setup-client.sh"
        for environment, code, hint in (
            ({}, 1, "Set KUNA_ARTIFACT_DIR"),
            ({"KUNA_ARTIFACT_DIR": str(self.root)}, 2, "accepts no arguments"),
        ):
            result = subprocess.run(
                ["bash", str(script), "private"],
                cwd=self.root,
                env={"HOME": str(self.root), **environment},
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(result.returncode, code)
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.startswith("failed   setup-client.sh\n  "))
            self.assertIn(hint, result.stderr)
            self.assertNotIn("private", result.stderr)

    def test_direct_client_endpoint_bypasses_proxy(self) -> None:
        with patch("socket.socket", side_effect=AssertionError("unexpected port selection")):
            reader = self._fixture(cache_endpoint="https://127.0.0.1:12345")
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

    def test_writer_entry_checks_builds_before_returning_the_uncached_reference(self) -> None:
        fixture = self._fixture()
        suite = ClientSuite(fixture, backend=12345)
        builds = {record["name"]: record for record in writer_builds()}

        def observe(name: str, *, cached: bool = True) -> dict[str, object]:
            self.assertEqual(cached, name != "uncached-clean")
            fixture.results.append(builds[name])
            return builds[name]

        with (
            patch.object(suite.workload, "build", side_effect=observe),
            patch("kuna_tooling.client.journey.Daemon") as daemon,
            FixtureResources() as resources,
        ):
            resources.callback(suite.stop_backend)
            daemon.return_value.request.return_value = (200, b"{}")
            self.assertEqual(suite.run(), builds["uncached-clean"])
            suite.stop_backend()

            fixture.results.clear()
            builds["warm"]["binary_sha256"] = "b" * 64
            with self.assertRaisesRegex(ValueError, "uncached control"):
                suite.run()
        self.assertFalse((self.root / "client-completed.json").exists())

    def test_completion_requires_observed_startups_and_retirement(self) -> None:
        source = self.root / "source"
        subprocess.run(["git", "init", "--quiet", str(source)], check=True)
        # Give each worker a real HEAD instead of warning about an empty clone on every run.
        identity = ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
        subprocess.run(
            ["git", *identity, "commit", "--quiet", "--allow-empty", "-m", "fixture"],
            cwd=source,
            check=True,
        )
        command = [
            sys.executable,
            "-c",
            "import os; print(os.getpid(), os.getsid(0), os.getcwd())",
        ]

        def check(
            writer_trace: list[dict[str, object]],
            peer_trace: list[dict[str, object]],
            failure: tuple[type[Exception], str] | None = None,
            *,
            peer_results: tuple[dict[str, object], ...] = (),
            stop_error: RuntimeError | None = None,
        ) -> None:
            evidence = Path(tempfile.mkdtemp(dir=self.root))
            completion = evidence / "client-completed.json"
            worker_roots: list[Path] = []
            backend = Mock()
            routes = [Mock(records=writer_trace), Mock(records=peer_trace)]

            def retire(**_options: object) -> None:
                self.assertFalse(completion.exists())
                self.assertTrue(all(root.exists() for root in worker_roots))
                if stop_error is not None:
                    raise stop_error

            def exercise(suite: ClientSuite, peer: ClientFixture, _evidence: Path) -> ProbeResult:
                writer = suite.fixture
                self.assertNotEqual(writer.source_root, peer.source_root)
                for worker in (writer, peer):
                    environment = worker.session.environment()
                    socket_root = Path(environment["SCCACHE_SERVER_UDS"]).parent
                    self.addCleanup(shutil.rmtree, socket_root, ignore_errors=True)
                    worker_roots.extend((socket_root, worker.source_root))
                    if failure is None:
                        result = worker.commands.run(command, "cwd", environment=environment)
                        log = (worker.evidence / "cwd.log").read_text().rstrip("\n")
                        pid, session, directory = log.split(" ", 2)
                        cwd = Path(directory)
                        self.assertEqual(result["exit_code"], 0)
                        self.assertEqual(pid, session)
                        self.assertEqual(cwd, worker.source_root)
                        self.assertTrue((cwd / ".git").exists(), f"not a worker checkout: {cwd}")
                        with self.assertRaises(ChildProcessError):
                            os.waitpid(int(pid), os.WNOHANG)

                records, reference = writer_fault_history()
                writer.results.extend(records)
                peer.results.extend(peer_results)
                (writer.evidence / "invalid-source.log").write_bytes(b"E0425")
                suite.daemon = backend
                return reference

            backend.stop.side_effect = retire
            with (
                self.subTest(failure=failure),
                patch("kuna_tooling.client.journey.unused_port", return_value=12345),
                patch("kuna_tooling.client.fixture.TraceProxy", side_effect=routes) as trace,
                patch("kuna_tooling.client.journey._exercise_workers", exercise),
            ):
                with self.assertRaisesRegex(*failure) if failure else nullcontext():
                    run(source, evidence)

                backend.stop.assert_called_once()
                self.assertEqual([call.args[0] for call in trace.call_args_list], [12345, 12345])
                for route in routes:
                    route.stop.assert_called_once()
                self.assertEqual(completion.exists(), failure is None)
                for root in worker_roots:
                    self.assertEqual(root.exists(), stop_error is not None, root)

        writer = [*startup_trace(), *repair_trace()]
        peer = startup_trace(409)
        missing_warm = [request for request in writer if request["phase"] != "probe-warm"]
        check(writer, peer)
        check(writer, [], (ValueError, "simultaneous"))
        check(missing_warm, peer, (ValueError, "repair"))

        unexpected_build = (RuntimeError, "startup-only worker recorded")
        check(writer, peer, unexpected_build, peer_results=({"name": "peer-build"},))
        unavailable = RuntimeError("backend retirement unavailable")
        with redirect_stderr(io.StringIO()) as errors:
            check(writer, peer, (RuntimeError, "retirement unavailable"), stop_error=unavailable)
        self.assertIn("retained root:", errors.getvalue())

    def test_faults_follow_startup_and_observe_invisibility_and_cleanup_before_repair(self) -> None:
        fixture = self._fixture()
        suite = ClientSuite(fixture, backend=12345)
        proxy = Mock(records=[], interrupt_next_put=None)
        fixture.proxy = proxy
        backend = Mock(root=self.root)
        suite.daemon = backend
        backend.request.side_effect = [(404, b""), (200, b"{}")]
        phases: list[str] = []

        def start(phase: str, **_options: object) -> dict[str, str]:
            phases.append(phase + "-startup")
            self.assertIsNone(proxy.interrupt_next_put)
            backend.stop.assert_not_called()
            return {"started": phase}

        def compile_probe(name: str, **options: object) -> None:
            phases.append(name)
            if name in ("interrupted", "unavailable-runtime"):
                self.assertEqual(options, {"environment": {"started": name}})
            if name == "interrupted":
                backend.request.assert_not_called()
                interruption = proxy.interrupt_next_put
                self.assertEqual(interruption.private_store, self.root)
                proxy.interrupt_next_put = None
                proxy.records.append(repair_trace()[0])
                interruption.recorded.set()
            else:
                self.assertIsNone(proxy.interrupt_next_put)
            if name == "repaired":
                backend.request.assert_any_call("GET", "/rust-ci/v1/a/a/a/" + "a" * 64)
                self.assertTrue((self.root / "interrupted-capture.json").exists())
            if name == "unavailable-runtime":
                backend.stop.assert_called_once()

        with (
            patch.object(fixture, "start_cache", side_effect=start),
            patch.object(suite.probe, "run", side_effect=compile_probe),
            patch.object(fixture.session, "start", return_value={"exit_code": 1}),
            patch("builtins.print"),
        ):
            suite.faults()
        self.assertEqual(
            phases,
            [
                "probe-uncached-reference",
                "interrupted-startup",
                "interrupted",
                "repaired",
                "probe-warm",
                "invalid-source",
                "unavailable-runtime-startup",
                "unavailable-runtime",
            ],
        )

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
        fixture = self._fixture()
        cleanup = Mock()
        with (
            patch.object(fixture.session, "stop", cleanup.session.stop),
            patch.object(fixture, "proxy", cleanup.proxy),
            patch.object(fixture.commands, "close", cleanup.commands.close),
        ):
            for failing in (cleanup.session.stop, cleanup.proxy.stop, cleanup.commands.close):
                with self.subTest(failing=failing):
                    cleanup.reset_mock(side_effect=True)
                    error = RuntimeError("retirement failed")
                    failing.side_effect = error
                    with self.assertRaises(RuntimeError) as raised:
                        fixture.close()
                    self.assertIs(raised.exception, error)
                    self.assertEqual(
                        cleanup.mock_calls,
                        [call.session.stop("cleanup"), call.proxy.stop(), call.commands.close()],
                    )

    def test_workload_collects_full_outputs_and_retains_failed_acceptance_statistics(self) -> None:
        with patch.dict(os.environ, RUSTC_WRAPPER="inherited", RUSTC_WORKSPACE_WRAPPER="inherited"):
            fixture = self._fixture()
        workload = RipgrepWorkload(fixture)
        executable_bytes = b'#!/bin/sh\nexec grep -F -c "$4" "$5"\n'

        def build_command(
            arguments: list[str], name: str, *, environment: dict[str, str], **_options: object
        ) -> CommandResult:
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
            deps = debug / "deps"
            deps.mkdir(parents=True)
            (deps / "crate.rlib").write_bytes(b"archive")
            (deps / "crate.rmeta").write_bytes(b"metadata")
            (deps / "crate.d").write_bytes(b"dependencies")
            (deps / "ignored.so").write_bytes(b"ignored")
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
                {
                    "debug/deps/crate.rlib": hashlib.sha256(b"archive").hexdigest(),
                    "debug/deps/crate.rmeta": hashlib.sha256(b"metadata").hexdigest(),
                    "debug/deps/crate.d": hashlib.sha256(b"dependencies").hexdigest(),
                },
            )
        retained = json.loads((self.root / "results.json").read_text())
        self.assertEqual(retained[-1]["stats"], {"stats": {"cache_write_errors": 7}})
        self.assertNotIn("client_tree", retained[-1])

    def test_invalid_probe_restores_source_even_when_command_fails(self) -> None:
        probe = CompilerProbe(self._fixture())
        with (
            patch.object(probe, "run", side_effect=RuntimeError("command failed")),
            self.assertRaises(RuntimeError),
        ):
            probe.invalid_source()
        self.assertEqual(
            (self.root / "probe.rs").read_text(), "pub fn cached_value() -> u32 { 42 }\n"
        )


def _stored_value(body: bytes) -> bytes:
    return b"KUNA0001" + len(body).to_bytes(8, "little") + hashlib.sha256(body).digest() + body


class ProtectedClientTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.evidence = self.root / "evidence"
        self.evidence.mkdir()
        self.completion = self.evidence / "completed.json"

        self.key = "a" * 64
        self.writer_files = {self.key: _stored_value(b"writer object")}
        self.builds = {record["name"]: record for record in reader_builds()}
        self.after_close = {"reader": Mock(), "writer": Mock()}
        self.backend = Mock()
        self.proxy = Mock(port=43210, passwords={"writer": "w", "reader": "r"})
        self.proxy.sensitive_values.return_value = []
        response = self.proxy.connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = b"{}"

    def _run(self) -> None:
        binary = self.root / "sccache"
        binary.write_bytes(b"fixture")

        # A valid build path can exceed the Linux Unix socket path limit.
        scratch = self.root / ("scratch-" + "x" * 108)
        scratch.mkdir()

        def construct_proxy(
            executable: Path, upstream_socket: Path, *, operator_socket: Path, workspace: Path
        ) -> Mock:
            self.addCleanup(shutil.rmtree, workspace, ignore_errors=True)
            self.proxy.executable = executable
            for path in (upstream_socket, operator_socket):
                self.assertEqual(path.parent, workspace)
                self.assertLess(len(os.fsencode(path)), 108)
            self.proxy.upstream_socket = upstream_socket
            self.proxy.operator_socket = operator_socket
            self.proxy.ca_certificate = workspace / "ca.pem"
            self.proxy.ca_certificate.write_bytes(b"fixture trust root")
            return self.proxy

        def populate(suite: ClientSuite) -> dict[str, object]:
            store = suite.fixture.work / "cache"
            store.mkdir()
            for name, content in self.writer_files.items():
                (store / name).write_bytes(content)
            self.backend.root = store
            suite.daemon = self.backend
            return build("uncached-clean")

        def observe(
            workload: RipgrepWorkload,
            name: str,
            *,
            cached: bool = True,
            rustflags: str | None = None,
        ) -> None:
            self.assertEqual(cached, name != "reader-miss-control")
            self.assertEqual(
                rustflags, None if name == "reader-warm" else "--cfg=access_reader_miss"
            )
            workload.fixture.results.append(self.builds[name])

        close_fixture = ClientFixture.close

        def close(client: ClientFixture) -> None:
            self.assertFalse(self.completion.exists())
            self.assertEqual(client.cache_endpoint, "https://127.0.0.1:43210")
            self.assertEqual(client.work.parent, scratch)
            environment = client.session.environment()
            client_socket = Path(environment["SCCACHE_SERVER_UDS"])
            self.assertEqual(client_socket.parent, self.proxy.ca_certificate.parent)
            self.assertLess(len(os.fsencode(client_socket)), 108)
            role = environment["SCCACHE_WEBDAV_USERNAME"]
            if role == "reader":
                self.assertEqual(environment["SCCACHE_WEBDAV_RW_MODE"], "READ_ONLY")
            close_fixture(client)
            self.after_close[role]()

        with (
            patch.object(tempfile, "tempdir", str(scratch)),
            patch.dict(
                os.environ, NGINX_BINARY=str(binary), SCCACHE_BINARY=str(binary), clear=True
            ),
            patch("kuna_tooling.protected_client.ProtectedNginx", construct_proxy),
            patch("kuna_tooling.protected_client.measurement_identity", return_value={}),
            patch.object(ClientSuite, "run", populate),
            patch.object(RipgrepWorkload, "build", observe),
            patch.object(ClientFixture, "close", close),
        ):
            protected_run(self.evidence)

    def _assert_cleanup(self, *, reader_started: bool = True, retained: bool = False) -> None:
        self.assertEqual((self.evidence / "reader").exists(), reader_started)
        self.assertEqual(self.after_close["reader"].called, reader_started)
        self.after_close["writer"].assert_called_once()
        self.backend.stop.assert_called_once()
        self.proxy.stop.assert_called_once()
        self.assertEqual(self.backend.root.parent.exists(), retained)
        self.assertEqual(self.proxy.ca_certificate.parent.exists(), retained)

    def test_completion_follows_reader_verification_and_cleanup(self) -> None:
        self._run()
        observation = json.loads((self.evidence / "reader-store-observation.json").read_bytes())
        self.assertEqual((observation["warm_hits"], observation["warm_misses"]), (33, 0))
        self.assertEqual((observation["miss_hits"], observation["misses"]), (0, 33))
        self.assertEqual((observation["cache_writes"], observation["cache_write_errors"]), (0, 33))
        self.assertTrue(self.completion.is_file())
        self._assert_cleanup()

    def test_reader_warm_output_must_match_uncached_writer(self) -> None:
        self.builds["reader-warm"]["binary_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "uncached control"):
            self._run()
        self.assertFalse(self.completion.exists())
        self._assert_cleanup()

    def _check_missing_writer_objects(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "requires stored writer objects"):
            self._run()
        self.assertFalse(self.completion.exists())
        self._assert_cleanup(reader_started=False)

    def test_empty_store_prevents_reader_start(self) -> None:
        self.writer_files.clear()
        self._check_missing_writer_objects()

    def test_store_marker_alone_prevents_reader_start(self) -> None:
        self.writer_files = {".kuna": b""}
        self._check_missing_writer_objects()

    def _check_store_change(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "changed independently observed"):
            self._run()
        self.assertFalse(self.completion.exists())
        self._assert_cleanup()

    def test_rejects_writer_object_removal_at_reader_close(self) -> None:
        def remove() -> None:
            (self.backend.root / self.key).unlink(missing_ok=True)

        self.after_close["reader"].side_effect = remove
        self._check_store_change()

    def test_rejects_same_size_replacement_at_reader_close(self) -> None:
        def replace() -> None:
            (self.backend.root / self.key).write_bytes(_stored_value(b"version B"))

        self.writer_files[self.key] = _stored_value(b"version A")
        self.after_close["reader"].side_effect = replace
        self._check_store_change()

    def _check_failed_retirement(self, stop: Mock) -> None:
        failure = RuntimeError("retirement unresolved")
        stop.side_effect = failure
        with redirect_stderr(io.StringIO()) as errors, self.assertRaises(RuntimeError) as raised:
            self._run()
        self.assertIn(str(self.backend.root.parent), errors.getvalue())
        self.assertIs(raised.exception, failure)
        self.assertFalse(self.completion.exists())
        self._assert_cleanup(retained=True)
        self.assertEqual((self.backend.root / self.key).read_bytes(), self.writer_files[self.key])
        self.assertEqual(self.proxy.ca_certificate.read_bytes(), b"fixture trust root")

    def test_failed_reader_close_retains_work_and_trust_roots(self) -> None:
        self._check_failed_retirement(self.after_close["reader"])

    def test_failed_writer_close_retains_work_and_trust_roots(self) -> None:
        self._check_failed_retirement(self.after_close["writer"])

    def test_failed_proxy_stop_retains_work_and_trust_roots(self) -> None:
        self._check_failed_retirement(self.proxy.stop)

    def test_failed_backend_stop_retains_work_and_trust_roots(self) -> None:
        self._check_failed_retirement(self.backend.stop)


if __name__ == "__main__":
    unittest.main()
