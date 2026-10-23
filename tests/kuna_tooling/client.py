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
from typing import Literal, overload

from kuna_tooling.client_records import (
    BuildArtifacts,
    BuildResult,
    CachedBuildResult,
    CachedProbeResult,
    CommandResult,
    MeasurementIdentity,
    ProbeOutput,
    ProbeResult,
    ProcessTreeMemory,
    ProcessUsage,
    ProcessWindowUsage,
    StatisticsSnapshot,
    UnavailableProcessUsage,
    is_statistics_snapshot,
)
from kuna_tooling.server import Backend, Daemon, binary_path, unused_port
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


def require_artifacts(observed: dict[str, str], expected: dict[str, str]) -> None:
    different = [
        name
        for name in sorted(observed.keys() | expected.keys())
        if observed.get(name) != expected.get(name)
    ]
    if different:
        raise RuntimeError(
            f"cached artifacts differ from this worker's uncached control: {different}"
        )


def require_probe_output(result: ProbeOutput, reference: ProbeOutput) -> None:
    if result["artifact_sha256"] != reference["artifact_sha256"]:
        raise RuntimeError("cached probe differs from its uncached reference")
    require_artifacts(result["artifact_manifest"], reference["artifact_manifest"])


def client_processes(socket_path: str) -> list[int]:
    """Observe live client processes by their fixture-owned Unix-socket environment."""
    marker = f"SCCACHE_SERVER_UDS={socket_path}".encode()
    observed_pids: list[int] = []
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            if marker in path.read_bytes().split(b"\0"):
                observed_pids.append(int(path.parent.name))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
    return sorted(observed_pids)


