"""Protected qualification must fail rather than accept absent tools or skipped tests."""

import os
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_protected_access import main


class ProtectedEntrypointTests(unittest.TestCase):
    def test_missing_tools_fail_before_test_execution(self) -> None:
        tools = {
            "NGINX_BINARY": sys.executable,
            "HTPASSWD_BINARY": sys.executable,
            "OPENSSL_BINARY": sys.executable,
        }
        for missing in tools:
            with (
                patch.dict(
                    os.environ,
                    {name: value for name, value in tools.items() if name != missing},
                    clear=True,
                ),
                patch("test_protected_access.unittest.main") as tests,
                self.assertRaisesRegex(RuntimeError, missing),
            ):
                main()
            tests.assert_not_called()

    def test_empty_skipped_or_failed_tests_cannot_qualify(self) -> None:
        tools = dict.fromkeys(("NGINX_BINARY", "HTPASSWD_BINARY", "OPENSSL_BINARY"), sys.executable)
        for state, expected in (("passed", 0), ("empty", 1), ("skipped", 1), ("failed", 1)):
            result = unittest.TestResult()
            case = unittest.FunctionTestCase(lambda: None)
            if state != "empty":
                result.startTest(case)
            if state == "skipped":
                result.addSkip(case, "control")
            elif state == "failed":
                result.failures.append((case, "controlled failure"))
            with (
                self.subTest(state=state),
                patch.dict(os.environ, tools),
                patch(
                    "test_protected_access.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, "OpenSSL 3.5.0\n"),
                ),
                patch(
                    "test_protected_access.unittest.main",
                    return_value=SimpleNamespace(result=result),
                ),
            ):
                self.assertEqual(main(), expected)

    def test_wrong_openssl_is_not_a_skip(self) -> None:
        tools = dict.fromkeys(("NGINX_BINARY", "HTPASSWD_BINARY", "OPENSSL_BINARY"), sys.executable)
        with (
            patch.dict(os.environ, tools),
            patch(
                "test_protected_access.subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "OpenSSL 1.1.1\n"),
            ),
            patch("test_protected_access.unittest.main") as tests,
            self.assertRaisesRegex(RuntimeError, "OpenSSL 3"),
        ):
            main()
        tests.assert_not_called()
