"""Check recorded experiment evidence and emit a path-free summary.

Usage: python3 verify.py /path/to/fetched/evidence > summary.json
The checks intentionally compare HTTP observations, client counters and outputs.
They do not treat a job-success marker as sufficient evidence.
"""

import hashlib
import json
import re
import sys
from pathlib import Path

OBJECT_PATH = re.compile(r"/rust-ci/v1/([0-9a-f])/([0-9a-f])/([0-9a-f])/([0-9a-f]{64})")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def count(stats: dict, name: str) -> int:
    return sum(stats[name]["counts"].values())


def verify(directory: Path) -> dict:
    results = json.loads((directory / "results.json").read_text())
    by_name = {row["name"]: row for row in results}
    trace = [json.loads(line) for line in (directory / "http.jsonl").read_text().splitlines()]
    completion = json.loads((directory / "completed.json").read_text())
    require(completion == {"completed": True, "result_count": 19}, "missing complete run")
    require(len(results) == len(by_name) == 19, "missing or duplicate scenarios")

    cold = ("disk-populate", "webdav-populate", "webdav-restart-empty")
    warm = ("disk-warm-1", "disk-warm-2", "webdav-warm-1", "webdav-restart-warm")
    binary_hash = by_name["no-cache-clean-1"]["binary_sha256"]
    for name in (*cold, *warm, "no-cache-clean-2"):
        require(by_name[name]["exit_code"] == 0, f"{name}: build failed")
        require(by_name[name]["binary_sha256"] == binary_hash, f"{name}: changed executable")
    for name in cold:
        stats = by_name[name]["stats"]["stats"]
        require(count(stats, "cache_hits") == 0, f"{name}: not cold")
        require(
            count(stats, "cache_misses") == stats["cache_writes"] == 33,
            f"{name}: expected 33 populated entries",
        )
    for name in warm:
        stats = by_name[name]["stats"]["stats"]
        require(
            count(stats, "cache_hits") == 33 and count(stats, "cache_misses") == 0,
            f"{name}: missing warm hits",
        )
        require(stats["compilations"] == 0, f"{name}: cacheable crates recompiled")

    for name in ("webdav-warm-1", "webdav-restart-warm"):
        gets = [
            event
            for event in trace
            if event["phase"] == name and event["method"] == "GET" and event["status"] == 200
        ]
        require(len(gets) == 33, f"{name}: HTTP trace does not corroborate hits")
    for event in trace:
        if event["method"] in {"GET", "PUT"} and not event["path"].endswith(".sccache_check"):
            match = OBJECT_PATH.fullmatch(event["path"])
            require(match is not None, f"unrecognized object path: {event['path']}")
            require("".join(match.groups()[:3]) == match[4][:3], "incorrect fanout")
        require(not event["auth_scheme"], "unexpected authenticated run")
        require("range" not in event["headers"], "unexpected ranged read")

    partial = json.loads((directory / "interrupted-object.json").read_text())
    fault = [event for event in trace if event.get("fault") == "interrupted_upstream_put"]
    require(len(fault) == 1, "interruption did not occur exactly once")
    require(
        partial["exists"]
        and partial["stored_bytes"] == partial["forwarded_bytes"]
        and 0 < partial["stored_bytes"] < partial["declared_bytes"],
        "incumbent partial-object observation changed",
    )
    require(
        by_name["interrupted-upload"]["stats"]["stats"]["cache_write_errors"] == 1,
        "client did not detect the interrupted write",
    )
    recovery = by_name["after-interrupted-upload"]["stats"]["stats"]
    require(
        count(recovery, "cache_hits") == 0
        and count(recovery, "cache_errors") == 1
        and recovery["compilations"] == recovery["cache_writes"] == 1,
        "invalid archive was not rejected and replaced",
    )
    partial_gets = [
        event
        for event in trace
        if event["phase"] == "after-interrupted-upload" and event["method"] == "GET"
    ]
    require(
        len(partial_gets) == 1
        and partial_gets[0]["status"] == 200
        and partial_gets[0]["response_bytes"] == partial["stored_bytes"],
        "HTTP trace does not confirm the exposed partial object",
    )
    probe_hash = by_name["interrupted-upload"]["artifact_sha256"]
    for name in ("after-interrupted-upload", "probe-warm", "backend-unavailable-runtime"):
        require(
            by_name[name]["exit_code"] == 0 and by_name[name]["artifact_sha256"] == probe_hash,
            f"{name}: probe output differs",
        )
    require(
        count(by_name["probe-warm"]["stats"]["stats"], "cache_hits") == 1,
        "repaired object did not hit",
    )
    invalid = by_name["invalid-source"]
    require(
        invalid["exit_code"] != 0 and invalid["artifact_sha256"] is None,
        "invalid source was accepted",
    )
    require(
        "E0425" in (directory / "invalid-source.log").read_text(),
        "missing independent compiler diagnostic",
    )
    for name in ("backend-unavailable-startup", "backend-unavailable-opt-in-fallback"):
        require(by_name[name]["exit_code"] == 2, f"{name}: startup outcome changed")

    phases = {}
    for event in trace:
        phase = phases.setdefault(
            event["phase"],
            {
                "requests": 0,
                "request_body_bytes": 0,
                "response_body_bytes": 0,
                "methods": {},
            },
        )
        phase["requests"] += 1
        phase["request_body_bytes"] += event["request_bytes"]
        phase["response_body_bytes"] += event["response_bytes"]
        key = f"{event['method']} {event['status']}"
        phase["methods"][key] = phase["methods"].get(key, 0) + 1

    summaries = []
    for result in results:
        summary = {key: value for key, value in result.items() if key not in {"argv", "stats"}}
        if "stats" in result:
            summary["stats"] = result["stats"]["stats"]
            summary["cache_size"] = result["stats"]["cache_size"]
        summaries.append(summary)
    uploads = [
        event["request_bytes"]
        for event in trace
        if event["method"] == "PUT" and not event["path"].endswith(".sccache_check")
    ]
    return {
        "verified": True,
        "results": summaries,
        "http_phases": phases,
        "partial_object": partial,
        "object_upload_bytes": {"min": min(uploads), "max": max(uploads)},
        "http_sha256": hashlib.sha256((directory / "http.jsonl").read_bytes()).hexdigest(),
    }


if __name__ == "__main__":
    print(json.dumps(verify(Path(sys.argv[1])), indent=2, sort_keys=True))