def process_usage(pid: int) -> ProcessUsage:
    stat_fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    user_ticks, system_ticks, children_user_ticks, children_system_ticks = map(
        int, stat_fields[11:15]
    )
    usage: ProcessUsage = {
        "cpu_seconds": (user_ticks + system_ticks) / ticks_per_second,
        "reaped_children_cpu_seconds": (children_user_ticks + children_system_ticks)
        / ticks_per_second,
    }
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        field_name, _, field_value = line.partition(":")
        if field_name == "VmRSS":
            usage["VmRSS_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "VmHWM":
            usage["VmHWM_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "RssAnon":
            usage["RssAnon_bytes"] = int(field_value.split()[0]) * 1024
        elif field_name == "RssFile":
            usage["RssFile_bytes"] = int(field_value.split()[0]) * 1024
    return usage


def process_tree_memory(root_pids: list[int]) -> ProcessTreeMemory:
    pending_pids = list(root_pids)
    observed_pids: set[int] = set()
    rss_bytes = 0
    while pending_pids:
        pid = pending_pids.pop()
        if pid in observed_pids:
            continue
        observed_pids.add(pid)
        try:
            rss_bytes += process_usage(pid).get("VmRSS_bytes", 0)
            for task in Path(f"/proc/{pid}/task").iterdir():
                pending_pids.extend(int(child) for child in (task / "children").read_text().split())
        except (FileNotFoundError, ProcessLookupError):
            continue
    return {"rss_bytes": rss_bytes, "process_count": len(observed_pids)}


def measurement_identity(evidence: Path, configuration: object) -> MeasurementIdentity:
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
    ) -> None:
        self.source_root = (source_root or Path.cwd()).resolve()
        self.mode = mode
        self.sccache_pid: int | None = None
        self.work = work
        self.evidence = evidence
        self.sccache = os.environ["SCCACHE_BINARY"]
        if Path(self.sccache).stem.lower() != "sccache":
            raise ValueError(
                "SCCACHE_BINARY must be named sccache; renaming activates compiler-wrapper mode"
            )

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
        self.daemon: Backend | None = None
        self.is_cache_active = False

        self.proxy: TraceProxy | None = None
        self.proxy_thread: threading.Thread | None = None
        if mode == "trace":
            self.proxy = TraceProxy(self.backend_port, evidence / "http.jsonl")
            self.proxy_thread = threading.Thread(target=self.proxy.serve_forever, daemon=True)
            self.proxy_thread.start()

        self.results: list[dict[str, object]] = []

    def command(
        self,
        arguments: list[str],
        name: str,
        *,
        environment: dict[str, str] | None = None,
        expect_success: bool = True,
        timeout_seconds: int = 600,
    ) -> CommandResult:
        observed_pids = {"fixture_proxy": os.getpid()}
        if self.daemon is not None:
            if self.daemon.process is None:
                raise RuntimeError("backend is not running")
            observed_pids["server"] = self.daemon.process.pid
        if self.sccache_pid is not None:
            observed_pids["sccache"] = self.sccache_pid

        process_usage_before = {label: process_usage(pid) for label, pid in observed_pids.items()}
        children_usage_before = resource.getrusage(resource.RUSAGE_CHILDREN)
        command_started_at_seconds = time.monotonic()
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
                tree_root_pids = [process.pid]
                if self.sccache_pid is not None:
                    tree_root_pids.append(self.sccache_pid)
                tree_memory = process_tree_memory(tree_root_pids)
                peak_tree_rss_bytes = max(peak_tree_rss_bytes, tree_memory["rss_bytes"])
                peak_process_count = max(peak_process_count, tree_memory["process_count"])
                sample_count += 1

                if time.monotonic() - command_started_at_seconds >= timeout_seconds:
                    process.kill()
                    process.wait()
                    raise subprocess.TimeoutExpired(arguments, timeout_seconds)

                try:
                    process.wait(timeout=PROCESS_SAMPLE_INTERVAL_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    continue

        command_elapsed_seconds = time.monotonic() - command_started_at_seconds
        children_usage_after = resource.getrusage(resource.RUSAGE_CHILDREN)
        process_window_usage: dict[str, ProcessWindowUsage | UnavailableProcessUsage] = {}
        for label, pid in observed_pids.items():
            try:
                process_usage_after = process_usage(pid)
            except (FileNotFoundError, ProcessLookupError):
                process_window_usage[label] = {"unavailable": "process exited before final capture"}
            else:
                process_window_usage[label] = {
                    **process_usage_after,
                    "window_cpu_seconds": process_usage_after["cpu_seconds"]
                    - process_usage_before[label]["cpu_seconds"],
                    "cpu_cores_used": (
                        process_usage_after["cpu_seconds"]
                        - process_usage_before[label]["cpu_seconds"]
                    )
                    / command_elapsed_seconds,
                    "window_reaped_children_cpu_seconds": (
                        process_usage_after["reaped_children_cpu_seconds"]
                        - process_usage_before[label]["reaped_children_cpu_seconds"]
                    ),
                }

        result: CommandResult = {
            "argv": arguments,
            "exit_code": process.returncode,
            "seconds": command_elapsed_seconds,
            "mode": self.mode,
            "processes": process_window_usage,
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
        cache_root = self.work / root_name
        cache_root.mkdir(exist_ok=True)
        self.daemon = Daemon(cache_root, disk_bytes_max=capacity_bytes)
        self.daemon.port = self.backend_port
        self.daemon.start()

    def stop_backend(self) -> None:
        if self.daemon is not None:
            self.daemon.stop(crash=True)
            self.daemon = None

    def cache_environment(self) -> dict[str, str]:
        environment = self.environment.copy()
        environment.update(
            SCCACHE_WEBDAV_ENDPOINT=(
                f"http://127.0.0.1:{self.proxy.server_port if self.proxy else self.backend_port}"
            ),
            SCCACHE_WEBDAV_KEY_PREFIX="rust-ci/v1",
        )
        return environment

    def start_cache(self, phase: str) -> dict[str, str]:
        if self.proxy:
            self.proxy.phase = phase + "-startup"

        environment = self.cache_environment()
        self.command([self.sccache, "--start-server"], phase + "-start", environment=environment)
        self.is_cache_active = True
        if self.proxy:
            self.proxy.phase = phase

        observed_pids = client_processes(self.environment["SCCACHE_SERVER_UDS"])
        self.sccache_pid = observed_pids[0] if observed_pids else None
        if self.sccache_pid is None:
            raise RuntimeError("cannot observe this fixture's sccache process")
        return environment

    def stop_cache(self, phase: str) -> None:
        if self.is_cache_active:
            self.command([self.sccache, "--stop-server"], phase + "-stop", timeout_seconds=60)
            retirement_deadline_seconds = time.monotonic() + 60
            while client_processes(self.environment["SCCACHE_SERVER_UDS"]):
                if time.monotonic() >= retirement_deadline_seconds:
                    raise RuntimeError(f"{phase}: fixture-owned client processes did not retire")
                time.sleep(0.01)
            self.is_cache_active = False
            self.sccache_pid = None

    def stats(
        self, name: str, environment: dict[str, str], *, successful_compilation: bool = False
    ) -> StatisticsSnapshot:
        # Cache writes finish asynchronously after compiler output reaches the client.
        for _ in range(100):
            stats_command = subprocess.run(
                [self.sccache, "--show-stats", "--stats-format", "json"],
                env=environment,
                capture_output=True,
                check=True,
                timeout=20,
            )

            snapshot: object = json.loads(stats_command.stdout)
            if not is_statistics_snapshot(snapshot):
                raise RuntimeError(f"{name}: invalid sccache statistics")

            cache_counters = snapshot["stats"]
            cache_miss_count = sum(cache_counters["cache_misses"]["counts"].values())
            settled_miss_count = (
                cache_counters["cache_writes"] + cache_counters["cache_write_errors"]
            )
            if not successful_compilation:
                settled_miss_count += cache_counters["compile_fails"]
            if settled_miss_count >= cache_miss_count:
                return snapshot
            time.sleep(0.1)
        raise RuntimeError(f"{name}: cache writes did not settle")

    def save_result(self, name: str, result: CommandResult) -> None:
        if self.proxy:
            phase_records = [record for record in self.proxy.records if record["phase"] == name]
            put_records = [record for record in phase_records if record["method"] == "PUT"]
            put_size_counts: dict[str, int] = {}
            for record in put_records:
                request_bytes_key = str(record["request_bytes"])
                put_size_counts[request_bytes_key] = put_size_counts.get(request_bytes_key, 0) + 1

            cache_paths = {
                record["path"] for record in phase_records if record["method"] in {"GET", "PUT"}
            }
            uploaded_paths = {record["path"] for record in put_records}
            result["trace_workload"] = {
                "unique_keys": len(cache_paths),
                "put_size_distribution": put_size_counts,
                "put_body_bytes": sum(record["request_bytes"] for record in put_records),
                "unique_put_keys": len(uploaded_paths),
                "repeated_puts": len(put_records) - len(uploaded_paths),
                "get_misses": sum(
                    record.get("status") == 404
                    for record in phase_records
                    if record["method"] == "GET"
                ),
                "observer": "proxy records, not candidate counters; includes client probe",
            }

        self.results.append({"name": name, **result})
        write_json(self.evidence / "results.json", self.results)
        print(name, json.dumps(result), flush=True)

    def verify_binary(self, name: str) -> str:
        executable = self.work / "target/debug/rg"
        sample_path = self.work / "sample.txt"
        sample_path.write_text("alpha\nbeta\nalpha beta\n")

        result = subprocess.run(
            [
                str(executable),
                "--no-config",
                "--fixed-strings",
                "--count",
                "alpha",
                str(sample_path),
            ],
            capture_output=True,
            check=True,
        )

        if result.stdout != b"2\n":
            raise RuntimeError(f"{name}: wrong executable output: {result.stdout!r}")
        return hashlib.sha256(executable.read_bytes()).hexdigest()

    @overload
    def build(
        self,
        name: str,
        *,
        cached: Literal[True] = True,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
    ) -> CachedBuildResult: ...

    @overload
    def build(
        self,
        name: str,
        *,
        cached: Literal[False],
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
    ) -> BuildResult: ...

    @overload
    def build(
        self,
        name: str,
        *,
        cached: bool,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
    ) -> BuildResult: ...

    def build(
        self,
        name: str,
        *,
        cached: bool = True,
        expected_hits: int | None = 0,
        collect_artifacts: bool = False,
    ) -> BuildResult | CachedBuildResult:
        target_root = self.work / "target"
        if target_root.exists():
            shutil.rmtree(target_root)

        environment = self.environment.copy()
        if cached:
            environment = self.start_cache(name)
            environment["RUSTC_WRAPPER"] = self.sccache
        if self.proxy:
            self.proxy.phase = name

        build_command = self.command(
            ["cargo", "build", "--locked", "--offline", "-j", str(BUILD_JOBS), "--bin", "rg"],
            name,
            environment=environment,
        )

        build_artifacts: BuildArtifacts = {"binary_sha256": self.verify_binary(name)}
        if collect_artifacts:
            build_artifacts["artifact_manifest"] = artifact_manifest(target_root)

        client_cpu_seconds = build_command["command_children_cpu_seconds"]
        for label in ("sccache", "fixture_proxy"):
            process_window_usage = build_command["processes"].get(label)
            if process_window_usage is not None and "window_cpu_seconds" in process_window_usage:
                client_cpu_seconds += process_window_usage["window_cpu_seconds"]
                if label == "sccache":
                    client_cpu_seconds += process_window_usage["window_reaped_children_cpu_seconds"]
        result: BuildResult = {
            **build_command,
            **build_artifacts,
            "build_jobs": BUILD_JOBS,
            "target_state": "fresh",
            "page_cache": "uncontrolled, not flushed",
            "client_cpu_cores_used": client_cpu_seconds / build_command["seconds"],
        }
        if cached:
            result["stats"] = self.stats(name, environment, successful_compilation=True)
            self.stop_cache(name)

            cache_counters = result["stats"]["stats"]
            cache_hit_count = sum(cache_counters["cache_hits"]["counts"].values())
            if expected_hits is not None and (
                cache_counters["cache_write_errors"] or cache_hit_count != expected_hits
            ):
                raise RuntimeError(
                    f"{name}: client conformance failed, inspect stats and HTTP trace"
                )

        self.save_result(name, result)
        return result

    def probe_reference(self) -> ProbeResult:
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

    @overload
    def probe(
        self,
        name: str,
        *,
        cached: Literal[True] = True,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> CachedProbeResult: ...

    @overload
    def probe(
        self,
        name: str,
        *,
        cached: Literal[False],
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> ProbeResult: ...

    @overload
    def probe(
        self,
        name: str,
        *,
        cached: bool,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> ProbeResult: ...

    def probe(
        self,
        name: str,
        *,
        cached: bool = True,
        interrupt: bool = False,
        stop_backend: bool = False,
        expect_success: bool = True,
    ) -> ProbeResult | CachedProbeResult:
        output_root = self.work / "probe-output"
        if output_root.exists():
            shutil.rmtree(output_root)
        output_root.mkdir()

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
            str(output_root),
        ]
        if cached:
            arguments.insert(0, self.sccache)
        probe_command = self.command(
            arguments, name, environment=environment, expect_success=expect_success
        )

        statistics = self.stats(name, environment) if cached else None
        artifact_path = output_root / "libcache_probe.rlib"
        probe_result: ProbeResult = {
            **probe_command,
            "artifact_sha256": (
                hashlib.sha256(artifact_path.read_bytes()).hexdigest()
                if artifact_path.exists()
                else None
            ),
            "artifact_manifest": {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(output_root.iterdir())
                if path.is_file()
            },
        }
        if statistics is not None:
            probe_result["stats"] = statistics

        if cached:
            self.stop_cache(name)
            self.save_result(name, probe_result)
        else:
            write_json(self.evidence / "probe-reference.json", probe_result)
        return probe_result

    def capture(self, name: str) -> None:
        if not isinstance(self.daemon, Daemon):
            raise RuntimeError("diagnostic capture requires a Kuna backend")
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
            clean_build_results = [result for result in self.results if "binary_sha256" in result]
            if len({result["binary_sha256"] for result in clean_build_results}) != 1:
                raise RuntimeError("direct clean-build executable hashes differ")

            write_json(
                self.evidence / "client-completed.json", {"completed": True, "mode": self.mode}
            )
            return

        probe_reference = self.probe_reference()
        interrupted_probe = self.probe("interrupted", interrupt=True)
        if interrupted_probe["stats"]["stats"]["cache_write_errors"] != 1:
            raise RuntimeError("interruption did not produce the expected client write failure")

        if self.proxy is None or not isinstance(self.daemon, Daemon):
            raise RuntimeError("trace conformance requires a proxy and Kuna backend")
        upload_faults = [record for record in self.proxy.records if record.get("fault")]
        if len(upload_faults) != 1:
            raise RuntimeError("expected one interrupted upload")
        upload_fault = upload_faults[0]
        status, body = self.daemon.request("GET", upload_fault["path"])
        if status != 404:
            raise RuntimeError(f"incomplete object was visible: {status}, {len(body)} bytes")
        self.capture("interrupted")

        repaired_probe = self.probe("repaired")
        warm_probe = self.probe("probe-warm")

        for result in (interrupted_probe, repaired_probe, warm_probe):
            require_probe_output(result, probe_reference)
        if sum(warm_probe["stats"]["stats"]["cache_hits"]["counts"].values()) != 1:
            raise RuntimeError("repaired probe did not hit")

        self.qualify_invalid_source()

        unavailable_probe = self.probe("unavailable-runtime", stop_backend=True)
        require_probe_output(unavailable_probe, probe_reference)

        startup_command = self.command(
            [self.sccache, "--start-server"],
            "unavailable-startup",
            environment=self.cache_environment(),
            expect_success=False,
        )
        if startup_command["exit_code"] == 0:
            self.is_cache_active = True
            raise RuntimeError("unexpected startup success against absent server")
        self.save_result("unavailable-startup", startup_command)

        clean_build_results = [result for result in self.results if "binary_sha256" in result]
        if len({result["binary_sha256"] for result in clean_build_results}) != 1:
            raise RuntimeError("clean-build executable hashes differ")

        write_json(
            self.evidence / "client-completed.json",
            {"completed": True, "builds": len(clean_build_results), "fault": upload_fault},
        )

    def close(self) -> None:
        try:
            self.stop_cache("cleanup")
        finally:
            self.stop_backend()
            if self.proxy:
                self.proxy.shutdown()
                self.proxy.server_close()
                if self.proxy_thread is not None:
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
        repetition_evidence = (
            evidence if arguments.repetitions == 1 else evidence / f"repeat-{repetition}"
        )
        repetition_evidence.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="kuna-client-") as work_directory:
            suite = ClientSuite(Path(work_directory), repetition_evidence, mode=arguments.mode)
            try:
                suite.run()
            finally:
                suite.close()


if __name__ == "__main__":
    main()
