"""Measure existing tests with isolated builds and verify that terminated servers contributed data."""

import argparse
import fcntl
import hashlib
import json
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Literal, TypedDict

from kuna_tooling.evidence_json import array, integer, object_record, records, text
from kuna_tooling.source import ROOT, source_paths


class CoveragePhase(TypedDict):
    name: str
    command: list[str]
    log: str
    status: Literal["running", "passed", "failed"]
    elapsed_seconds: float


class CoverageIdentity(TypedDict):
    status: Literal["running", "passed", "failed"]
    platform: str
    phases: list[CoveragePhase]


class CoverageSummary(CoverageIdentity, total=False):
    source_manifest_sha256: str
    binary_sha256: str
    profiles: dict[str, int]
    error: str
    elapsed_seconds: float


def profiling_flags(system: str) -> str:
    if system == "Linux":
        # ELF continuous profiling relocates instrumented counters into the mapped profile.
        return "-C llvm-args=-runtime-counter-relocation"
    raise ValueError("coverage currently requires Linux")


def parse_environment(output: str) -> dict[str, str]:
    environment: dict[str, str] = {}
    for assignment in shlex.split(output):
        key, separator, value = assignment.partition("=")
        if not separator or re.fullmatch(r"[A-Z_][A-Z_0-9]*", key) is None:
            raise ValueError("invalid cargo-llvm-cov environment assignment")
        if key in environment:
            raise ValueError("duplicate cargo-llvm-cov environment assignment")
        environment[key] = value
    if environment.get("CARGO_LLVM_COV") != "1" or "RUSTC_WRAPPER" not in environment:
        raise ValueError("cargo-llvm-cov did not enable instrumentation")
    return environment


def executed_lines(report: object, suffix: str) -> int:
    for dataset in records(object_record(report)["data"]):
        for record in records(dataset["files"]):
            if text(record["filename"]).endswith("/" + suffix):
                lines = object_record(object_record(record["summary"])["lines"])
                covered = integer(lines["covered"])
                if covered > 0:
                    return covered
    raise ValueError(f"no executed Rust lines in {suffix}")


def check_covered_functions(output: str, markers: tuple[str, ...]) -> None:
    # llvm-profdata --covered lists only executed function names. Allocator/runtime activity alone
    # must not let a test binary with an empty test filter satisfy a test-family observation.
    for marker in markers:
        if not any(marker in name for name in output.splitlines()):
            raise ValueError(f"no executed functions matching {marker}")


def check_python_report(report: object) -> None:
    data = object_record(report)
    if object_record(data["meta"]).get("branch_coverage") is not True:
        raise ValueError("Python branch coverage was not collected")
    files = object_record(data["files"])
    for path in (
        "tests/kuna_tooling/verify_evidence.py",
        "tests/kuna_tooling/run.py",
        "tests/kuna_tooling/coverage_run.py",
    ):
        lines = array(object_record(files[path])["executed_lines"])
        if not lines or any(integer(line) <= 0 for line in lines):
            raise ValueError(f"no executed Python lines in {path}")


def source_manifest(root: Path) -> str:
    return "".join(
        f"{hashlib.sha256((root / path).read_bytes()).hexdigest()}  {path}\n"
        for path in source_paths(root)
    )


