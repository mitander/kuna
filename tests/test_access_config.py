"""Offline rendering checks. Actual access enforcement belongs to the opt-in nginx suite."""

import tempfile
import unittest
from pathlib import Path

from kuna_tooling.protected_access import render_config
from kuna_tooling.protected_client import reject_retained_credentials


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


class CredentialEvidenceTests(unittest.TestCase):
    def test_leaked_secrets_fail_and_leave_redacted_evidence_not_raw_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            log = evidence / "client.log"
            log.write_bytes(b"before synthetic-password after")
            with self.assertRaisesRegex(RuntimeError, "redacted"):
                reject_retained_credentials(evidence, ["synthetic-password"])
            self.assertEqual(log.read_bytes(), b"before [REDACTED FIXTURE SECRET] after")

    def test_clean_evidence_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = Path(directory)
            log = evidence / "client.log"
            log.write_bytes(b"ordinary observation")
            reject_retained_credentials(evidence, ["synthetic-password"])
            self.assertEqual(log.read_bytes(), b"ordinary observation")


if __name__ == "__main__":
    unittest.main()
