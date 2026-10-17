"""Released sccache conformance against Kuna in a disposable Linux fixture.

Run setup-client.sh inside the pinned ripgrep checkout. Every cache, target
directory and loopback socket belongs to this run.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from test_server import Daemon, unused_port
from trace_proxy import TraceProxy


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


class ClientSuite:
    def __init__(self, work: Path, evidence: Path):
        self.work = work
        self.evidence = evidence
        self.sccache = os.environ["SCCACHE_BINARY"]
        self.environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("SCCACHE_")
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
        self.daemon = None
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
        self.daemon = Daemon(root)
        self.daemon.port = self.backend_port
        self.daemon.start()

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True)
            self.daemon = None

    def cache_environment(self) -> dict:
        environment = self.environment.copy()
        environment.update(
            SCCACHE_WEBDAV_ENDPOINT=f"http://127.0.0.1:{self.proxy.server_port}",
            SCCACHE_WEBDAV_KEY_PREFIX="rust-ci/v1",
        )
        return environment

    def start_cache(self, phase: str) -> dict:
        self.proxy.phase = phase + "-startup"
        environment = self.cache_environment()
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

    def build(self, name: str, *, cached: bool = True) -> None:
        target = self.work / "target"
        if target.exists():
            shutil.rmtree(target)
        environment = self.environment.copy()
        if cached:
            environment = self.start_cache(name)
            environment["RUSTC_WRAPPER"] = self.sccache
        self.proxy.phase = name
        result = self.command(
            ["cargo", "build", "--locked", "--offline", "-j", "4", "--bin", "rg"],
            name,
            environment=environment,
        )
        result["binary_sha256"] = self.verify_binary(name)
        if cached:
            result["stats"] = self.stats(name, environment)
            self.stop_cache(name)
            stats = result["stats"]["stats"]
            expected_hits = 33 if name in {"warm", "crash-restart"} else 0
            actual_hits = sum(stats["cache_hits"]["counts"].values())
            if stats["cache_write_errors"] or actual_hits != expected_hits:
                raise RuntimeError(
                    f"{name}: client conformance failed, inspect stats and HTTP trace"
                )
        self.save_result(name, result)

    def probe(
        self,
        name: str,
        *,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> dict:
        output = self.work / "probe-output"
        if output.exists():
            shutil.rmtree(output)
        output.mkdir()
        environment = self.start_cache(name)
        self.proxy.interrupt_next_put = interrupt
        if stop_backend:
            self.stop_backend()
        result = self.command(
            [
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
                str(output),
            ],
            name,
            environment=environment,
            expect_success=expect_success,
        )
        result["stats"] = self.stats(name, environment)
        artifact = output / "libcache_probe.rlib"
        result["artifact_sha256"] = (
            hashlib.sha256(artifact.read_bytes()).hexdigest() if artifact.exists() else None
        )
        self.stop_cache(name)
        self.save_result(name, result)
        return result

    def capture(self, name: str) -> None:
        status, body = self.daemon.request("GET", "/_inspect")
        if status != 200:
            raise RuntimeError("diagnostic capture failed")
        write_json(self.evidence / f"{name}-capture.json", json.loads(body))

    def run(self) -> None:
        self.start_backend("cache")
        self.build("uncached-clean", cached=False)
        self.build("populate")
        self.build("warm")
        self.capture("warm")
        self.stop_backend()
        self.start_backend("cache")
        self.build("crash-restart")
        self.stop_backend()
        self.start_backend("empty-cache")
        self.build("empty-restart")

        source = self.work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        interrupted = self.probe("interrupted", interrupt=True)
        if interrupted["stats"]["stats"]["cache_write_errors"] != 1:
            raise RuntimeError("interruption did not produce the expected client write failure")
        faults = [record for record in self.proxy.records if record.get("fault")]
        if len(faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        fault = faults[0]
        status, body = self.daemon.request("GET", fault["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body)} bytes")
        self.capture("interrupted")
        repaired = self.probe("repaired")
        warm = self.probe("probe-warm")
        if not (
            interrupted["artifact_sha256"] == repaired["artifact_sha256"] == warm["artifact_sha256"]
        ):
            raise RuntimeError("compiler output changed after interrupted upload")
        if sum(warm["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired probe did not hit")

        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        invalid = self.probe("invalid-source", expect_success=False)
        invalid_log = (self.evidence / "invalid-source.log").read_text()
        invalid_hits = sum(invalid["stats"]["stats"]["cache_hits"]["counts"].values())
        if (
            invalid["exit_code"] == 0
            or invalid["artifact_sha256"] is not None
            or invalid_hits != 0
            or "E0425" not in invalid_log
        ):
            raise RuntimeError("invalid source did not produce an independent compiler failure")

        source.write_text("pub fn cached_value() -> u32 { 42 }\n")
        unavailable = self.probe("unavailable-runtime", stop_backend=True)
        if unavailable["artifact_sha256"] != warm["artifact_sha256"]:
            raise RuntimeError("runtime fallback output differs")
        startup = self.command(
            [self.sccache, "--start-server"],
            "unavailable-startup",
            environment=self.cache_environment(),
            expect_success=False,
        )
        if startup["exit_code"] == 0:
            self.cache_active = True
            raise RuntimeError("unexpected startup success against absent server")
        self.save_result("unavailable-startup", startup)
        clean = [result for result in self.results if "binary_sha256" in result]
        if len({result["binary_sha256"] for result in clean}) != 1:
            raise RuntimeError("clean-build executable hashes differ")
        write_json(
            self.evidence / "client-completed.json",
            {"completed": True, "builds": len(clean), "fault": fault},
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
    with tempfile.TemporaryDirectory(prefix="kuna-client-") as directory:
        suite = ClientSuite(Path(directory), evidence)
        try:
            suite.run()
        finally:
            suite.close()


if __name__ == "__main__":
    main()
