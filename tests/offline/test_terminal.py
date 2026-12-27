"""Progress must be immediate, safe to display and separate from evidence."""

import os
import subprocess
import sys
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from kuna_tooling.terminal import CommandParser, event, failure


def test_progress_flushes_one_plain_line_even_on_a_terminal() -> None:
    stream = StringIO()
    with patch.object(stream, "isatty", return_value=True), patch.object(stream, "flush") as flush:
        event(stream, "skipped", "native", "a\x1b[2J\nfailed")
        flush.assert_called_once()

    output = stream.getvalue()
    assert output.split() == ["skipped", "native", r"'a\x1b[2J\nfailed'"]
    assert len(output.splitlines()) == 1


def test_closed_stderr_preserves_usage_exit_status() -> None:
    stream = StringIO()
    stream.close()
    with redirect_stderr(stream), pytest.raises(SystemExit) as error:
        CommandParser(prog="probe").error("invalid argument")
    assert error.value.code == 2


def test_broken_stderr_preserves_exit_status_through_interpreter_shutdown() -> None:
    reader, writer = os.pipe()
    os.close(reader)
    with os.fdopen(writer, "wb") as errors:
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).parents[1] / "tooling.py"), "unknown"],
            stdout=subprocess.PIPE,
            stderr=errors,
            timeout=10,
        )
    assert result.returncode == 2
    assert result.stdout == b""


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        pytest.param(
            subprocess.CalledProcessError(7, ["secret"], b"private"), "status 7", id="exit"
        ),
        pytest.param(subprocess.CalledProcessError(-15, ["secret"]), "signal 15", id="signal"),
        pytest.param(subprocess.TimeoutExpired(["secret"], 10), "10 s", id="timeout"),
    ],
)
def test_subprocess_failure_does_not_echo_arguments_or_streams(
    error: subprocess.SubprocessError, cause: str
) -> None:
    stream = StringIO()
    failure(stream, "command", error, evidence=Path("a\n\x1b[2J/log"))

    output = stream.getvalue()
    heading, reason, path = output.splitlines()
    assert heading.split() == ["failed", "command"]
    assert cause in reason
    assert r"'a\n\x1b[2J/log'" in path
    assert "secret" not in output
    assert "private" not in output
