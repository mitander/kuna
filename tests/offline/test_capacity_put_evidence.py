"""Exercise the diagnostic nginx profile and failed capacity receipts without live services."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from collections.abc import Callable
from contextlib import ExitStack, redirect_stderr
from itertools import count
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.benchmark.capacity import fixture, put_evidence, trial
from kuna_tooling.benchmark.capacity.put_evidence import PutCapture, decode, render
from kuna_tooling.benchmark.capacity.records import Value
from kuna_tooling.http_wire import ResponseObservation
from kuna_tooling.protected_access import CONFIG, ProtectedNginx
from kuna_tooling.resources import FixtureResources

A = "a" * 64
B = "b" * 64
SEND = "sending request to upstream"
HEADER = "reading response header from upstream"


def access(key: str, *, pid: int = 42, connection: int = 5, status: int = 504) -> bytes:
    path = f"/rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key}"
    return f"{pid} {connection} {path} {status} 851 0\n".encode()


def timeout(key: str, action: str, *, pid: int = 42, connection: int = 5) -> bytes:
    return (
        f"2026/12/09 12:01:02 [error] {pid}#{pid}: *{connection} upstream timed out "
        f"(110: Connection timed out) while {action}, client: 127.0.0.1, server: _, "
        f'request: "PUT /rust-ci/v1/{key[0]}/{key[1]}/{key[2]}/{key} HTTP/1.1", '
        'upstream: "http://unix:/private.sock:", host: "unreported-host"\n'
    ).encode()


class PutEvidenceTests(unittest.TestCase):
    def test_connections_can_repeat_across_processes_and_keys_across_requests(self) -> None:
        lines = (
            access(A)
            + access(A, pid=41).replace(b" 851 0", b" 9999 -")
            + access(B, connection=6, status=201)
        )
        errors = timeout(A, HEADER, pid=41) + timeout(A, SEND)
        rows = decode(lines, errors)
        self.assertEqual(
            [
                (r["timeout_phase"], r["upstream_sent_bytes"], r["upstream_received_bytes"])
                for r in rows
            ],
            [(SEND, 851, 0), (HEADER, 9999, None), (None, 851, 0)],
        )

    def test_verifier_timeout_is_not_a_put_to_kuna(self) -> None:
        auth = timeout(A, HEADER).replace(
            b'upstream: "http://unix:/private.sock:',
            b'subrequest: "/verify", upstream: "http://unix:/verifier/check.sock:/cache',
        )
        self.assertEqual(decode(access(A), auth)[0]["timeout_phase"], "unknown")
        self.assertEqual(decode(access(A), auth + timeout(A, SEND))[0]["timeout_phase"], SEND)
        self.assertIn("log_subrequest off;", render(CONFIG.read_text()))

    def test_missing_ambiguous_or_unrecognized_action_stays_unknown(self) -> None:
        for errors in (
            b"",
            timeout(B, SEND),
            timeout(A, SEND, pid=40),
            timeout(A, SEND, connection=2),
            timeout(A, SEND) * 2,
            timeout(A, SEND) + timeout(B, HEADER),
            timeout(A, "an unfamiliar action"),
            timeout(A, "an unfamiliar action") + timeout(A, HEADER),
            timeout(A, SEND).rstrip(),
            b"untrusted prefix " + timeout(A, SEND),
        ):
            with self.subTest(errors=errors):
                self.assertEqual(decode(access(A), errors)[0]["timeout_phase"], "unknown")
        self.assertEqual(decode(access(A) * 2, timeout(A, SEND))[0]["timeout_phase"], "unknown")

    def test_profile_changes_only_logging_and_requires_an_unambiguous_template(self) -> None:
        template = CONFIG.read_text()
        before, after = template.split("    access_log off;")
        diagnostic = render(template)
        self.assertTrue(diagnostic.startswith(before) and diagnostic.endswith(after))
        self.assertIn('"~^PUT:/rust-ci/v1/([0-9a-f]/){3}[0-9a-f]{64}$" 1;', diagnostic)
        self.assertIn("$pid $connection $uri $status ", diagnostic)
        self.assertIn("$upstream_bytes_sent $upstream_bytes_received", diagnostic)
        self.assertIn("access_log trial-put.access trial_put_format if=$trial_put;", diagnostic)
        self.assertIn("error_log trial-put.error error;", diagnostic)
        for unexpected in (diagnostic, template * 2):
            with self.assertRaises(ValueError):
                render(unexpected)

    def collect(self, record: dict[str, object], rows: bytes | None, errors: bytes = b"") -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capture = PutCapture(root, record)
            capture.configure(CONFIG.read_text())
            log = root / "trial-put.access"
            if rows is None:
                log.unlink()
            else:
                log.write_bytes(rows)
            if errors:
                (root / "trial-put.error").write_bytes(errors)
            capture.collect(["private-value"])

    def test_missing_repeated_offer_does_not_discard_observed_rows(self) -> None:
        result = {"method": "PUT", "status": 201, "key": A}
        record: dict[str, object] = {
            "auxiliary": [result],
            "offered": [{"result": result}, {"submitted": None}],
        }
        self.collect(record, access(A, status=201))
        self.assertEqual(record["proxy_capture_error"], "missing PUT access records")
        self.assertTrue(record["proxy_puts"])

    def test_missing_error_responses_are_not_client_timeouts(self) -> None:
        for status in (502, 507, None):
            with self.subTest(status=status):
                record: dict[str, object] = {
                    "operations": [
                        {"method": "PUT", "key": A, "status": 201},
                        {"method": "PUT", "key": B, "status": status},
                    ]
                }
                self.collect(record, access(A, status=201))
                if status is None:
                    self.assertNotIn("proxy_capture_error", record)
                else:
                    self.assertEqual(record["proxy_capture_error"], "missing PUT access records")

    def test_missing_malformed_oversized_and_sensitive_logs_are_not_exported(self) -> None:
        for name, rows, errors in (
            ("missing", None, b""),
            ("malformed", b"partial", b""),
            ("truncated", access(A)[:-1], b""),
            ("oversized", b"x" * (4 * 1024**2 + 1), b""),
            ("sensitive", access(A), b"private-value"),
        ):
            with self.subTest(name=name):
                record: dict[str, object] = {}
                self.collect(record, rows, errors)
                self.assertIn("proxy_capture_error", record)
                self.assertNotIn("proxy_puts", record)
                self.assertNotIn("private-value", repr(record))


class CapacityReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        enter = stack.enter_context
        root = Path(enter(tempfile.TemporaryDirectory()))
        self.output = root / "results"
        self.output.mkdir()
        enter(patch.dict(os.environ, NGINX_BINARY=str(CONFIG)))

        def identity(_evidence: Path, configuration: object) -> dict[str, object]:
            return {"configuration": configuration}

        enter(patch.object(trial, "measurement_identity", identity))
        enter(patch.object(trial, "_guest_profile", return_value={}))
        enter(patch.object(trial, "resources", return_value={}))
        enter(patch.object(trial, "signal"))

        log = enter(tempfile.TemporaryFile())
        log.write(
            b"entries_max=256 disk_bytes_max=1073741824 core_pool_bytes=40320 core_pool_bytes_max=67108864\n"
        )
        log.flush()
        enter(patch.object(fixture, "Daemon")).return_value.log = log

        # Keep even the intentionally unretired fixture under the test's temporary root.
        make_directory = FixtureResources.directory

        def directory(
            resources: FixtureResources, *, prefix: str, parent: Path | None = None
        ) -> Path:
            return make_directory(resources, prefix=prefix, parent=root)

        enter(patch.object(FixtureResources, "directory", directory))
        self.configs: dict[Path, str] = {}
        enter(patch.object(fixture, "ProtectedNginx", side_effect=self.proxy))

    def tearDown(self) -> None:
        # Only the outer benchmark command can declare completion, even on a healthy trial.
        self.assertFalse((self.output / "benchmark-completed.json").exists())

    def proxy(self, *_args: object, workspace: Path, **_kwargs: object) -> Mock:
        def start(*, configure_gateway: Callable[[str], str] | None = None) -> None:
            # Distinguish this window's config digest from a hash of the shared template.
            config = f"# {workspace.name}\n" + CONFIG.read_text()
            self.configs[workspace] = configure_gateway(config) if configure_gateway else config

        self.workspace = workspace
        self.gateway = Mock(spec=ProtectedNginx)
        self.gateway.start.side_effect = start
        self.gateway.sensitive_values.return_value = ["private-value"]
        return self.gateway

    def test_lead_in_504_is_saved_before_failure_propagates(self) -> None:
        self.check_timeout("multi-victim", "operations", 230, 20230, SEND)

    def test_byte_population_504_is_saved_in_its_own_window(self) -> None:
        with patch.object(trial, "multi_victim", self.serve):
            self.check_timeout("0-byte", "auxiliary", 43, 43, HEADER)

    def check_timeout(self, name: str, field: str, index: int, value: int, action: str) -> None:
        key = hashlib.sha256(f"standalone-v1/{value}".encode()).hexdigest()

        def populate(window: fixture.Window, seed: list[Value]) -> None:
            self.assertIn("access_log trial-put.access", self.configs[self.workspace])
            log = self.workspace / "trial-put.access"
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            self.assertEqual(seed[index].key, key)
            self.gateway.stop.side_effect = retire
            window.batch([("PUT", seed[index])], 1)

        def finish_access(_delay: float) -> None:
            self.gateway.stop.assert_not_called()
            (self.workspace / "trial-put.access").write_bytes(access(key))

        def retire() -> None:
            (self.workspace / "trial-put.error").write_bytes(timeout(key, action))

        with (
            patch.object(trial, "populate", populate),
            patch.object(
                fixture,
                "request_with_deadline",
                return_value=ResponseObservation(504, 160, bytes(32)),
            ),
            patch.object(put_evidence, "time") as clock,
            self.assertRaisesRegex(RuntimeError, "required successful work"),
        ):
            clock.monotonic.side_effect = count(step=0.25)
            clock.sleep.side_effect = finish_access
            trial.capacity(self.output, diagnose_puts=True)

        saved = json.loads((self.output / f"capacity-{name}.json").read_bytes())
        self.assertEqual(saved["failure"], "RuntimeError")
        self.assertNotIn("retired", saved)
        self.assertTrue(saved["proxy_capture_retired"])
        self.assertNotIn("proxy_capture_error", saved)
        self.assertEqual(saved[field][0]["status"], 504)
        self.assertEqual(
            saved["diagnostic_config_sha256"],
            hashlib.sha256(self.configs[self.workspace].encode()).hexdigest(),
        )
        self.assertEqual(
            saved["proxy_puts"],
            [
                {
                    "key": key,
                    "nginx_pid": 42,
                    "connection": 5,
                    "status": 504,
                    "upstream_sent_bytes": 851,
                    "upstream_received_bytes": 0,
                    "timeout_phase": action,
                }
            ],
        )
        self.assertNotIn("unreported-host", str(saved))
        self.assertNotIn("private.sock", str(saved))
        self.assertFalse(any(path.exists() for path in self.configs))

    def test_missing_split_put_504_cannot_hide_behind_successful_seed_rows(self) -> None:
        def populate(window: fixture.Window, seed: list[Value]) -> None:
            window.batch([("PUT", seed[0])], 1)
            (self.workspace / "trial-put.access").write_bytes(access(seed[0].key, status=201))

        full = {"metadata_records": 256, "charged_bytes": 1024**3}
        with (
            patch.object(trial, "populate", populate),
            patch.object(trial, "quiet"),
            patch.object(trial, "require_store", return_value=full),
            patch.object(trial, "_check_reservation"),
            patch.object(
                fixture,
                "request_with_deadline",
                return_value=ResponseObservation(201, 0, hashlib.sha256(b"").digest()),
            ),
            patch.object(trial, "bounded_connection") as bounded,
            patch.object(put_evidence, "time") as clock,
            self.assertRaisesRegex(ValueError, "multi-victim PUT failed"),
        ):
            clock.monotonic.side_effect = count(step=0.25)
            conn = bounded.return_value.__enter__.return_value
            conn.getresponse.return_value.__enter__.return_value.status = 504
            trial.capacity(self.output, diagnose_puts=True)

        # The existing 201 must not end the wait for the missing 504.
        clock.sleep.assert_called()
        saved = json.loads((self.output / "capacity-multi-victim.json").read_bytes())
        self.assertEqual(
            saved["split_put"],
            {
                "method": "PUT",
                "key": hashlib.sha256(b"standalone-v1/21000").hexdigest(),
                "status": 504,
            },
        )
        self.assertEqual([row["status"] for row in saved["proxy_puts"]], [201])
        self.assertEqual(saved["proxy_capture_error"], "missing PUT access records")
        self.assertEqual(saved["failure"], "ValueError")

    def serve(self, *_args: object, **_kwargs: object) -> None:
        log = self.workspace / "trial-put.access"
        log.write_bytes(access(A, connection=len(self.configs), status=201))

    def test_diagnostics_cover_the_lead_in_and_six_separate_windows(self) -> None:
        with (
            patch.object(trial, "multi_victim", self.serve),
            patch.object(trial, "trial", self.serve),
        ):
            trial.capacity(self.output, diagnose_puts=True)

        names = ["multi-victim", "0-byte", "0-entry", "1-byte", "1-entry", "2-byte", "2-entry"]
        self.assertEqual(len(self.configs), len(names))
        for connection, name in enumerate(names, 1):
            saved = json.loads((self.output / f"capacity-{name}.json").read_bytes())
            self.assertTrue(saved["retired"])
            self.assertEqual([row["connection"] for row in saved["proxy_puts"]], [connection])
        identity = json.loads((self.output / "capacity-identity.json").read_bytes())
        self.assertTrue(identity["configuration"]["put_diagnostics"])
        self.assertFalse(any(path.exists() for path in self.configs))

    def test_ordinary_capacity_keeps_logging_off(self) -> None:
        with patch.object(trial, "multi_victim"), patch.object(trial, "trial"):
            trial.capacity(self.output)
        self.assertEqual(len(self.configs), 7)
        for config in self.configs.values():
            self.assertIn("access_log off;", config)
            self.assertNotIn("trial-put", config)
        identity = json.loads((self.output / "capacity-identity.json").read_bytes())
        self.assertNotIn("put_diagnostics", identity["configuration"])
        saved = json.loads((self.output / "capacity-multi-victim.json").read_bytes())
        self.assertNotIn("proxy_puts", saved)

    def test_missing_logs_fail_the_trial_but_do_not_mask_workload_failures(self) -> None:
        with (
            patch.object(trial, "multi_victim"),
            self.assertRaisesRegex(ValueError, "incomplete nginx"),
        ):
            trial.capacity(self.output, diagnose_puts=True)
        saved = json.loads((self.output / "capacity-multi-victim.json").read_bytes())
        self.assertEqual(saved["failure"], "ValueError")
        self.assertEqual(saved["proxy_capture_error"], "missing PUT access records")

        def fail(
            _daemon: object,
            _proxy: object,
            _deadline: float,
            record: dict[str, object],
            *,
            diagnose_puts: bool,
        ) -> None:
            record["operations"] = [{"method": "PUT", "status": 504}]
            (self.workspace / "trial-put.access").unlink()
            raise RuntimeError("primary failure")

        with (
            patch.object(trial, "multi_victim", fail),
            self.assertRaisesRegex(RuntimeError, "primary failure"),
        ):
            trial.capacity(self.output, diagnose_puts=True)
        saved = json.loads((self.output / "capacity-multi-victim.json").read_bytes())
        self.assertEqual(saved["failure"], "RuntimeError")
        self.assertEqual(saved["proxy_capture_error"], "FileNotFoundError")

    def test_unreaped_proxy_keeps_logs_private_and_uncollected(self) -> None:
        def fail_stop(*_args: object, **_kwargs: object) -> None:
            self.gateway.stop.side_effect = OSError("unconfirmed exit")

        with (
            patch.object(trial, "multi_victim", fail_stop),
            patch.object(PutCapture, "collect") as collect,
            redirect_stderr(io.StringIO()),
            self.assertRaisesRegex(OSError, "unconfirmed exit"),
        ):
            trial.capacity(self.output, diagnose_puts=True)
        collect.assert_not_called()
        saved = json.loads((self.output / "capacity-multi-victim.json").read_bytes())
        self.assertEqual(saved["proxy_capture_error"], "proxy retirement unconfirmed")
        self.assertNotIn("proxy_capture_retired", saved)
        self.assertTrue((self.workspace / "trial-put.access").exists())
        self.assertNotIn("retired", saved)
        self.assertNotIn("proxy_puts", saved)
