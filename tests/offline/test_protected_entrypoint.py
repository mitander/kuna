"""Protected qualification must fail rather than accept absent tools or skipped tests."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_protected_access
from test_protected_access import main


class ProtectedSetupTests(unittest.TestCase):
    def test_index_refresh_is_private_and_failures_stop_provisioning(self) -> None:
        script = Path(__file__).resolve().parents[2] / "tests/setup-protected.sh"
        for failed_command, expected_calls in (
            ("update", ["update"]),
            ("download", ["update", "download"]),
        ):
            with self.subTest(failure=failed_command), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                commands = root / "commands"
                commands.mkdir()
                apt = commands / "apt-get"
                apt.write_text(
                    "#!/bin/sh\n"
                    'printf "%s\\n" "$1" >> "$CONTROL_LOG"\n'
                    'test "$1" != "$FAIL_APT" || exit 17\n'
                )
                apt.chmod(0o755)
                tools = root / "tools"
                sources = root / "distribution.sources"
                sources.write_text("Types: deb\n")
                call_log = root / "apt-calls"

                result = subprocess.run(
                    ["bash", str(script), str(tools), str(sources)],
                    env={
                        **os.environ,
                        "PATH": str(commands) + os.pathsep + os.environ["PATH"],
                        "CONTROL_LOG": str(call_log),
                        "FAIL_APT": failed_command,
                    },
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )

                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(call_log.read_text().splitlines(), expected_calls)
                self.assertEqual(
                    (tools / "apt.conf").read_text().splitlines(),
                    [
                        f'Dir::Etc::Parts "{tools}/apt/empty";',
                        'Dir::Etc::main "/dev/null";',
                        f'Dir::Etc::sourcelist "{sources}";',
                        f'Dir::Etc::sourceparts "{tools}/apt/empty";',
                        f'Dir::State::lists "{tools}/apt/lists";',
                        f'Dir::Cache "{tools}/apt/cache";',
                        'APT::Update::Error-Mode "any";',
                    ],
                )

    def test_missing_and_unsafe_sources_fail_before_creating_the_tool_root(self) -> None:
        script = Path(__file__).resolve().parents[2] / "tests/setup-protected.sh"
        with tempfile.TemporaryDirectory() as temporary:
            tools = Path(temporary) / "tools"
            for sources in ("/no/such/sources.list", '/tmp/source"; injected', "relative.sources"):
                with self.subTest(sources=sources):
                    result = subprocess.run(
                        ["bash", str(script), str(tools), sources],
                        capture_output=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(
                        result.stderr,
                        b"failed   setup-protected.sh\n  Supply a readable absolute distribution APT source-list file.\n",
                    )
                    self.assertFalse(tools.exists())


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

    def test_only_the_complete_successful_inventory_qualifies(self) -> None:
        tools = dict.fromkeys(("NGINX_BINARY", "HTPASSWD_BINARY", "OPENSSL_BINARY"), sys.executable)
        cases = test_protected_access.ProtectedAccessTests
        test_names = unittest.defaultTestLoader.getTestCaseNames(cases)
        controlled_test = "test_upstream_headers_keepalive_and_lost_reply_are_not_retried"
        for state, expected_exit_code in (
            ("passed", 0),
            ("missing", 1),
            ("added", 1),
            ("duplicate", 1),
            ("substituted", 1),
            ("skipped", 1),
            ("failed", 1),
            ("retirement-failed", 1),
        ):
            suite = unittest.TestSuite()
            for name in test_names:
                if name == controlled_test and state == "missing":
                    continue
                case = cases(name)
                method_patch = patch.object(case, name, return_value=None)
                method = method_patch.start()
                self.addCleanup(method_patch.stop)
                if name == controlled_test:
                    if state == "skipped":
                        method.side_effect = unittest.SkipTest("control")
                    elif state == "failed":
                        method.side_effect = AssertionError("control")
                    elif state == "retirement-failed":
                        case.addCleanup(self.fail, "fixture did not retire")
                    elif state == "substituted":
                        identity = patch.object(case, "id", return_value="unrelated.case")
                        identity.start()
                        self.addCleanup(identity.stop)
                suite.addTest(case)
                if name == controlled_test and state == "duplicate":
                    suite.addTest(case)

            if state == "added":
                suite.addTest(unittest.FunctionTestCase(lambda: None, description="extra case"))

            def execute(
                *,
                testRunner: unittest.TextTestRunner,
                exit: bool,
                suite: unittest.TestSuite = suite,
            ) -> SimpleNamespace:
                return SimpleNamespace(result=testRunner.run(suite))

            with (
                self.subTest(state=state),
                patch.dict(os.environ, tools),
                patch.object(cases, "__unittest_skip__", False, create=True),
                patch.object(cases, "setUp"),
                patch.object(cases, "tearDown"),
                patch(
                    "test_protected_access.subprocess.run",
                    return_value=subprocess.CompletedProcess([], 0, "OpenSSL 3.5.0\n"),
                ),
                patch(
                    "test_protected_access.unittest.main",
                    side_effect=execute,
                ),
            ):
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(output):
                    exit_code = main()
                self.assertEqual(exit_code, expected_exit_code, output.getvalue())
                if state == "passed":
                    self.assertNotIn("inventory mismatch", output.getvalue())
                else:
                    self.assertIn("protected inventory mismatch", output.getvalue())
                    category = {"duplicate": "duplicate", "added": "unexpected"}.get(
                        state, "missing"
                    )
                    self.assertIn(f"{category}: ", output.getvalue())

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
