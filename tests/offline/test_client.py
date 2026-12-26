"""Check compiler inputs, interrupted uploads and the reader's retirement boundary.

The Linux suites run the build and repair sequences. Bad build records and request histories go
directly to the independent checks in test_client_evidence.
"""

import hashlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.client.compiler_probe import CompilerProbe
from kuna_tooling.client.fixture import ClientFixture
from kuna_tooling.client.journey import ClientSuite, run
from kuna_tooling.client.records import ProbeResult
from kuna_tooling.client.ripgrep import RipgrepWorkload, artifact_manifest
from kuna_tooling.protected_client import run as protected_run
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
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_command_uses_the_workers_checkout_and_propagates_failure(self) -> None:
        source = self.root / "checkout"
        source.mkdir()
        with patch.dict(
            os.environ,
            SCCACHE_BINARY="/fixture/sccache",
            RUSTC_WRAPPER="x",
            RUSTC_WORKSPACE_WRAPPER="y",
        ):
            fixture = ClientFixture(self.root, self.root, source_root=source)
        self.addCleanup(fixture.close)
        for wrapper in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
            self.assertNotIn(wrapper, fixture.session.environment())
        command = [sys.executable, "-c", "import os; print(os.getcwd()); raise SystemExit(17)"]
        with self.assertRaisesRegex(RuntimeError, "status 17"):
            fixture.session.command(command, "build")
        self.assertEqual((self.root / "build.log").read_text().strip(), str(source))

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

    def test_uncached_probe_hashes_both_compiler_outputs(self) -> None:
        outputs = {"libcache_probe.rlib": b"archive", "cache_probe.d": b"dependencies"}

        def compile_probe(arguments: list[str], _name: str, **_options: object) -> dict[str, int]:
            self.assertEqual(arguments[0], "rustc")
            for name, data in outputs.items():
                (Path(arguments[-1]) / name).write_bytes(data)
            return {"exit_code": 0}

        fixture = Mock(work=self.root, evidence=self.root)
        fixture.session.command.side_effect = compile_probe
        reference = CompilerProbe(fixture).reference()
        self.assertEqual(
            reference["artifact_manifest"],
            {name: hashlib.sha256(data).hexdigest() for name, data in outputs.items()},
        )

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

    def test_writer_cannot_return_a_reference_after_a_failed_build(self) -> None:
        builds = writer_builds()
        builds[2]["exit_code"] = 17
        with (
            patch("kuna_tooling.client.journey.Daemon"),
            patch("kuna_tooling.client.journey.RipgrepWorkload"),
            patch.object(ClientSuite, "capture"),
            self.assertRaisesRegex(ValueError, "uncached control"),
        ):
            ClientSuite(Mock(work=self.root, results=builds), backend=12345).run()

    def test_completion_requires_repair_peer_traffic_and_retirement(self) -> None:
        def clone(arguments: list[str], **_options: object) -> None:
            Path(arguments[-1]).mkdir()

        def exercise(suite: ClientSuite, _peer: ClientFixture, _evidence: Path) -> ProbeResult:
            suite.fixture.results, reference = writer_fault_history()
            (suite.fixture.evidence / "invalid-source.log").write_bytes(b"E0425")
            return reference

        for repair, peer, failure, error in (
            (repair_trace()[:-1], startup_trace(), ValueError, "repair"),
            (repair_trace(), [], ValueError, "simultaneous"),
            (repair_trace(), startup_trace(409), RuntimeError, "proxy still running"),
        ):
            evidence = self.root / error
            evidence.mkdir()
            roots = [Path(tempfile.mkdtemp(dir=self.root)) for _ in range(3)]
            writer, second = Mock(records=startup_trace() + repair), Mock(records=peer)
            if failure is RuntimeError:
                second.stop.side_effect = RuntimeError(error)
            with (
                self.subTest(error=error),
                patch.dict(os.environ, SCCACHE_BINARY="/fixture/sccache"),
                patch("kuna_tooling.client.journey.unused_port", return_value=12345),
                patch("kuna_tooling.client.journey.subprocess.run", clone),
                patch("kuna_tooling.client.fixture.TraceProxy", side_effect=[writer, second]),
                patch("kuna_tooling.resources.tempfile.mkdtemp", side_effect=map(str, roots)),
                patch("kuna_tooling.client.journey._exercise_workers", exercise),
                redirect_stderr(io.StringIO()),
                self.assertRaisesRegex(failure, error),
            ):
                run(self.root, evidence)
            self.assertFalse((evidence / "client-completed.json").exists())
            writer.stop.assert_called_once()
            second.stop.assert_called_once()
            for root in roots:
                self.assertEqual(root.exists(), failure is RuntimeError)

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

    def test_reader_requires_matching_outputs_unchanged_storage_and_retirement(self) -> None:
        store = self.root / "store"
        store.mkdir()
        value = store / ("a" * 64)
        binary = self.root / "sccache"
        binary.write_bytes(b"fixture")

        def publish(body: bytes) -> None:
            value.write_bytes(
                b"KUNA0001" + len(body).to_bytes(8, "little") + hashlib.sha256(body).digest() + body
            )

        def replace_at_close() -> None:
            publish(b"version B")

        (store / ".kuna").touch()
        for fault, failure, error in (
            ("marker", RuntimeError, "requires stored writer objects"),
            ("output", ValueError, "uncached control"),
            ("storage", RuntimeError, "changed independently observed"),
            ("reader", RuntimeError, "reader still running"),
            ("gateway", RuntimeError, "gateway still running"),
        ):
            if fault != "marker":
                publish(b"version A")
            evidence = self.root / error
            evidence.mkdir()
            roots = [Path(tempfile.mkdtemp(dir=self.root)) for _ in range(2)]
            reader = Mock(results=reader_builds())
            if fault == "output":
                reader.results[0]["binary_sha256"] = "b" * 64
            elif fault == "storage":
                reader.close.side_effect = replace_at_close
            elif fault == "reader":
                reader.close.side_effect = RuntimeError(error)
            with (
                self.subTest(error=error),
                patch.dict(os.environ, SCCACHE_BINARY=str(binary), NGINX_BINARY=str(binary)),
                patch("kuna_tooling.protected_client.ProtectedNginx") as nginx,
                patch("kuna_tooling.protected_client.measurement_identity", return_value={}),
                patch("kuna_tooling.protected_client.ClientSuite") as writer,
                patch(
                    "kuna_tooling.protected_client.ClientFixture", side_effect=[Mock(), reader]
                ) as clients,
                patch("kuna_tooling.protected_client.RipgrepWorkload"),
                patch("kuna_tooling.resources.tempfile.mkdtemp", side_effect=map(str, roots)),
                redirect_stderr(io.StringIO()),
                self.assertRaisesRegex(failure, error),
            ):
                nginx.return_value.executable = binary
                nginx.return_value.passwords = {"reader": "r", "writer": "w"}
                if fault == "gateway":
                    response = nginx.return_value.connection.return_value.getresponse.return_value
                    response.status = 200
                    response.read.return_value = b"{}"
                    nginx.return_value.stop.side_effect = RuntimeError(error)
                writer.return_value.run.return_value = build("uncached-clean")
                writer.return_value.daemon.root = store
                protected_run(evidence)
            self.assertFalse((evidence / "completed.json").exists())
            if fault == "marker":
                clients.assert_called_once()
            else:
                options = clients.call_args.kwargs
                self.assertEqual(options["webdav_credentials"], ("reader", "r"))
                self.assertIs(options["webdav_read_only"], True)
            for root in roots:
                self.assertEqual(root.exists(), fault in ("reader", "gateway"))
            writer.return_value.stop_backend.assert_called_once()
            nginx.return_value.stop.assert_called_once()
