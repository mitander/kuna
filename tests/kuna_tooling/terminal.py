"""Plain progress and diagnostics, separate from retained evidence and machine output."""

import argparse
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from typing import Literal, NoReturn, TextIO

_State = Literal["running", "passed", "failed", "skipped", "saved"]


def printable(value: str | Path) -> str:
    """Keep external text on one line without interpreting terminal controls."""
    text = str(value)
    return text if not text or text.isprintable() else ascii(text)


def event(stream: TextIO, state: _State, name: str, *details: str) -> None:
    """Write one progress row immediately."""
    try:
        print(
            f"{state:<7}",
            printable(name),
            *map(printable, details),
            sep="  ",
            file=stream,
            flush=True,
        )
    except (OSError, ValueError):
        # A closed progress stream must not replace the error unwinding a failed phase.
        if state != "failed":
            raise


def failure(
    stream: TextIO,
    name: str,
    reason: str | BaseException,
    *,
    evidence: Path | None = None,
    usage: str = "",
) -> None:
    """Keep the cause and evidence together. Never echo a subprocess's argument list."""
    if isinstance(reason, subprocess.CalledProcessError):
        code = reason.returncode
        reason = (
            f"Command exited with status {code}."
            if code >= 0
            else f"Command killed by signal {-code}."
        )
    elif isinstance(reason, subprocess.TimeoutExpired):
        reason = f"Command timed out after {reason.timeout} s."
    elif isinstance(reason, BaseException):
        reason = str(reason) or type(reason).__name__
    event(stream, "failed", name)
    try:
        print(f"  {printable(reason)}", file=stream, flush=True)
        if evidence is not None:
            print(f"  see {printable(evidence)}", file=stream, flush=True)
        if usage:
            print(usage, end="", file=stream, flush=True)
    except (OSError, ValueError) as error:
        # Python retries a buffered stderr at shutdown and changes the exit status to 120.
        if isinstance(error, BrokenPipeError) and stream is sys.__stderr__:
            with suppress(OSError):
                stream.close()


class CommandParser(argparse.ArgumentParser):
    """Report the reason before argparse's usage hint, keeping its exit status."""

    def error(self, message: str) -> NoReturn:
        failure(sys.stderr, self.prog, message, usage=self.format_usage())
        self.exit(2)
