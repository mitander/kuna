"""Run a qualification suite, benchmark the server or measure test coverage on Linux."""

import argparse
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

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
    arguments = sys.argv[1:] if arguments is None else arguments
    if arguments and arguments[0] == "coverage":
        from kuna_tooling.coverage_run import main as coverage_main

        return coverage_main(arguments[1:])

    parser = CommandParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    qualify = commands.add_parser("qualify", help="common checks and an optional conformance suite")
    qualify.add_argument(
        "suite",
        nargs="?",
        choices=("client", "transport", "protected"),
        metavar="SUITE",
        help="client, transport or protected (transport plus compiler). Omit for common checks only.",
    )
    qualify.add_argument("--output", required=True, type=Path)
    experiment = commands.add_parser("experiment", help="common checks and one complete experiment")
    experiment.add_argument("suite", choices=("bench",))
    experiment.add_argument("--output", required=True, type=Path)
    commands.add_parser("coverage", help="measure tests with isolated builds and retained reports")

    args = parser.parse_args(arguments)
    return run_selected(parser, args.suite, args.output)
