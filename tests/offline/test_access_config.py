"""Offline rendering checks. Actual access enforcement belongs to the opt-in nginx suite."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from kuna_tooling.cli import main
from kuna_tooling.protected_access import ProtectedNginx, render_config
from kuna_tooling.protected_client import reject_retained_credentials
from kuna_tooling.run import QualificationRun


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
        self.assertIn("auth_basic_user_file $cache_accounts;", rendered)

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


class ProtectedWorkspaceTests(unittest.TestCase):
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
            proxy.stop()
            self.assertFalse(root.exists())
            self.assertIsNone(proxy.process)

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

    def test_command_failure_does_not_copy_protected_output_into_phase_log(self) -> None:
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            artifacts = Path(directory)
            evidence = artifacts / "protected-client"

            def exercise(run: QualificationRun) -> None:
                run.phase(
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
            self.assertIn(
                "compile exited with status 7", (artifacts / "protected-client.log").read_text()
            )
            self.assertIn("stats: exit 0", (artifacts / "protected-client.log").read_text())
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
