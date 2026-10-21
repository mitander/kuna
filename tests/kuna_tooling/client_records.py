"""Client observation records; dictionaries retain the existing evidence representation."""

from typing import Literal, TypedDict, TypeGuard


class ProcessCpuUsage(TypedDict):
    cpu_seconds: float
    reaped_children_cpu_seconds: float


class ProcessUsage(ProcessCpuUsage, total=False):
    VmRSS_bytes: int
    VmHWM_bytes: int
    RssAnon_bytes: int
    RssFile_bytes: int


class ProcessWindowUsage(ProcessUsage):
    window_cpu_seconds: float
    cpu_cores_used: float
    window_reaped_children_cpu_seconds: float


class UnavailableProcessUsage(TypedDict):
    unavailable: str


class ProcessTreeMemory(TypedDict):
    rss_bytes: int
    process_count: int


class ClientTreeObservation(TypedDict):
    sampled_peak_rss_bytes: int
    peak_process_count: int
    samples: int
    sample_interval_seconds: float
    scope: str


class TraceWorkload(TypedDict):
    unique_keys: int
    put_size_distribution: dict[str, int]
    put_body_bytes: int
    unique_put_keys: int
    repeated_puts: int
    get_misses: int
    observer: str


class CommandObservation(TypedDict):
    argv: list[str]
    exit_code: int
    seconds: float
    mode: str
    processes: dict[str, ProcessWindowUsage | UnavailableProcessUsage]
    client_tree: ClientTreeObservation
    command_children_cpu_seconds: float
    children_lifetime_maxrss_bytes: int


class CommandResult(CommandObservation, total=False):
    trace_workload: TraceWorkload


class CompilerCounts(TypedDict):
    counts: dict[str, int]


class CacheStatistics(TypedDict):
    cache_hits: CompilerCounts
    cache_misses: CompilerCounts
    cache_writes: int
    cache_write_errors: int
    compile_fails: int
    non_cacheable_compilations: int
    requests_not_cacheable: int
    not_cached: dict[str, int]


class StatisticsSnapshot(TypedDict):
    stats: CacheStatistics


class BinaryOutput(TypedDict):
    binary_sha256: str


class BuildArtifacts(BinaryOutput, total=False):
    artifact_manifest: dict[str, str]


class BuildObservation(CommandResult, BuildArtifacts):
    build_jobs: int
    target_state: Literal["fresh"]
    page_cache: str
    client_cpu_cores_used: float


class BuildResult(BuildObservation, total=False):
    stats: StatisticsSnapshot


class CachedBuildResult(BuildObservation):
    stats: StatisticsSnapshot


class ProbeOutput(TypedDict):
    artifact_sha256: str | None
    artifact_manifest: dict[str, str]


class ProbeObservation(CommandResult, ProbeOutput):
    pass


class ProbeResult(ProbeObservation, total=False):
    stats: StatisticsSnapshot


class CachedProbeResult(ProbeObservation):
    stats: StatisticsSnapshot


class MeasurementIdentity(TypedDict):
    binary_sha256: str
    source_manifest_sha256: str
    configuration: object
    configuration_sha256: str
    cpu_affinity: list[int]
    cpu_policy: dict[str, str]
    mounts: str
    page_cache: str


def _is_mapping(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_counter(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_counter_map(value: object) -> TypeGuard[dict[str, int]]:
    return _is_mapping(value) and all(
        isinstance(key, str) and _is_counter(count) for key, count in value.items()
    )


def _is_compiler_counts(value: object) -> TypeGuard[CompilerCounts]:
    return _is_mapping(value) and _is_counter_map(value.get("counts"))


def is_statistics_snapshot(value: object) -> TypeGuard[StatisticsSnapshot]:
    """Validate consumed sccache counters without discarding other retained fields."""
    if not _is_mapping(value):
        return False
    stats = value.get("stats")
    if not _is_mapping(stats):
        return False
    return (
        _is_compiler_counts(stats.get("cache_hits"))
        and _is_compiler_counts(stats.get("cache_misses"))
        and _is_counter_map(stats.get("not_cached"))
        and all(
            _is_counter(stats.get(name))
            for name in (
                "cache_writes",
                "cache_write_errors",
                "compile_fails",
                "non_cacheable_compilations",
                "requests_not_cacheable",
            )
        )
    )
