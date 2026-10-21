"""Check released sccache against Kuna in a disposable Linux fixture.

Run setup-client.sh inside the pinned ripgrep checkout. Every cache, target
directory and loopback socket belongs to this run.
"""

import argparse
import hashlib
import json
import os
import resource
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from kuna_tooling.server import Daemon, binary_path, unused_port
from kuna_tooling.trace_proxy import TraceProxy

BUILD_JOBS = 4
BACKEND_CAPACITY_BYTES = 1024 * 1048576
PROCESS_SAMPLE_INTERVAL_SECONDS = 0.05
PROBE_SOURCE = "pub fn cached_value() -> u32 { 42 }\n"


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def artifact_manifest(target: Path) -> dict[str, str]:
    """Hash the rlib, metadata and dep-info outputs eligible for Rust cache restoration."""
    return {
        str(path.relative_to(target)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((target / "debug/deps").iterdir())
        if path.suffix in {".rlib", ".rmeta", ".d"}
    }


def require_artifacts(observed: dict, expected: dict) -> None:
    different = [
        name
        for name in sorted(observed.keys() | expected.keys())
        if observed.get(name) != expected.get(name)
    ]
    if different:
        raise RuntimeError(
            f"cached artifacts differ from this worker's uncached control: {different}"
        )


def require_probe_output(result: dict, reference: dict) -> None:
    if result["artifact_sha256"] != reference["artifact_sha256"]:
        raise RuntimeError("cached probe differs from its uncached reference")
    require_artifacts(result["artifact_manifest"], reference["artifact_manifest"])


def client_processes(socket_path: str) -> list[int]:
    """Observe live client processes by their fixture-owned Unix-socket environment."""
    marker = f"SCCACHE_SERVER_UDS={socket_path}".encode()
    processes = []
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            if marker in path.read_bytes().split(b"\0"):
                processes.append(int(path.parent.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return sorted(processes)


def process_usage(pid: int) -> dict:
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    user_ticks, system_ticks, children_user_ticks, children_system_ticks = map(int, fields[11:15])
    memory = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in {"VmRSS", "VmHWM", "RssAnon", "RssFile"}:
            memory[name + "_bytes"] = int(value.split()[0]) * 1024
    return {
        "cpu_seconds": (user_ticks + system_ticks) / ticks_per_second,
        "reaped_children_cpu_seconds": (children_user_ticks + children_system_ticks)
        / ticks_per_second,
        **memory,
    }


def process_tree_memory(root_pids: list[int]) -> dict:
    pending = list(root_pids)
    seen = set()
    rss_bytes = 0
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            rss_bytes += process_usage(pid).get("VmRSS_bytes", 0)
            for task in Path(f"/proc/{pid}/task").iterdir():
                pending.extend(int(child) for child in (task / "children").read_text().split())
        except (FileNotFoundError, ProcessLookupError):
            continue
    return {"rss_bytes": rss_bytes, "process_count": len(seen)}


def measurement_identity(evidence: Path, configuration: dict) -> dict:
    binary = binary_path()
    if explicit := os.environ.get("KUNA_SOURCE_MANIFEST"):
        manifest = Path(explicit)
    else:
        manifest = evidence / "source-sha256.txt"
        if not manifest.exists():
            manifest = evidence.parent / "source-sha256.txt"
    return {
        "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
        "source_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "configuration": configuration,
        "configuration_sha256": hashlib.sha256(
            json.dumps(configuration, sort_keys=True).encode()
        ).hexdigest(),
        "cpu_affinity": sorted(os.sched_getaffinity(0)),
        "cpu_policy": {
            str(path): path.read_text().strip()
            for path in Path("/sys/devices/system/cpu").glob("cpu*/cpufreq/scaling_governor")
        },
        "mounts": Path("/proc/mounts").read_text(),
        "page_cache": "uncontrolled, not flushed; restart is not cold pages",
    }


class ClientSuite:
    def __init__(
        self, work: Path, evidence: Path, *, mode: str = "trace", source_root: Path | None = None
    ):
        self.source_root = (source_root or Path.cwd()).resolve()
        self.mode = mode
        self.sccache_pid = None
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
        self.is_cache_active = False
        self.proxy = None
        self.proxy_thread = None
        if mode == "trace":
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
        observed_pids = {"fixture_proxy": os.getpid()}
        if self.daemon is not None:
            observed_pids["server"] = self.daemon.process.pid
        if self.sccache_pid is not None:
            observed_pids["sccache"] = self.sccache_pid
        usage_before = {label: process_usage(pid) for label, pid in observed_pids.items()}
        children_usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        started_at = time.monotonic()
        log_path = self.evidence / f"{name}.log"
        peak_tree_rss_bytes = 0
        peak_process_count = 0
        sample_count = 0
        with (
            log_path.open("wb") as log,
            subprocess.Popen(
                arguments,
                cwd=self.source_root,
                env=environment or self.environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            ) as process,
        ):
            while True:
                roots = [process.pid]
                if self.sccache_pid is not None:
                    roots.append(self.sccache_pid)
                sample = process_tree_memory(roots)
                peak_tree_rss_bytes = max(peak_tree_rss_bytes, sample["rss_bytes"])
                peak_process_count = max(peak_process_count, sample["process_count"])
                sample_count += 1
                if time.monotonic() - started_at >= timeout:
                    process.kill()
                    process.wait()
                    raise subprocess.TimeoutExpired(arguments, timeout)
                try:
                    process.wait(timeout=PROCESS_SAMPLE_INTERVAL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    continue
        elapsed_seconds = time.monotonic() - started_at
        children_usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        usage = {}
        for label, pid in observed_pids.items():
            try:
                final = process_usage(pid)
            except (FileNotFoundError, ProcessLookupError):
                usage[label] = {"unavailable": "process exited before final capture"}
            else:
                usage[label] = {
                    **final,
                    "window_cpu_seconds": final["cpu_seconds"] - usage_before[label]["cpu_seconds"],
                    "cpu_cores_used": (final["cpu_seconds"] - usage_before[label]["cpu_seconds"])
                    / elapsed_seconds,
                    "window_reaped_children_cpu_seconds": (
                        final["reaped_children_cpu_seconds"]
                        - usage_before[label]["reaped_children_cpu_seconds"]
                    ),
                }
        result = {
            "argv": arguments,
            "exit_code": process.returncode,
            "seconds": elapsed_seconds,
            "mode": self.mode,
            "processes": usage,
            "client_tree": {
                "sampled_peak_rss_bytes": peak_tree_rss_bytes,
                "peak_process_count": peak_process_count,
                "samples": sample_count,
                "sample_interval_seconds": PROCESS_SAMPLE_INTERVAL_SECONDS,
                "scope": "command and sccache descendants; shared RSS double-counted, short peaks may be missed",
            },
            "command_children_cpu_seconds": (
                children_usage_after.ru_utime
                + children_usage_after.ru_stime
                - children_usage_before.ru_utime
                - children_usage_before.ru_stime
            ),
            "children_lifetime_maxrss_bytes": children_usage_after.ru_maxrss * 1024,
        }
        if expect_success and process.returncode:
            raise RuntimeError(f"{name} failed: {log_path.read_text(errors='replace')[-4000:]}")
        return result

    def start_backend(
        self, root_name: str, *, capacity_bytes: int = BACKEND_CAPACITY_BYTES
    ) -> None:
        root = self.work / root_name
        root.mkdir(exist_ok=True)
        self.daemon = Daemon(root, disk_bytes_max=capacity_bytes)
        self.daemon.port = self.backend_port
        self.daemon.start()

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True)
            self.daemon = None

    def cache_environment(self) -> dict:
        environment = self.environment.copy()
        environment.update(
            SCCACHE_WEBDAV_ENDPOINT=(
                f"http://127.0.0.1:{self.proxy.server_port if self.proxy else self.backend_port}"
            ),
            SCCACHE_WEBDAV_KEY_PREFIX="rust-ci/v1",
        )
        return environment

    def start_cache(self, phase: str) -> dict:
        if self.proxy:
            self.proxy.phase = phase + "-startup"
        environment = self.cache_environment()
        self.command([self.sccache, "--start-server"], phase + "-start", environment=environment)
        self.is_cache_active = True
        if self.proxy:
            self.proxy.phase = phase
        processes = client_processes(self.environment["SCCACHE_SERVER_UDS"])
        self.sccache_pid = processes[0] if processes else None
        if self.sccache_pid is None:
            raise RuntimeError("cannot observe this fixture's sccache process")
        return environment

    def stop_cache(self, phase: str) -> None:
        if self.is_cache_active:
            self.command([self.sccache, "--stop-server"], phase + "-stop", timeout=60)
            self.is_cache_active = False
            self.sccache_pid = None

    def stats(self, name: str, environment: dict, *, successful_compilation: bool = False) -> dict:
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
            miss_count = sum(stats["cache_misses"]["counts"].values())
            settled_count = stats["cache_writes"] + stats["cache_write_errors"]
            if not successful_compilation:
                settled_count += stats["compile_fails"]
            if settled_count >= miss_count:
                return value
            time.sleep(0.1)
        raise RuntimeError(f"{name}: cache writes did not settle")

    def save_result(self, name: str, result: dict) -> None:
        if self.proxy:
            records = [record for record in self.proxy.records if record["phase"] == name]
            puts = [record for record in records if record["method"] == "PUT"]
            sizes = {}
            for record in puts:
                size = str(record["request_bytes"])
                sizes[size] = sizes.get(size, 0) + 1
            paths = {record["path"] for record in records if record["method"] in {"GET", "PUT"}}
            put_paths = {record["path"] for record in puts}
            result["trace_workload"] = {
                "unique_keys": len(paths),
                "put_size_distribution": sizes,
                "put_body_bytes": sum(record["request_bytes"] for record in puts),
                "unique_put_keys": len(put_paths),
                "repeated_puts": len(puts) - len(put_paths),
                "get_misses": sum(
                    record.get("status") == 404 for record in records if record["method"] == "GET"
                ),
                "observer": "proxy records, not candidate counters; includes client probe",
            }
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
        self,
        name: str,
        *,
        cached: bool = True,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
    ) -> dict:
        target = self.work / "target"
        if target.exists():
            shutil.rmtree(target)
        environment = self.environment.copy()
        if cached:
            environment = self.start_cache(name)
            environment["RUSTC_WRAPPER"] = self.sccache
        if self.proxy:
            self.proxy.phase = name
        result = self.command(
            ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"],
            name,
            environment=environment,
        )
        result["binary_sha256"] = self.verify_binary(name)
        if collect_artifacts:
            result["artifact_manifest"] = artifact_manifest(target)
        result["build_jobs"] = BUILD_JOBS
        result["target_state"] = "fresh"
        result["page_cache"] = "uncontrolled, not flushed"
        client_cpu_seconds = result["command_children_cpu_seconds"]
        for label in ("sccache", "fixture_proxy"):
            usage = result["processes"].get(label, {})
            client_cpu_seconds += usage.get("window_cpu_seconds", 0)
            if label == "sccache":
                client_cpu_seconds += usage.get("window_reaped_children_cpu_seconds", 0)
        result["client_cpu_cores_used"] = client_cpu_seconds / result["seconds"]
        if cached:
            result["stats"] = self.stats(name, environment, successful_compilation=True)
            self.stop_cache(name)
            stats = result["stats"]["stats"]
            actual_hits = sum(stats["cache_hits"]["counts"].values())
            if expected_hits is not None and (
                stats["cache_write_errors"] or actual_hits != expected_hits
            ):
                raise RuntimeError(
                    f"{name}: client conformance failed, inspect stats and HTTP trace"
                )
        self.save_result(name, result)
        return result

    def probe_reference(self) -> dict:
        (self.work / "probe.rs").write_text(PROBE_SOURCE)
        return self.probe("probe-uncached-reference", cached=False)

    def qualify_invalid_source(self) -> None:
        source = self.work / "probe.rs"
        source.write_text("pub fn cached_value() -> u32 { not_valid_rust }\n")
        invalid = self.probe("invalid-source", expect_success=False)
        if (
            invalid["exit_code"] == 0
            or invalid["artifact_sha256"] is not None
            or any(name.endswith((".rlib", ".rmeta")) for name in invalid["artifact_manifest"])
            or sum(invalid["stats"]["stats"]["cache_hits"]["counts"].values()) != 0
            or "E0425" not in (self.evidence / "invalid-source.log").read_text()
        ):
            raise RuntimeError("invalid source did not produce an independent compiler failure")
        source.write_text(PROBE_SOURCE)

    def probe(
        self,
        name: str,
        *,
        cached: bool = True,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> dict:
        output = self.work / "probe-output"
        if output.exists():
            shutil.rmtree(output)
        output.mkdir()
        environment = self.start_cache(name) if cached else self.environment
        if self.proxy:
            self.proxy.should_interrupt_next_put = interrupt
        if stop_backend:
            self.stop_backend()
        arguments = [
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
        ]
        if cached:
            arguments.insert(0, self.sccache)
        result = self.command(
            arguments, name, environment=environment, expect_success=expect_success
        )
        if cached:
            result["stats"] = self.stats(name, environment)
        artifact = output / "libcache_probe.rlib"
        result["artifact_sha256"] = (
            hashlib.sha256(artifact.read_bytes()).hexdigest() if artifact.exists() else None
        )
        result["artifact_manifest"] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(output.iterdir())
            if path.is_file()
        }
        if cached:
            self.stop_cache(name)
            self.save_result(name, result)
        else:
            write_json(self.evidence / "probe-reference.json", result)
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
        self.build("warm", expected_hits=33)
        self.capture("warm")
        self.stop_backend()
        self.start_backend("cache")
        self.build("crash-restart", expected_hits=33)
        self.stop_backend()
        self.start_backend("empty-cache")
        self.build("empty-restart")

        if self.mode == "direct":
            clean = [result for result in self.results if "binary_sha256" in result]
            if len({result["binary_sha256"] for result in clean}) != 1:
                raise RuntimeError("direct clean-build executable hashes differ")
            write_json(
                self.evidence / "client-completed.json", {"completed": True, "mode": self.mode}
            )
            return

        reference = self.probe_reference()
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
        for result in (interrupted, repaired, warm):
            require_probe_output(result, reference)
        if sum(warm["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired probe did not hit")

        self.qualify_invalid_source()
        unavailable = self.probe("unavailable-runtime", stop_backend=True)
        require_probe_output(unavailable, reference)
        startup = self.command(
            [self.sccache, "--start-server"],
            "unavailable-startup",
            environment=self.cache_environment(),
            expect_success=False,
        )
        if startup["exit_code"] == 0:
            self.is_cache_active = True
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
            if self.proxy:
                self.proxy.shutdown()
                self.proxy.server_close()
                self.proxy_thread.join(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("trace", "direct"), default="trace")
    parser.add_argument("--repetitions", type=int, choices=range(1, 6), default=1)
    arguments = parser.parse_args()
    evidence = Path(os.environ["KUNA_ARTIFACT_DIR"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    write_json(
        evidence / "client-identity.json",
        measurement_identity(
            evidence,
            {
                **vars(arguments),
                "build_jobs": BUILD_JOBS,
                "incremental": False,
                "backend_quota_bytes": BACKEND_CAPACITY_BYTES,
                "key_prefix": "rust-ci/v1",
                "sccache_sha256": hashlib.sha256(
                    Path(os.environ["SCCACHE_BINARY"]).read_bytes()
                ).hexdigest(),
            },
        ),
    )
    for repetition in range(arguments.repetitions):
        output = evidence if arguments.repetitions == 1 else evidence / f"repeat-{repetition}"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="kuna-client-") as directory:
            suite = ClientSuite(Path(directory), output, mode=arguments.mode)
            try:
                suite.run()
            finally:
                suite.close()


if __name__ == "__main__":
    main()
