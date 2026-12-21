"""Measure existing tests with isolated builds and verify that terminated servers contributed data."""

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
from kuna_tooling.source import ROOT, source_manifest
from kuna_tooling.terminal import CommandParser, event, failure, printable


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


class _TerminationObservation(TypedDict):
    termination: str
    pid: int
    parser_lines: int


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
        for file_record in records(dataset["files"]):
            if text(file_record["filename"]).endswith("/" + suffix):
                summary = object_record(file_record["summary"])
                lines = object_record(summary["lines"])
                covered_line_count = integer(lines["covered"])
                if covered_line_count > 0:
                    return covered_line_count
    raise ValueError(f"no executed Rust lines in {suffix}")


def check_covered_functions(output: str, functions: tuple[str, ...]) -> None:
    # llvm-profdata --covered prints mangled names. For these ASCII paths, Rust's v0 symbols end
    # in length-prefixed identifiers. Ignore the crate hash, not the end of the function name.
    names = output.splitlines()
    for function in functions:
        suffix = "".join(f"{len(part)}{part}" for part in function.split("::"))
        if not any(name.endswith(suffix) for name in names):
            raise ValueError(f"no executed functions matching {function}")


def check_python_report(report: object) -> None:
    report_record = object_record(report)
    if object_record(report_record["meta"]).get("branch_coverage") is not True:
        raise ValueError("Python branch coverage was not collected")

    files = object_record(report_record["files"])
    for path in (
        "tests/kuna_tooling/verify_evidence.py",
        "tests/kuna_tooling/run.py",
        "tests/kuna_tooling/coverage_run.py",
    ):
        line_numbers = array(object_record(files[path])["executed_lines"])
        if not line_numbers or any(integer(line_number) <= 0 for line_number in line_numbers):
            raise ValueError(f"no executed Python lines in {path}")


