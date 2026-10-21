#!/usr/bin/env python3
"""Run Linux qualification and save results as each phase finishes."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def source_paths(root: Path) -> list[str]:
    """List qualification inputs without relying on the checkout location or Git HEAD."""
    paths = [
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
        "dprint.json",
        "ruff.toml",
        ".cargo/config.toml",
        "xtask/Cargo.toml",
        "xtask/dprint-exec.json",
    ]
    for package in (root / "crates").iterdir():
        paths.append(str((package / "Cargo.toml").relative_to(root)))
        if (package / "build.rs").is_file():
            paths.append(str((package / "build.rs").relative_to(root)))
    directories = [*root.glob("crates/*/src"), root / "xtask/src", root / "tests"]
    for directory in directories:
        paths.extend(
            str(path.relative_to(root))
            for path in directory.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        )
    return sorted(paths)


class LinuxRun:
    def __init__(self, root: Path, artifacts: Path, lane: str) -> None:
        self.root = root
        self.artifacts = artifacts
        self.summary = {
            "lane": lane,
            "status": "running",
            "run_id": os.environ.get("KUNA_RUN_ID"),
            "source_id": os.environ.get("KUNA_SOURCE_ID"),
            "phases": [],
        }

    def save(self) -> None:
        pending = self.artifacts / "summary.pending"
        pending.write_text(json.dumps(self.summary, indent=2) + "\n")
        pending.replace(self.artifacts / "summary.json")

    def phase(
        self, name: str, command: list[str], cwd: Path | None = None, output: str | None = None
    ) -> None:
        record = {"name": name, "status": "running", "log": f"{name}.log"}
        self.summary["phases"].append(record)
        self.save()
        print(f"+ {name}: {' '.join(command)}", flush=True)
        started = time.monotonic()
        try:
            with (self.artifacts / record["log"]).open("wb") as log:
                if output is None:
                    subprocess.run(
                        command, cwd=cwd or self.root, stdout=log, stderr=log, check=True
                    )
                else:
                    record["output"] = output
                    with (self.artifacts / output).open("wb") as capture:
                        subprocess.run(
                            command, cwd=cwd or self.root, stdout=capture, stderr=log, check=True
                        )
        except (OSError, subprocess.CalledProcessError, KeyboardInterrupt):
            record["status"] = "failed"
            self.summary["status"] = "failed"
            raise
        else:
            record["status"] = "passed"
        finally:
            record["elapsed_seconds"] = round(time.monotonic() - started, 3)
            self.save()
            print(
                f"{name}: {record['status']} ({record['elapsed_seconds']}s), {record['log']}",
                flush=True,
            )

    def identify_source(self) -> None:
        manifest = "".join(
            f"{hashlib.sha256((self.root / path).read_bytes()).hexdigest()}  {path}\n"
            for path in source_paths(self.root)
        )
        (self.artifacts / "source-sha256.txt").write_text(manifest)
        self.summary["source_manifest_sha256"] = hashlib.sha256(manifest.encode()).hexdigest()
        self.save()

    def execute(self) -> None:
        self.identify_source()
        self.phase("bootstrap", ["cargo", "fetch", "--locked"])
        self.phase("setup", ["cargo", "xtask", "setup"])
        self.phase("ci", ["cargo", "xtask", "ci"])
        self.phase("native", ["cargo", "xtask", "native"])
        binary = Path((self.root / ".build/binary-path").read_text().strip())
        if not binary.is_absolute():
            binary = self.root / binary
        shutil.copyfile(binary, self.artifacts / "kuna")
        binary_sha256 = hashlib.sha256(binary.read_bytes()).hexdigest()
        (self.artifacts / "binary-sha256.txt").write_text(f"{binary_sha256}  kuna\n")
        self.summary["binary_sha256"] = binary_sha256
        self.save()
        os.environ["KUNA_BINARY"] = str(binary)

        self.phase(
            "replay",
            [str(binary), "explore", "--seed", "7", "--events", "1000"],
            output="replay.json",
        )
        self.phase(
            "replay-again",
            [str(binary), "explore", "--seed", "7", "--events", "1000"],
            output="replay-again.json",
        )
        if (self.artifacts / "replay.json").read_bytes() != (
            self.artifacts / "replay-again.json"
        ).read_bytes():
            raise RuntimeError("exact-binary replay differs")
        self.phase(
            "versions",
            [
                "sh",
                "-ec",
                "rustc -vV; cargo -vV; python3 --version; uname -srvmo; getconf _NPROCESSORS_ONLN",
            ],
        )
        shutil.copyfile(self.artifacts / "versions.log", self.artifacts / "versions.txt")
        if self.summary["lane"] in (
            "all",
            "client",
            "history",
            "reuse",
            "comparison-baseline",
            "comparison-all",
        ):
            fixture = self.root / ".build/client-fixture"
            if fixture.exists():
                raise RuntimeError("client fixture already exists, use a fresh owned checkout")
            self.phase(
                "client-clone",
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--branch",
                    "15.2.0",
                    "https://github.com/BurntSushi/ripgrep.git",
                    str(fixture),
                ],
            )
            self.phase(
                "client-identity",
                [
                    "sh",
                    "-ec",
                    'test "$(git rev-parse HEAD)" = e89fff89ac9af12e8d4ce9d5fd07beb408ca730f; printf "%s  Cargo.lock\\n" 7a7d39cda8a03930e578f1dbb724e055771901842eca239e03b01e19da946a64 | sha256sum --check',
                ],
                cwd=fixture,
            )
            command = ["bash", str(self.root / "tests/setup-client.sh")]
            if self.summary["lane"] in (
                "history",
                "reuse",
                "comparison-baseline",
                "comparison-all",
            ):
                command.append(self.summary["lane"])
            self.phase("client", command, cwd=fixture)
        if self.summary["lane"] in ("all", "bench"):
            self.phase("benchmark", ["python3", str(self.root / "tests/benchmark.py")])
        self.summary["status"] = "passed"
        self.save()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "lane",
        nargs="?",
        choices=[
            "fast",
            "all",
            "client",
            "bench",
            "history",
            "reuse",
            "comparison-baseline",
            "comparison-all",
        ],
        default="all",
    )
    arguments = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        parser.error("Linux x86-64 required")
    if not os.environ.get("KUNA_ARTIFACT_DIR"):
        parser.error("set KUNA_ARTIFACT_DIR to a new or empty artifact directory")
    artifacts = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    if any(artifacts.iterdir()):
        parser.error("artifact directory must be empty")
    os.environ["KUNA_ARTIFACT_DIR"] = str(artifacts)
    os.environ["PATH"] = str(Path.home() / ".cargo/bin") + os.pathsep + os.environ["PATH"]
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["CARGO_TERM_COLOR"] = "never"
    (ROOT / ".build").mkdir(exist_ok=True)
    run = LinuxRun(ROOT, artifacts, arguments.lane)
    run.save()
    try:
        run.execute()
    except (OSError, subprocess.CalledProcessError, RuntimeError, KeyboardInterrupt) as error:
        run.summary["status"] = "failed"
        run.summary["error"] = str(error)
        run.save()
        print(f"FAILED: {error}. See {artifacts / 'summary.json'}", file=sys.stderr)
        return 1
    print(f"PASSED: {arguments.lane}. See {artifacts / 'summary.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
