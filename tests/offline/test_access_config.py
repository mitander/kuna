"""Check nginx configuration, fixture cleanup and redaction without starting nginx.

The protected CI job tests access through a running gateway.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock, patch

import test_access_permissions as access
from kuna_tooling import protected_access
from kuna_tooling.cli import main
from kuna_tooling.protected_access import VERIFIER_CONFIG, ProtectedNginx, render_config
from kuna_tooling.protected_client import reject_retained_credentials
from kuna_tooling.run import QualificationRun
from verification_fixture import DecisionGate


class ProfileRenderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.values = {
            "CERTIFICATE": "/private/tls.crt",
            "PRIVATE_KEY": "/private/tls.key",
            "UPSTREAM_SOCKET": "/run/kuna/http.sock",
            "OPERATOR_SOCKET": "/run/kuna/operator.sock",
            "CACHE_BIND": "127.0.0.1",
            "CACHE_PORT": "8443",
            "OPERATOR_BIND": "127.0.0.1",
            "OPERATOR_PORT": "9443",
            "CHECK_SOCKET": "/private/verifier/check.sock",
            "CACHE_ACCOUNTS": "/private/cache.htpasswd",
            "WRITER_ACCOUNTS": "/private/writers.htpasswd",
            "OPERATOR_ACCOUNTS": "/private/operators.htpasswd",
        }

    def test_rendering_substitutes_literal_values_not_nginx_variables(self) -> None:
        rendered = render_config(self.values)
        self.assertNotIn("@@", rendered)
        self.assertIn("listen 127.0.0.1:8443 ssl;", rendered)
        self.assertIn("listen 127.0.0.1:9443 ssl;", rendered)
        self.assertIn('server "unix:/run/kuna/http.sock";', rendered)
        self.assertIn('server "unix:/run/kuna/operator.sock";', rendered)
        self.assertIn("proxy_pass http://kuna_operator;", rendered)
        self.assertIn("map $request_uri $cache_route", rendered)
        self.assertNotIn("auth_basic", rendered)
        self.assertEqual(rendered.count("auth_request /verify;"), 2)
        self.assertIn('server "unix:/private/verifier/check.sock" max_conns=4;', rendered)
        self.assertIn('server "unix:/private/verifier/check.sock" max_conns=1;', rendered)
        verifier = render_config(self.values, VERIFIER_CONFIG)
        self.assertIn("auth_basic_user_file $cache_accounts;", verifier)
        self.assertIn('listen "unix:/private/verifier/check.sock" backlog=5;', verifier)
        self.assertNotIn("proxy_pass", verifier)

    def test_profile_explicitly_closes_downstream_and_upstream_connections(self) -> None:
        rendered = render_config(self.values)
        self.assertIn("keepalive_timeout 0;", rendered)
        self.assertIn("proxy_set_header Connection close;", rendered)

    def test_missing_values_fail_instead_of_leaving_a_partial_profile(self) -> None:
        del self.values["UPSTREAM_SOCKET"]
        with self.assertRaisesRegex(ValueError, "missing"):
            render_config(self.values)

    def test_values_cannot_inject_config_syntax_or_variable_expansion(self) -> None:
        for value in (
            "",
            "../file with spaces",
            "x\ninclude evil;",
            "$request_uri",
            'x";',
            "x\\y",
            "café",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "unsafe"):
                render_config({**self.values, "CERTIFICATE": value})


class GuestProxyRecipeTests(unittest.TestCase):
    def test_account_files_separate_reader_writer_and_operator(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = {
                "CACHE_ACCOUNTS": root / "cache",
                "WRITER_ACCOUNTS": root / "writers",
                "OPERATOR_ACCOUNTS": root / "operators",
            }

            access.write_account_files(paths, {"reader": "r\n", "writer": "w\n", "operator": "o\n"})

            self.assertEqual((root / "cache").read_bytes(), b"r\nw\n")
            self.assertEqual((root / "writers").read_bytes(), b"w\n")
            self.assertEqual((root / "operators").read_bytes(), b"o\n")

    def test_supplied_profile_keeps_literal_variables_and_uses_each_guest_path(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "transferred.conf"
            profile.write_text(
                "$host @@CACHE_BIND@@:@@CACHE_PORT@@ @@OPERATOR_BIND@@:@@OPERATOR_PORT@@\n"
                "@@CERTIFICATE@@ @@PRIVATE_KEY@@ @@UPSTREAM_SOCKET@@ @@OPERATOR_SOCKET@@\n"
                "@@CACHE_ACCOUNTS@@ @@WRITER_ACCOUNTS@@ @@OPERATOR_ACCOUNTS@@\n"
            )

            def render() -> str:
                return access.render_proxy_profile(
                    profile,
                    certificate=Path("/cert"),
                    key=Path("/key"),
                    endpoint=Path("/data"),
                    operator_endpoint=Path("/inspect"),
                    cache_port=18765,
                    operator_port=19876,
                    account_paths={
                        "CACHE_ACCOUNTS": Path("/c"),
                        "WRITER_ACCOUNTS": Path("/w"),
                        "OPERATOR_ACCOUNTS": Path("/o"),
                    },
                )

            self.assertEqual(
                render(),
                "$host 127.0.0.1:18765 127.0.0.1:19876\n/cert /key /data /inspect\n/c /w /o\n",
            )
            profile.write_text("@@UNKNOWN@@")
            with self.assertRaisesRegex(RuntimeError, "unresolved proxy placeholder"):
                render()


class ProtectedWorkspaceTests(unittest.TestCase):
    def test_decision_relay_does_not_wait_for_a_gateway_before_verifier_readiness(self) -> None:
        proxy = Mock(spec=ProtectedNginx)
        proxy.start.side_effect = RuntimeError("verifier not ready")
        with (
            ExitStack() as stack,
            patch("verification_fixture.listener"),
            patch("verification_fixture.ThreadPoolExecutor") as pool,
            self.assertRaisesRegex(RuntimeError, "verifier not ready"),
        ):
            DecisionGate(stack, Path("/fixture"), proxy).start()
        pool.return_value.__enter__.return_value.submit.assert_not_called()

    def test_custom_gateway_keeps_shared_log_private_even_if_verifier_startup_fails(self) -> None:
        def launch(*_args: object, stdout: BinaryIO, **_kwargs: object) -> Mock:
            stdout.write(b"private startup message\n")
            child = Mock()
            child.poll.return_value = None
            child.wait.return_value = 0
            return child

        roles = ("CACHE_ACCOUNTS", "WRITER_ACCOUNTS", "OPERATOR_ACCOUNTS")
        for ready in (False, True):
            with (
                self.subTest(ready=ready),
                tempfile.TemporaryDirectory() as directory,
                patch.dict(os.environ, KUNA_ACCESS_RESULTS=directory, HTPASSWD_BINARY="unused"),
                patch.object(protected_access, "unused_port", return_value=9443),
                patch.object(protected_access, "subprocess") as commands,
                patch.object(ProtectedNginx, "_prepare_tls", return_value=("cert", "key")),
                patch.object(
                    ProtectedNginx, "_write_role_files", return_value={r: r for r in roles}
                ),
                patch.object(protected_access, "_wait_for_verifier") as challenge,
                patch.object(ProtectedNginx, "connection") as connection,
            ):
                root = Path(directory)
                proxy = ProtectedNginx(Path("nginx"), root / "data", workspace=root)
                commands.run.return_value = Mock(
                    stdout="", stderr=protected_access.VERSION, returncode=0
                )
                commands.Popen.side_effect = launch
                connection.return_value.getresponse.return_value.status = 401
                if not ready:
                    challenge.side_effect = RuntimeError("verifier not ready")
                try:
                    with (
                        nullcontext()
                        if ready
                        else self.assertRaisesRegex(RuntimeError, "verifier not ready")
                    ):
                        proxy.start(configure_gateway=lambda config: config + "# diagnostic")
                finally:
                    proxy.stop()
                self.assertNotIn("# diagnostic", (root / "verifier/nginx.conf").read_text())
                if ready:
                    self.assertIn("# diagnostic", (root / "nginx.conf").read_text())
                else:
                    self.assertFalse((root / "nginx.conf").exists())
                self.assertFalse((root / "proxy-logs").exists())

    def test_proxy_does_not_remove_its_callers_dependent_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("kuna_tooling.protected_access.unused_port", return_value=12345):
                proxy = ProtectedNginx(Path("/fixture/nginx"), root / "http.sock", workspace=root)
            marker = root / "ca.pem"
            marker.write_bytes(b"fixture trust root")

            proxy.stop()

            self.assertEqual(marker.read_bytes(), b"fixture trust root")

    def test_proxy_retains_its_own_workspace_until_process_reaping_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "proxy"
            root.mkdir()
            with patch("kuna_tooling.protected_access.unused_port", return_value=12345):
                proxy = ProtectedNginx(Path("/fixture/nginx"), root / "http.sock")
            proxy.directory = root
            process = Mock()
            proxy.process = process

            process.wait.side_effect = subprocess.TimeoutExpired("nginx", 5)
            with self.assertRaises(subprocess.TimeoutExpired):
                proxy.stop()
            self.assertTrue(root.is_dir())
            self.assertIs(proxy.process, process)

            process.wait.side_effect = None
            process.wait.return_value = 0
            proxy.stop()
            self.assertFalse(root.exists())
            self.assertIsNone(proxy.process)

    def test_either_unconfirmed_child_retains_only_its_handle_and_the_shared_log(self) -> None:
        for stuck in ("process", "verifier"):
            with self.subTest(stuck=stuck), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with patch("kuna_tooling.protected_access.unused_port", return_value=12345):
                    proxy = ProtectedNginx(
                        Path("/fixture/nginx"), root / "http.sock", workspace=root
                    )
                log = proxy.log = tempfile.TemporaryFile()
                gateway = proxy.process = Mock()
                verifier = proxy.verifier = Mock()
                gateway.wait.return_value = verifier.wait.return_value = 0
                getattr(proxy, stuck).wait.side_effect = [OSError("wait"), 0]
                with self.assertRaises(OSError):
                    proxy.stop()
                self.assertFalse(log.closed)
                self.assertEqual(proxy.process is gateway, stuck == "process")
                self.assertEqual(proxy.verifier is verifier, stuck == "verifier")
                proxy.stop()
                self.assertTrue(log.closed)

    def test_unconfirmed_wait_preserves_the_other_childs_exit_status(self) -> None:
        with patch("kuna_tooling.protected_access.unused_port", return_value=12345):
            proxy = ProtectedNginx(Path("/fixture/nginx"), Path("/data"))
        gateway = proxy.process = Mock()
        verifier = proxy.verifier = Mock()
        gateway.wait.return_value = 2
        verifier.wait.side_effect = [OSError("wait"), 0]

        with self.assertRaisesRegex(OSError, "wait") as failure:
            proxy.stop()
        self.assertIn("gateway exited with status 2", str(failure.exception.__cause__))
        self.assertIsNone(proxy.process)
        self.assertIs(proxy.verifier, verifier)

        proxy.stop()
        gateway.wait.assert_called_once()
        self.assertIsNone(proxy.verifier)

    def test_nonzero_exits_are_reported_after_both_children_are_reaped(self) -> None:
        with patch("kuna_tooling.protected_access.unused_port", return_value=12345):
            proxy = ProtectedNginx(Path("/fixture/nginx"), Path("/data"))
        gateway = proxy.process = Mock()
        verifier = proxy.verifier = Mock()
        gateway.wait.return_value = 2
        verifier.wait.return_value = 3
        with self.assertRaisesRegex(RuntimeError, "gateway.*2.*verifier.*3"):
            proxy.stop()
        self.assertIsNone(proxy.process)
        self.assertIsNone(proxy.verifier)

    def test_existing_proxy_workspace_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "keep"
            marker.write_bytes(b"retained")
            with self.assertRaisesRegex(ValueError, "workspace must be empty"):
                ProtectedNginx(Path("/fixture/nginx"), root / "http.sock", workspace=root)
            self.assertEqual(marker.read_bytes(), b"retained")


class CredentialEvidenceTests(unittest.TestCase):
    def test_leaked_secrets_fail_and_leave_redacted_evidence_not_raw_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            log = evidence / "client.log"
            log.write_bytes(b"before synthetic-password after")
            with self.assertRaisesRegex(RuntimeError, "redacted"):
                reject_retained_credentials(evidence, ["synthetic-password"])
            self.assertEqual(log.read_bytes(), b"before [REDACTED FIXTURE SECRET] after")

    def test_saturation_never_copies_raw_inspection_into_results_or_phase_log(self) -> None:
        root = Path(__file__).resolve().parents[2]
        fixture = root / "tests/fixtures/saturated_inspection.py"
        sentinel = "synthetic-inspection-secret"
        for control, failure in (
            ("unchanged", None),
            ("escaped-value", "protected inspection contained sensitive data"),
            ("escaped-key", "protected inspection contained sensitive data"),
            ("changed-core", "operator changed core"),
            ("changed-upload", "operator changed private uploads"),
        ):
            with self.subTest(control=control), tempfile.TemporaryDirectory() as directory:
                artifacts = Path(directory)
                output = artifacts / "transport"
                qualification = QualificationRun(root, artifacts, "protected")

                with (
                    redirect_stdout(io.StringIO()),
                    self.assertRaises(subprocess.CalledProcessError) if failure else nullcontext(),
                ):
                    qualification.phase(
                        "protected-transport",
                        [sys.executable, str(fixture)],
                        environment={
                            "INSPECTION_CONTROL": control,
                            "SENTINEL": sentinel,
                            "KUNA_ACCESS_RESULTS": str(output),
                            # Only hashed by the observation writer. Neither is executed.
                            "KUNA_BINARY": str(fixture),
                            "NGINX_BINARY": str(fixture),
                        },
                    )

                (result_path,) = output.glob("*.json")
                result = result_path.read_text()
                phase_log = (artifacts / "protected-transport.log").read_text()
                self.assertNotIn(sentinel, result)
                self.assertNotIn(sentinel, phase_log)
                record = json.loads(result)
                self.assertEqual(record["test"], "Synthetic.saturation")
                if failure:
                    self.assertIn(failure, phase_log.splitlines()[-1])
                else:
                    measured = record["measurements"]
                    self.assertNotIn("capture", measured)
                    self.assertEqual(measured["data_slots"], 16)
                    self.assertEqual(measured["credits_available"], 8)
                    self.assertEqual(measured["reserved_bytes"], 800)
                    self.assertEqual(measured["operator_connections_max"], 2)
                    self.assertEqual(measured["response_bound_seconds"], 2)
                    self.assertLess(measured["saturated_seconds"], 2)

    def test_command_failure_does_not_copy_protected_output_into_phase_log(self) -> None:
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory)
            evidence = artifacts / "protected-client"

            def exercise(qualification: QualificationRun) -> None:
                qualification.phase(
                    "protected-client",
                    [sys.executable, str(root / "tests/fixtures/protected_command_failure.py")],
                    evidence=evidence,
                    environment={
                        "SENTINEL": "synthetic-test-password",
                        "SCCACHE_BINARY": "/fixture/sccache",
                    },
                )

            console = io.StringIO()
            with (
                patch.object(QualificationRun, "execute", exercise),
                patch("kuna_tooling.cli.platform.system", return_value="Linux"),
                patch("kuna_tooling.cli.platform.machine", return_value="x86_64"),
                redirect_stdout(console),
                redirect_stderr(console),
            ):
                self.assertEqual(main(["qualify", "protected", "--output", directory]), 1)

            self.assertNotIn("synthetic-test-password", console.getvalue())
            summary = json.loads((artifacts / "summary.json").read_text())
            self.assertEqual(summary["status"], "failed")
            self.assertIn("non-zero exit status", summary["error"])

            phase_log = (artifacts / "protected-client.log").read_text()
            self.assertIn("compile exited with status 7", phase_log)
            self.assertIn("saved    stats  exit 0", phase_log)
            self.assertIn("REDACTED", (evidence / "results.json").read_text())
            self.assertIn("REDACTED", (evidence / "compile.log").read_text())
            for path in artifacts.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"synthetic-test-password", path.read_bytes(), path)

    def test_clean_evidence_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            log = evidence / "client.log"
            log.write_bytes(b"ordinary observation")
            reject_retained_credentials(evidence, ["synthetic-password"])
            self.assertEqual(log.read_bytes(), b"ordinary observation")


if __name__ == "__main__":
    unittest.main()