class CoverageRun:
    def __init__(self, root: Path, output: Path) -> None:
        self.root = root
        self.output = output
        self.instrumented_target_dir = root / ".build/coverage-target"
        self.llvm_cov = str(root / ".dev-tools/bin/cargo-llvm-cov")

        # Coverage owns its compiler flags, wrappers and output paths. Don't inherit flags from
        # another coverage run or a compiler cache. The parent shell is unchanged.
        self.environment = dict(os.environ)
        for key in tuple(self.environment):
            if key.startswith(("CARGO_LLVM_COV", "__CARGO_LLVM_COV", "LLVM_")) or key in (
                "RUSTC_WRAPPER",
                "RUSTC_WORKSPACE_WRAPPER",
                "CARGO_ENCODED_RUSTFLAGS",
                "RUSTDOCFLAGS",
            ):
                del self.environment[key]
        self.environment.update(
            CARGO_TARGET_DIR=str(self.instrumented_target_dir),
            CARGO_LLVM_COV_TARGET_DIR=str(self.instrumented_target_dir),
            CARGO_LLVM_COV_BUILD_DIR=str(self.instrumented_target_dir),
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
        log_path = self.output / phase["log"]
        event(sys.stdout, "running", name, str(log_path))
        phase_started_at_seconds = time.monotonic()
        stdout_path = self.output / output if output else log_path

        try:
            with ExitStack() as command_files:
                log = command_files.enter_context(log_path.open("wb"))
                stdout = command_files.enter_context(stdout_path.open("wb")) if output else log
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
            phase["elapsed_seconds"] = round(time.monotonic() - phase_started_at_seconds, 3)
            self.save()
            event(sys.stdout, phase["status"], name, f"{phase['elapsed_seconds']:.3f}s")
        return stdout_path

    def profile_environment(self, prefix: str, *, continuous: bool = False) -> dict[str, str]:
        environment = dict(self.environment)
        continuous_marker = "%c" if continuous else ""
        profile_pattern = f"{prefix}-%p-%m{continuous_marker}.profraw"
        environment["LLVM_PROFILE_FILE"] = str(self.instrumented_target_dir / profile_pattern)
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
        rust_libdir_path = self.command("llvm-path", ["rustc", "--print", "target-libdir"])
        llvm_bin = Path(rust_libdir_path.read_text().strip()).parent / "bin"

        instrumentation_path = self.command(
            "instrumentation", [self.llvm_cov, "llvm-cov", "show-env", "--no-cfg-coverage"]
        )
        self.environment.update(parse_environment(instrumentation_path.read_text()))
        # Raw profiles share the instrumented target; clean it under the coverage lock.
        self.command("clean", [self.llvm_cov, "llvm-cov", "clean", "--workspace"])
        return llvm_bin, manifest

    def _build_instrumented_binary(self) -> Path:
        messages_path = self.command(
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
        for line in messages_path.read_text().splitlines():
            message = object_record(json.loads(line))
            if (
                message.get("reason") == "compiler-artifact"
                and object_record(message["target"])["name"] == "kuna"
                and message.get("executable") is not None
            ):
                binaries.append(Path(text(message["executable"])))
        if len(binaries) != 1:
            raise ValueError("Cargo did not report exactly one instrumented Kuna executable")
        return binaries[0]

    def build_and_test(self) -> Path:
        instrumented_binary = self._build_instrumented_binary()
        self.summary["binary_sha256"] = hashlib.sha256(instrumented_binary.read_bytes()).hexdigest()
        self.environment["KUNA_BINARY"] = str(instrumented_binary)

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
                # Match the ordinary native gate. TLS diagnosis is explicitly opt-in.
                "--skip",
                "protected_operator_diagnosis",
            ],
            environment=self.profile_environment("native"),
        )

        # Trace Python tests while their Kuna children write continuous Rust profiles.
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
        return instrumented_binary

    def _merge_rust_profiles(
        self,
        llvm_bin: Path,
        phase_name: str,
        raw_profiles: list[Path],
        indexed_profile: Path,
    ) -> None:
        self.command(
            phase_name,
            [
                str(llvm_bin / "llvm-profdata"),
                "merge",
                "-sparse",
                *map(str, raw_profiles),
                "-o",
                str(indexed_profile),
            ],
        )

    def verify_collection(self, llvm_bin: Path, binary: Path) -> None:
        observations: list[_TerminationObservation] = []
        for termination in ("term", "kill"):
            probe_prefix = "probe-" + termination
            probe_result_path = self.command(
                probe_prefix,
                [sys.executable, "-m", "kuna_tooling.coverage_probe", termination],
                output=f"{probe_prefix}.json",
                environment=self.profile_environment(probe_prefix, continuous=True),
            )
            probe_result = object_record(json.loads(probe_result_path.read_text()))
            pid = integer(probe_result["pid"])
            raw_profiles = list(
                self.instrumented_target_dir.glob(f"{probe_prefix}-{pid}-*.profraw")
            )
            if len(raw_profiles) != 1:
                raise ValueError(f"missing or ambiguous profile after {termination}")

            indexed_profile = self.output / f"{probe_prefix}.profdata"
            self._merge_rust_profiles(
                llvm_bin, "merge-" + termination, raw_profiles, indexed_profile
            )
            parser_report_path = self.command(
                "inspect-" + termination,
                [
                    str(llvm_bin / "llvm-cov"),
                    "export",
                    str(binary),
                    "--skip-functions",
                    "--skip-expansions",
                    "--instr-profile",
                    str(indexed_profile),
                ],
                output=f"{probe_prefix}-coverage.json",
            )
            parser_line_count = executed_lines(
                json.loads(parser_report_path.read_text()), "crates/kuna-server/src/protocol.rs"
            )
            observations.append(
                {"termination": termination, "pid": pid, "parser_lines": parser_line_count}
            )

        # A unit can live in native_tests, and every family exercises the parser. Require a
        # representative test or the server entry point from the Python-launched executable.
        required_functions = {
            "rust": (
                "unit_strict_framing_and_header_boundaries",
                "sim_interleaved_faults_independent_values_and_ownership",
            ),
            "native": (
                "native_rename_completion_retains_namespace_and_descriptors_until_application",
            ),
            "python": ("kuna::server::execute", "kuna::protocol::parse"),
        }
        profile_counts: dict[str, int] = {}
        for prefix, functions in required_functions.items():
            raw_profiles = sorted(self.instrumented_target_dir.glob(prefix + "-*.profraw"))
            if not raw_profiles:
                raise ValueError(f"no {prefix} coverage profiles")
            profile_counts[prefix] = len(raw_profiles)

            indexed_profile = self.output / f"{prefix}.profdata"
            self._merge_rust_profiles(
                llvm_bin, "merge-family-" + prefix, raw_profiles, indexed_profile
            )
            covered_functions_path = self.command(
                "covered-family-" + prefix,
                [str(llvm_bin / "llvm-profdata"), "show", "--covered", str(indexed_profile)],
            )
            check_covered_functions(covered_functions_path.read_text(), functions)

        self.summary["profiles"] = profile_counts
        (self.output / "collection.json").write_text(json.dumps(observations, indent=2) + "\n")

    def reports(self) -> None:
        rust_report_dir = self.output / "rust"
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
                str(rust_report_dir),
            ],
        )

        python_report_dir = self.output / "python"
        self.command(
            "python-html",
            [sys.executable, "-m", "coverage", "html", "-d", str(python_report_dir / "html")],
        )
        python_report_path = python_report_dir / "coverage.json"
        self.command(
            "python-json", [sys.executable, "-m", "coverage", "json", "-o", str(python_report_path)]
        )

        check_python_report(json.loads(python_report_path.read_text()))
        for report_dir in (rust_report_dir, python_report_dir):
            html_index_path = report_dir / "html/index.html"
            if not html_index_path.is_file() or html_index_path.stat().st_size == 0:
                raise ValueError(f"missing coverage report: {html_index_path}")

    def execute(self) -> None:
        llvm_bin, manifest = self.prepare()
        instrumented_binary = self.build_and_test()
        self.verify_collection(llvm_bin, instrumented_binary)
        self.reports()

        if source_manifest(self.root) != manifest:
            raise ValueError("source changed during coverage collection")
        self.summary["status"] = "passed"


def main(arguments: list[str] | None = None) -> int:
    parser = CommandParser(description=__doc__)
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
    run_started_at_seconds = time.monotonic()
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
            failure(sys.stderr, "coverage", error, evidence=output / "summary.json")
            return 1
        finally:
            run.summary["elapsed_seconds"] = round(time.monotonic() - run_started_at_seconds, 3)
            run.save()

    event(sys.stdout, "passed", "coverage")
    print(f"  Rust: {printable(output / 'rust/html/index.html')}")
    print(f"  Python: {printable(output / 'python/html/index.html')}")
    print(f"  summary: {printable(output / 'summary.json')}")
    return 0
