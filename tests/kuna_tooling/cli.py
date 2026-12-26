"""Run a qualification suite or measure test coverage on Linux."""

import argparse
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from kuna_tooling import coverage_run
from kuna_tooling.run import QualificationRun, Suite
from kuna_tooling.source import ROOT
from kuna_tooling.terminal import CommandParser, event, failure


def run_selected(parser: argparse.ArgumentParser, suite: Suite | None, output: Path) -> int:
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        parser.error("Linux x86-64 required")

    artifacts = output.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    if any(artifacts.iterdir()):
        parser.error("artifact directory must be empty")

    run = QualificationRun(ROOT, artifacts, suite)
    run.environment["PATH"] = str(Path.home() / ".cargo/bin") + os.pathsep + os.environ["PATH"]
    run.save()

    run_started_at_seconds = time.monotonic()
    try:
        run.execute()
    except (
        OSError,
        subprocess.CalledProcessError,
        RuntimeError,
        KeyboardInterrupt,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as error:
        run.summary["status"] = "failed"
        run.summary["error"] = str(error)
        failure(
            sys.stderr,
            suite or "common checks",
            error,
            evidence=artifacts / "summary.json",
        )
        return 1
    finally:
        run.summary["elapsed_seconds"] = round(time.monotonic() - run_started_at_seconds, 3)
        run.save()

    event(sys.stdout, "passed", suite or "common checks", str(artifacts / "summary.json"))
    return 0


def main(arguments: list[str] | None = None) -> int:
    parser = CommandParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    qualify = commands.add_parser("qualify", help="common checks and an optional conformance suite")
    qualify.add_argument(
        "suite",
        nargs="?",
        choices=("client", "transport", "protected", "capacity"),
        metavar="SUITE",
        help="client, transport, protected (transport plus compiler) or capacity (transport plus sustained trial). Omit for common checks only.",
    )
    qualify.add_argument("--output", required=True, type=Path)
    coverage = commands.add_parser("coverage", help="generate Rust and Python HTML reports")
    coverage.add_argument("--output", type=Path, help="new or empty report directory")

    args = parser.parse_args(arguments)
    if args.command == "coverage":
        if platform.system() != "Linux":
            parser.error("coverage currently requires Linux")
        return coverage_run.run(args.output)
    return run_selected(parser, args.suite, args.output)
