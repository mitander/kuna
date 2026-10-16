"""Measure released sccache against disk and rclone WebDAV on Linux.

Run setup.sh from the pinned ripgrep checkout. Every cache, target directory and
socket belongs to this run. Source edits are restored even if a command fails.
"""

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from trace_proxy import TraceProxy


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def unused_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class Experiment:
    def __init__(self, work: Path, evidence: Path):
        self.work = work
        self.evidence = evidence
        self.sccache = os.environ["SCCACHE_BINARY"]
        self.rclone = os.environ["RCLONE_BINARY"]
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("SCCACHE_", "RCLONE_"))
            and key
            not in {
                "RUSTC_WRAPPER",
                "RUSTC_WORKSPACE_WRAPPER",
                "RUSTFLAGS",
                "CARGO_ENCODED_RUSTFLAGS",
            }
        }
        self.environment.update(
            SCCACHE_SERVER_UDS=str(work / "sccache.sock"),
            SCCACHE_CONF=str(work / "sccache.toml"),
            SCCACHE_CACHED_CONF=str(work / "cached-config"),
            SCCACHE_DIR=str(work / "disk-cache"),
            SCCACHE_CACHE_SIZE="1G",
            SCCACHE_IDLE_TIMEOUT="0",
            CARGO_TARGET_DIR=str(work / "target"),
            CARGO_INCREMENTAL="0",
        )
        (work / "sccache.toml").write_text("")
        self.backend_port = unused_port()
        self.backend = None
        self.backend_log = None
        self.cache_active = False
        self.proxy = TraceProxy(self.backend_port, evidence / "http.jsonl")
        self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
        self.proxy_thread.start()
        self.results = []

    def command(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict | None = None,
        expect_success: bool = True,
        timeout: int = 600,
    ) -> dict:
        started = time.monotonic()
        completed = subprocess.run(
            arguments,
            env=environment or self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
        elapsed = time.monotonic() - started
        (self.evidence / f"{name}.log").write_bytes(completed.stdout)
        result = {"argv": arguments, "exit_code": completed.returncode, "seconds": elapsed}
        if expect_success and completed.returncode:
            raise RuntimeError(
                f"{name} failed: {completed.stdout[-4000:].decode(errors='replace')}"
            )
        return result

    def start_backend(self, root_name: str) -> None:
        root = self.work / root_name
        root.mkdir(exist_ok=True)
        self.backend_log = (self.evidence / f"rclone-{root_name}.log").open("ab")
        arguments = [
            self.rclone,
            "serve",
            "webdav",
            str(root),
            "--addr",
            f"127.0.0.1:{self.backend_port}",
            "--config",
            "/dev/null",
            "--vfs-cache-mode",
            "off",
            "--log-level",
            "INFO",
        ]
        self.backend = subprocess.Popen(
            arguments, env=self.environment, stdout=self.backend_log, stderr=subprocess.STDOUT
        )
        for _ in range(100):
            if self.backend.poll() is not None:
                raise RuntimeError("rclone exited before listening")
            try:
                with socket.create_connection(("127.0.0.1", self.backend_port), timeout=0.1):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("rclone did not start")

    def stop_backend(self) -> None:
        if self.backend is not None:
            self.backend.terminate()
            self.backend.wait(timeout=20)
            self.backend = None
        if self.backend_log is not None:
            self.backend_log.close()
            self.backend_log = None

    def cache_environment(self, mode: str) -> dict:
        environment = self.environment.copy()
        if mode == "webdav":
            environment.update(
                SCCACHE_WEBDAV_ENDPOINT=f"http://127.0.0.1:{self.proxy.server_port}",
                SCCACHE_WEBDAV_KEY_PREFIX="rust-ci/v1",
            )
        return environment

    def start_cache(self, mode: str, phase: str) -> dict:
        self.proxy.phase = phase + "-startup"
        environment = self.cache_environment(mode)
        self.command([self.sccache, "--start-server"], phase + "-start", environment=environment)
        self.cache_active = True
        self.proxy.phase = phase
        return environment

    def stop_cache(self, phase: str) -> None:
        if self.cache_active:
            self.command([self.sccache, "--stop-server"], phase + "-stop", timeout=60)
            self.cache_active = False

    def stats(self, name: str, environment: dict) -> dict:
        # Cache writes finish asynchronously after compiler output reaches the client.
        for _ in range(100):
            completed = subprocess.run(
                [self.sccache, "--show-stats", "--stats-format", "json"],
                env=environment,
                capture_output=True,
                check=True,
                timeout=20,
            )
            value = json.loads(completed.stdout)
            stats = value["stats"]
            misses = sum(stats["cache_misses"]["counts"].values())
            finished = stats["cache_writes"] + stats["cache_write_errors"] + stats["compile_fails"]
            if finished >= misses:
                write_json(self.evidence / f"{name}-stats.json", value)
                return value
            time.sleep(0.1)
        raise RuntimeError(f"{name}: cache writes did not settle")

    def save_result(self, name: str, result: dict) -> None:
        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        print(name, json.dumps(result), flush=True)

    def verify_binary(self, name: str) -> str:
        executable = self.work / "target/debug/rg"
        sample = self.work / "sample.txt"
        sample.write_text("alpha\nbeta\nalpha beta\n")
        result = subprocess.run(
            [str(executable), "--no-config", "--fixed-strings", "--count", "alpha", str(sample)],
            capture_output=True,
            check=True,
        )
        if result.stdout != b"2\n":
            raise RuntimeError(f"{name}: wrong executable output: {result.stdout!r}")
        return hashlib.sha256(executable.read_bytes()).hexdigest()

    def build(
        self, name: str, mode: str | None, *, clean: bool = True, incremental: bool = False
    ) -> None:
        target = self.work / "target"
        if clean and target.exists():
            shutil.rmtree(target)
        environment = self.environment.copy()
        if mode:
            environment = self.start_cache(mode, name)
            environment["RUSTC_WRAPPER"] = self.sccache
        environment["CARGO_INCREMENTAL"] = "1" if incremental else "0"
        self.proxy.phase = name
        result = self.command(
            ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
            name,
            environment=environment,
        )
        result["binary_sha256"] = self.verify_binary(name)
        if mode:
            result["stats"] = self.stats(name, environment)
            self.stop_cache(name)
        self.save_result(name, result)

    def probe_command(self) -> list[str]:
        return [
            self.sccache,
            "rustc",
            "--crate-name",
            "cache_probe",
            "--crate-type",
            "lib",
            "--emit",
            "link,dep-info",
            str(self.work / "probe.rs"),
            "--out-dir",
            str(self.work / "probe-output"),
        ]

    def clear_probe_output(self) -> None:
        output = self.work / "probe-output"
        if output.exists():
            shutil.rmtree(output)
        output.mkdir()

    def probe(
        self,
        name: str,
        *,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> dict:
        self.clear_probe_output()
        environment = self.start_cache("webdav", name)
        self.proxy.interrupt_next_put = interrupt
        if stop_backend:
            self.stop_backend()
        result = self.command(
            self.probe_command(), name, environment=environment, expect_success=expect_success
        )
        result["stats"] = self.stats(name, environment)
        output = self.work / "probe-output/libcache_probe.rlib"
        result["artifact_sha256"] = (
            hashlib.sha256(output.read_bytes()).hexdigest() if output.exists() else None
        )
        self.stop_cache(name)
        self.save_result(name, result)
        return result

    def fault_cases(self) -> None:
        source = self.work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        interrupted = self.probe("interrupted-upload", interrupt=True)
        faults = [entry for entry in self.proxy.records if entry.get("fault")]
        if len(faults) != 1:
            raise RuntimeError("expected exactly one actual interrupted upstream PUT")
        fault = faults[0]
        partial_path = self.work / "webdav-reset" / fault["path"].lstrip("/")
        # Record the incumbent's post-disconnect state independently of client counters.
        time.sleep(0.5)
        write_json(
            self.evidence / "interrupted-object.json",
            {
                "path": fault["path"],
                "declared_bytes": fault["request_bytes"],
                "forwarded_bytes": fault["forwarded_bytes"],
                "exists": partial_path.exists(),
                "stored_bytes": partial_path.stat().st_size if partial_path.exists() else None,
            },
        )
        repaired = self.probe("after-interrupted-upload")
        warm = self.probe("probe-warm")
        if not (
            interrupted["artifact_sha256"] == repaired["artifact_sha256"] == warm["artifact_sha256"]
        ):
            raise RuntimeError("probe artifacts differ after interrupted upload")
        if sum(repaired["stats"]["stats"]["cache_hits"]["counts"].values()) != 0:
            raise RuntimeError("partial upload unexpectedly reported as a cache hit")
        if sum(warm["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired object did not yield a cache hit")

        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        invalid = self.probe("invalid-source", expect_success=False)
        if invalid["exit_code"] == 0 or invalid["artifact_sha256"] is not None:
            raise RuntimeError("invalid source unexpectedly compiled")
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        unavailable = self.probe("backend-unavailable-runtime", stop_backend=True)
        if unavailable["artifact_sha256"] != warm["artifact_sha256"]:
            raise RuntimeError("backend-unavailable compilation produced different bytes")

        self.proxy.phase = "backend-unavailable-startup"
        environment = self.cache_environment("webdav")
        startup = self.command(
            [self.sccache, "--start-server"],
            "backend-unavailable-startup",
            environment=environment,
            expect_success=False,
            timeout=120,
        )
        self.save_result("backend-unavailable-startup", startup)
        if startup["exit_code"] == 0:
            self.cache_active = True
            self.stop_cache("unexpected-startup")
            raise RuntimeError("unexpected successful startup against an unavailable backend")
        self.clear_probe_output()
        environment["SCCACHE_IGNORE_SERVER_IO_ERROR"] = "1"
        self.proxy.phase = "backend-unavailable-opt-in-fallback"
        fallback = self.command(
            self.probe_command(),
            "backend-unavailable-opt-in-fallback",
            environment=environment,
            expect_success=False,
            timeout=120,
        )
        output = self.work / "probe-output/libcache_probe.rlib"
        fallback["artifact_sha256"] = (
            hashlib.sha256(output.read_bytes()).hexdigest() if output.exists() else None
        )
        self.save_result("backend-unavailable-opt-in-fallback", fallback)

    def run(self) -> None:
        self.start_backend("webdav-cache")
        self.build("no-cache-clean-1", None)
        self.build("no-cache-clean-2", None)
        self.build("disk-populate", "disk")
        self.build("disk-warm-1", "disk")
        self.build("disk-warm-2", "disk")
        self.build("webdav-populate", "webdav")
        self.build("webdav-warm-1", "webdav")
        self.stop_backend()
        self.start_backend("webdav-cache")
        self.build("webdav-restart-warm", "webdav")
        self.stop_backend()
        self.start_backend("webdav-reset")
        self.build("webdav-restart-empty", "webdav")
        self.build("incremental-populate", None, incremental=True)
        self.build("incremental-no-op", None, clean=False, incremental=True)
        source = Path("crates/core/main.rs")
        original = source.read_bytes()
        try:
            source.write_bytes(original + b"\nconst _: () = ();\n")
            self.build("incremental-workspace-edit", None, clean=False, incremental=True)
        finally:
            source.write_bytes(original)
        self.fault_cases()
        write_json(
            self.evidence / "completed.json", {"completed": True, "result_count": len(self.results)}
        )

    def close(self) -> None:
        try:
            self.stop_cache("cleanup")
        finally:
            self.stop_backend()
            self.proxy.shutdown()
            self.proxy.server_close()
            self.proxy_thread.join(timeout=10)


def main() -> None:
    evidence = Path(os.environ["INFRA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stuva-cache-") as directory:
        experiment = Experiment(Path(directory), evidence)
        try:
            experiment.run()
        finally:
            experiment.close()


if __name__ == "__main__":
    main()
