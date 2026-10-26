"""Select developer operations. Workload and evidence policy live in their owners."""

import argparse
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

from kuna_tooling.run import QualificationRun
from kuna_tooling.source import ROOT


def run_selected(parser: argparse.ArgumentParser, suites: list[str], output: Path) -> int:
    if len(suites) != len(set(suites)):
        parser.error("select each suite once")
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        parser.error("Linux x86-64 required")

    artifacts = output.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    if any(artifacts.iterdir()):
        parser.error("artifact directory must be empty")

    (ROOT / ".build").mkdir(exist_ok=True)
    run = QualificationRun(ROOT, artifacts, suites)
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
        print(f"FAILED: {error}. See {artifacts / 'summary.json'}", file=sys.stderr)
        return 1
    finally:
        run.summary["elapsed_seconds"] = round(time.monotonic() - run_started_at_seconds, 3)
        run.save()

    print(f"PASSED: {', '.join(suites) or 'common checks'}. See {artifacts / 'summary.json'}")
    return 0


def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    if arguments and arguments[0] == "verify":
        from kuna_tooling.verify_evidence import main as verify_main

        return verify_main(arguments[1:])

    if arguments and arguments[0] == "coverage":
        from kuna_tooling.coverage_run import main as coverage_main

        return coverage_main(arguments[1:])

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    qualify = commands.add_parser("qualify", help="common checks and selected conformance suites")
    qualify.add_argument(
        "suites", nargs="*", metavar="SUITE", help="client or reuse (omit for common checks only)"
    )
    qualify.add_argument("--output", required=True, type=Path)
    experiment = commands.add_parser("experiment", help="common checks and one complete experiment")
    experiment.add_argument(
        "suite", choices=("history", "bench", "comparison-baseline", "comparison-all")
    )
    experiment.add_argument("--output", required=True, type=Path)
    commands.add_parser("verify", help="verify retained evidence without executing it")
    commands.add_parser("coverage", help="measure tests with isolated builds and retained reports")

    args = parser.parse_args(arguments)
    selected_suites: list[str] = args.suites if args.operation == "qualify" else [args.suite]
    if args.operation == "qualify" and any(
        suite not in ("client", "reuse") for suite in selected_suites
    ):
        parser.error("qualification suites are client and reuse. Use experiment for measurements")

    return run_selected(parser, selected_suites, args.output)