class CoverageRun:
    def __init__(self, root: Path, output: Path) -> None:
        self.root = root
        self.output = output
        self.target = root / ".build/coverage-target"
        self.llvm_cov = str(root / ".dev-tools/bin/cargo-llvm-cov")
        self.environment = dict(os.environ)
        # Coverage owns its compiler flags, wrappers and output paths. Don't inherit flags from
        # another coverage run or a compiler cache. The parent shell is unchanged.
        for key in tuple(self.environment):
            if key.startswith(("CARGO_LLVM_COV", "__CARGO_LLVM_COV", "LLVM_")) or key in (
                "RUSTC_WRAPPER",
                "RUSTC_WORKSPACE_WRAPPER",
                "CARGO_ENCODED_RUSTFLAGS",
                "RUSTDOCFLAGS",
            ):
                del self.environment[key]
        self.environment.update(
            CARGO_TARGET_DIR=str(self.target),
            CARGO_LLVM_COV_TARGET_DIR=str(self.target),
            CARGO_LLVM_COV_BUILD_DIR=str(self.target),
            CARGO_LLVM_COV_SETUP="no",
            CARGO_NET_OFFLINE="true",
            CARGO_INCREMENTAL="0",
            RUSTUP_AUTO_INSTALL="0",
            RUSTFLAGS=profiling_flags(platform.system()),
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=os.pathsep.join((str(root / ".dev-tools/coverage"), str(root / "tests"))),
            COVERAGE_FILE=str(output / "python/.coverage"),
            COVERAGE_RCFILE=str(root / ".coveragerc"),
        )
        self.summary: CoverageSummary = {
            "status": "running",
            "platform": platform.platform(),
            "phases": [],
        }

    def save(self) -> None:
        pending = self.output / "summary.pending"
        pending.write_text(json.dumps(self.summary, indent=2) + "\n")
        pending.replace(self.output / "summary.json")

    def command(
        self,
        name: str,
        arguments: list[str],
        *,
        output: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> Path:
        phase: CoveragePhase = {
            "name": name,
            "command": arguments,
            "log": name + ".log",
            "status": "running",
            "elapsed_seconds": 0,
        }
        self.summary["phases"].append(phase)
        self.save()
        print(f"+ {name}. Log: {self.output / phase['log']}", flush=True)
        started = time.monotonic()
        destination = self.output / (output or phase["log"])
        try:
            with ExitStack() as opened:
                log = opened.enter_context((self.output / phase["log"]).open("wb"))
                stdout = opened.enter_context(destination.open("wb")) if output else log
                subprocess.run(
                    arguments,
                    cwd=self.root,
                    env=environment or self.environment,
                    stdout=stdout,
                    stderr=log,
                    check=True,
                )
            phase["status"] = "passed"
        finally:
            if phase["status"] == "running":
                phase["status"] = "failed"
            phase["elapsed_seconds"] = round(time.monotonic() - started, 3)
            self.save()
        return destination

    def profile_environment(self, prefix: str, *, continuous: bool = False) -> dict[str, str]:
        environment = dict(self.environment)
        marker = "%c" if continuous else ""
        environment["LLVM_PROFILE_FILE"] = str(self.target / f"{prefix}-%p-%m{marker}.profraw")
        return environment

    def prepare(self) -> tuple[Path, str]:
        manifest = source_manifest(self.root)
        (self.output / "source-sha256.txt").write_text(manifest)
        self.summary["source_manifest_sha256"] = hashlib.sha256(manifest.encode()).hexdigest()
        self.command("rust-version", ["rustc", "-vV"])
        self.command("cargo-version", ["cargo", "-vV"])
        self.command("python-version", [sys.executable, "--version"])
        self.command("llvm-cov-version", [self.llvm_cov, "llvm-cov", "--version"])
        self.command("coverage-version", [sys.executable, "-m", "coverage", "--version"])
        library = (
            self.command("llvm-path", ["rustc", "--print", "target-libdir"]).read_text().strip()
        )
        llvm_bin = Path(library).parent / "bin"
        exported = self.command(
            "instrumentation", [self.llvm_cov, "llvm-cov", "show-env", "--no-cfg-coverage"]
        )
        self.environment.update(parse_environment(exported.read_text()))
        self.command("clean", [self.llvm_cov, "llvm-cov", "clean", "--workspace"])
        return llvm_bin, manifest

    def build_and_test(self) -> Path:
        messages = self.command(
            "build",
            [
                "cargo",
                "build",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "kuna-server",
                "--bin",
                "kuna",
                "--message-format=json-render-diagnostics",
            ],
            output="build-messages.jsonl",
            environment=self.profile_environment("build"),
        )
        binaries: list[Path] = []
        for line in messages.read_text().splitlines():
            message = object_record(json.loads(line))
            if (
                message.get("reason") == "compiler-artifact"
                and object_record(message["target"])["name"] == "kuna"
                and message.get("executable") is not None
            ):
                binaries.append(Path(text(message["executable"])))
        if len(binaries) != 1:
            raise ValueError("Cargo did not report exactly one instrumented Kuna executable")
        binary = binaries[0]
        self.summary["binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.environment["KUNA_BINARY"] = str(binary)
        self.command(
            "rust-tests",
            ["cargo", "test", "--offline", "--locked", "--release", "--workspace"],
            environment=self.profile_environment("rust"),
        )
        self.command(
            "native-tests",
            [
                "cargo",
                "test",
                "--offline",
                "--locked",
                "--release",
                "--package",
                "kuna-server",
                "native_",
                "--",
                "--ignored",
            ],
            environment=self.profile_environment("native"),
        )
        (self.output / "python").mkdir()
        self.command(
            "python-tests",
            [
                sys.executable,
                "-m",
                "coverage",
                "run",
                "--timid",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_*.py",
            ],
            environment=self.profile_environment("python", continuous=True),
        )
        return binary

    def verify_collection(self, llvm_bin: Path, binary: Path) -> None:
        observations: list[dict[str, object]] = []
        for termination in ("term", "kill"):
            result = self.command(
                "probe-" + termination,
                [sys.executable, "-m", "kuna_tooling.coverage_probe", termination],
                output=f"probe-{termination}.json",
                environment=self.profile_environment("probe-" + termination, continuous=True),
            )
            pid = integer(object_record(json.loads(result.read_text()))["pid"])
            profiles = list(self.target.glob(f"probe-{termination}-{pid}-*.profraw"))
            if len(profiles) != 1:
                raise ValueError(f"missing or ambiguous profile after {termination}")
            indexed = self.output / f"probe-{termination}.profdata"
            self.command(
                "merge-" + termination,
                [
                    str(llvm_bin / "llvm-profdata"),
                    "merge",
                    "-sparse",
                    str(profiles[0]),
                    "-o",
                    str(indexed),
                ],
            )
            exported = self.command(
                "inspect-" + termination,
                [
                    str(llvm_bin / "llvm-cov"),
                    "export",
                    str(binary),
                    "--skip-functions",
                    "--skip-expansions",
                    "--instr-profile",
                    str(indexed),
                ],
                output=f"probe-{termination}-coverage.json",
            )
            covered = executed_lines(
                json.loads(exported.read_text()), "crates/kuna-server/src/protocol.rs"
            )
            observations.append({"termination": termination, "pid": pid, "parser_lines": covered})

        counts: dict[str, int] = {}
        for prefix, markers in (
            ("rust", ("unit_", "sim_")),
            ("native", ("native_",)),
            ("python", ("protocol",)),
        ):
            profiles = sorted(self.target.glob(prefix + "-*.profraw"))
            if not profiles:
                raise ValueError(f"no {prefix} coverage profiles")
            counts[prefix] = len(profiles)
            indexed = self.output / f"{prefix}.profdata"
            self.command(
                "merge-family-" + prefix,
                [
                    str(llvm_bin / "llvm-profdata"),
                    "merge",
                    "-sparse",
                    *map(str, profiles),
                    "-o",
                    str(indexed),
                ],
            )
            covered = self.command(
                "covered-family-" + prefix,
                [str(llvm_bin / "llvm-profdata"), "show", "--covered", str(indexed)],
            )
            check_covered_functions(covered.read_text(), markers)
        self.summary["profiles"] = counts
        (self.output / "collection.json").write_text(json.dumps(observations, indent=2) + "\n")

    def reports(self) -> None:
        rust = self.output / "rust"
        self.command(
            "rust-html",
            [
                self.llvm_cov,
                "llvm-cov",
                "report",
                "--release",
                "--ignore-filename-regex",
                # Measure runtime sources, including their execution through simulation/tests.
                # LLVM's default test-file filter doesn't exclude children of native_tests/.
                r"/xtask/|/simulation(\.rs$|/)|/replay\.rs$|/native_tests/|/files/faults\.rs$",
                "--html",
                "--output-dir",
                str(rust),
            ],
        )
        python = self.output / "python"
        self.command(
            "python-html", [sys.executable, "-m", "coverage", "html", "-d", str(python / "html")]
        )
        self.command(
            "python-json",
            [sys.executable, "-m", "coverage", "json", "-o", str(python / "coverage.json")],
        )
        check_python_report(json.loads((python / "coverage.json").read_text()))
        for path in (rust / "html/index.html", python / "html/index.html"):
            if not path.is_file() or path.stat().st_size == 0:
                raise ValueError(f"missing coverage report: {path}")

    def execute(self) -> None:
        llvm_bin, manifest = self.prepare()
        binary = self.build_and_test()
        self.verify_collection(llvm_bin, binary)
        self.reports()
        if source_manifest(self.root) != manifest:
            raise ValueError("source changed during coverage collection")
        self.summary["status"] = "passed"


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="new or empty report directory")
    args = parser.parse_args(arguments)
    if platform.system() != "Linux":
        parser.error("coverage currently requires Linux")
    if args.output is None:
        parent = ROOT / ".build/coverage"
        parent.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
    else:
        output = args.output.resolve()
        if any(
            output.is_relative_to(ROOT / path)
            for path in ("tests", "crates", "xtask", ".dev-tools")
        ):
            parser.error("reports must be outside source and tool directories")
        output.mkdir(parents=True, exist_ok=True)
        if any(output.iterdir()):
            parser.error("coverage report directory must be empty")

    (ROOT / ".build").mkdir(exist_ok=True)
    run = CoverageRun(ROOT, output)
    started = time.monotonic()
    with (ROOT / ".build/coverage.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("another coverage run owns the instrumented build directory")
        try:
            run.execute()
        except (
            OSError,
            subprocess.CalledProcessError,
            ValueError,
            KeyError,
            KeyboardInterrupt,
        ) as error:
            run.summary["status"] = "failed"
            run.summary["error"] = str(error)
            print(f"FAILED: {error}. See {output / 'summary.json'}", file=sys.stderr)
            return 1
        finally:
            run.summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
            run.save()
    print(f"Rust coverage: {output / 'rust/html/index.html'}")
    print(f"Python coverage: {output / 'python/html/index.html'}")
    return 0
