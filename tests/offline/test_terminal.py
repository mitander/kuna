"""Progress must be immediate, safe to display and separate from evidence."""

import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from kuna_tooling.terminal import CommandParser, event, failure


class TerminalTests(unittest.TestCase):
    def test_progress_flushes_one_plain_line_even_on_a_terminal(self) -> None:
        stream = StringIO()
        with (
            patch.object(stream, "isatty", return_value=True),
            patch.object(stream, "flush") as flush,
        ):
            event(stream, "skipped", "native", "a\x1b[2J\nfailed")
            flush.assert_called_once()
        self.assertEqual(stream.getvalue().split(), ["skipped", "native", r"'a\x1b[2J\nfailed'"])
        self.assertEqual(len(stream.getvalue().splitlines()), 1)

    def test_closed_stderr_preserves_usage_exit_status(self) -> None:
        stream = StringIO()
        stream.close()
        with redirect_stderr(stream), self.assertRaises(SystemExit) as error:
            CommandParser(prog="probe").error("invalid argument")
        self.assertEqual(error.exception.code, 2)

    def test_broken_stderr_preserves_exit_status_through_interpreter_shutdown(self) -> None:
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as errors:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).parents[1] / "tooling.py"), "unknown"],
                stdout=subprocess.PIPE,
                stderr=errors,
                timeout=10,
            )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")

    def test_subprocess_failure_does_not_echo_arguments_or_streams(self) -> None:
        for error, cause in (
            (subprocess.CalledProcessError(7, ["secret"], b"private"), "status 7"),
            (subprocess.CalledProcessError(-15, ["secret"]), "signal 15"),
            (subprocess.TimeoutExpired(["secret"], 10), "10 s"),
        ):
            stream = StringIO()
            failure(stream, "command", error, evidence=Path("a\n\x1b[2J/log"))
            heading, reason, path = stream.getvalue().splitlines()
            self.assertEqual(heading.split(), ["failed", "command"])
            self.assertIn(cause, reason)
            self.assertIn(r"'a\n\x1b[2J/log'", path)
            self.assertNotRegex(stream.getvalue(), "secret|private")
