"""Generate optional HTML reports with cargo-llvm-cov and coverage.py."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from kuna_tooling.source import ROOT
from kuna_tooling.terminal import failure, printable


def _report_directory(output: Path | None) -> Path:
    if output is None:
        parent = ROOT / ".build/coverage"
        parent.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="run-", dir=parent))

    output = output.resolve()
    for path in ("tests", "crates", "xtask", ".dev-tools", ".git", ".build/binary-path"):
        if output.is_relative_to(ROOT / path):
            raise ValueError(f"reports must be outside {path}")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("coverage report directory must be empty")
    return output


def _collect(output: Path, work: Path) -> None:
    # Don't inherit a profiling session or let a compiler cache redirect instrumented builds.
    env = os.environ.copy()
    for key in os.environ:
        if key.startswith(("CARGO_LLVM_COV", "__CARGO_LLVM_COV", "LLVM_", "COVERAGE_")) or key in (
            "RUSTC_WRAPPER",
            "RUSTC_WORKSPACE_WRAPPER",
            "CARGO_ENCODED_RUSTFLAGS",
            "RUSTFLAGS",
            "RUSTDOCFLAGS",
            "NGINX_BINARY",
        ):
            del env[key]
    env.update(
        CARGO_NET_OFFLINE="true",
        RUSTUP_AUTO_INSTALL="0",
        CARGO_LLVM_COV_SETUP="no",
        CARGO_TARGET_DIR=str(work / "target"),
        CARGO_BUILD_BUILD_DIR=str(work / "target"),
        CARGO_LLVM_COV_TARGET_DIR=str(work / "instrumented"),
        CARGO_LLVM_COV_BUILD_DIR=str(work / "instrumented"),
    )
    subprocess.run(
        [
            ROOT / ".dev-tools/bin/cargo-llvm-cov",
            "llvm-cov",
            "--frozen",
            "--release",
            "--workspace",
            "--exclude",
            "xtask",
            "--ignore-filename-regex",
            r"/simulation(\.rs$|/)|/replay\.rs$|/native_tests/|/files/faults\.rs$",
            "--html",
            "--output-dir",
            output / "rust",
            "--",
            "--include-ignored",
            "--skip",
            "protected_operator_diagnosis",
        ],
        cwd=ROOT,
        env=env,
        check=True,
    )

    # The executable tests exercise Python tooling, not Rust profiling on process death.
    messages = subprocess.check_output(
        [
            "cargo",
            "build",
            "--frozen",
            "--release",
            "--bin",
            "kuna",
            "--message-format=json-render-diagnostics",
        ],
        cwd=ROOT,
        env=env,
    )
    (binary,) = [
        message["executable"]
        for message in map(json.loads, messages.splitlines())
        if message["reason"] == "compiler-artifact" and message["target"]["name"] == "kuna"
    ]
    env.update(
        KUNA_BINARY=binary,
        PYTHONPATH=str(ROOT / "tests"),
        COVERAGE_FILE=str(work / ".coverage"),
        COVERAGE_RCFILE=str(ROOT / ".coveragerc"),
    )
    coverage = [sys.executable, "-m", "coverage"]
    # Keep real socket tests outside the offline guard. Only the second run appends.
    for selection in (
        ["-m", "pytest", "-c", "pytest.ini", "--confcutdir=tests", "tests/offline"],
        ["--append", "-m", "unittest", "test_server", "test_transport_backend"],
    ):
        subprocess.run([*coverage, "run", "--timid", *selection], cwd=ROOT, env=env, check=True)
    subprocess.run([*coverage, "html", "-d", output / "python/html"], cwd=ROOT, env=env, check=True)


def run(output: Path | None) -> int:
    try:
        reports = _report_directory(output)
        # Claim both report paths before either tool can reuse files from a concurrent run.
        (reports / "rust").mkdir()
        (reports / "python").mkdir()
        build = ROOT / ".build"
        build.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=build, prefix="coverage-") as work:
            _collect(reports, Path(work))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        failure(sys.stderr, "coverage", error)
        return 1

    print(f"Rust: {printable(reports / 'rust/html/index.html')}")
    print(f"Python: {printable(reports / 'python/html/index.html')}")
    return 0
