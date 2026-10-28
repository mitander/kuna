"""Accept history outputs and physical-store observations using shared input descriptions only."""

from collections.abc import Mapping
from dataclasses import asdict

from kuna_tooling.evidence_files import FILES_MAX, EvidenceFiles
from kuna_tooling.evidence_json import array, count, digest, object_record, require, text
from kuna_tooling.history_inputs import METADATA_ENTRIES_MAX, QUOTAS_BYTES, build_history
from kuna_tooling.sccache_evidence import client_counts, client_statistics, hits


def verify_history(files: EvidenceFiles, configuration: Mapping[str, object]) -> int:
    history_inputs: list[dict[str, object]] = [
        {**asdict(build), "rustflags": build.rustflags} for build in build_history()
    ]
    repetition_count = count(configuration["repetitions"])
    require(
        1 <= repetition_count <= 3
        and configuration["inputs"] == history_inputs
        and configuration["quotas_bytes"] == list(QUOTAS_BYTES)
        and configuration["metadata_entries"] == METADATA_ENTRIES_MAX,
        "history workload controls differ",
    )
    marker = files.completed("history/history-completed.json")
    require(
        type(marker.get("schema_version")) is int and marker["schema_version"] == 1,
        "unsupported history schema; verify historical evidence with its matching source revision",
    )
    require(marker["repetitions"] == repetition_count, "history repetition count differs")
    control_names = {
        f"{object_record(item['revision'])['version']}-variant-{item['variant']}"
        for item in history_inputs
    }
    control_results = files.records("history/controls/results.json")
    require(
        len(control_results) == len(control_names)
        and {item["name"] for item in control_results} == control_names,
        "incomplete uncached history outputs",
    )
    control_digests: dict[str, str] = {}
    for result in control_results:
        require(result["exit_code"] == 0, "uncached history output failed")
        control_digests[text(result["name"])] = digest(result["binary_sha256"])

    history_runs = [("reference", "trace", QUOTAS_BYTES[0])]
    history_runs.extend(
        (f"repeat-{repetition}-quota-{quota_bytes}", "direct", quota_bytes)
        for repetition in range(repetition_count)
        for quota_bytes in QUOTAS_BYTES
    )
    reference_steps: list[dict[str, object]] | None = None
    for name, mode, quota_bytes in history_runs:
        prefix = "history/" + name + "/"
        completion = files.completed(prefix + "history-completed.json")
        require(
            completion["mode"] == mode and completion["quota_bytes"] == quota_bytes,
            "history completion controls differ",
        )
        steps = files.records(prefix + "history.json")
        build_results = files.records(prefix + "results.json")
        require(len(steps) == len(build_results) == len(history_inputs), "incomplete history steps")
        if reference_steps is None:
            reference_steps = steps
        seen_keys: set[str] = set()
        for index, (step, result, expected_input) in enumerate(
            zip(steps, build_results, history_inputs, strict=True)
        ):
            require(
                set(step)
                == ({"build", "store", "workload"} if mode == "trace" else {"build", "store"}),
                "history observation fields differ",
            )
            key = f"{object_record(expected_input['revision'])['version']}-variant-{expected_input['variant']}"
            require(
                step["build"] == result["name"] == f"step-{index:02}-{key}",
                "history build inventory differs",
            )
            require(
                result["mode"] == mode
                and result["exit_code"] == 0
                and digest(result["binary_sha256"]) == control_digests[key],
                "history output differs from uncached control",
            )
            statistics = client_statistics(result)
            miss_counts = client_counts(statistics, "cache_misses")
            raw_counters = {
                "cache_hits": hits(result),
                "cache_misses": sum(count(value) for value in miss_counts.values()),
                "cache_write_errors": count(statistics["cache_write_errors"]),
            }
            if mode == "trace":
                require(
                    raw_counters["cache_write_errors"] == 0, "history reference has write errors"
                )
            # Direct runs share the reference's offered workload, not a second retained copy.
            offered_keys = array(object_record(reference_steps[index]["workload"])["offered_keys"])
            require(len(offered_keys) <= FILES_MAX, "invalid history offered keys")
            seen_keys.update(digest(key) for key in offered_keys)
            store_snapshot = object_record(step["store"])
            stored_objects = object_record(store_snapshot["objects"])
            require(len(stored_objects) <= METADATA_ENTRIES_MAX, "invalid history store inventory")
            stored_values = list(stored_objects.values()) + (
                [store_snapshot["probe"]] if store_snapshot["probe"] is not None else []
            )
            for object_name, raw_value in stored_objects.items():
                value = object_record(raw_value)
                digest(object_name)
                digest(value["sha256"])
            stored_body_bytes = sum(
                count(object_record(value)["body_bytes"]) for value in stored_values
            )
            require(set(stored_objects) <= seen_keys, "history store has unobserved keys")
            require(
                count(store_snapshot["metadata_records"])
                == len(stored_values)
                <= METADATA_ENTRIES_MAX
                and count(store_snapshot["body_bytes"]) == stored_body_bytes
                and count(store_snapshot["charged_bytes"])
                == stored_body_bytes + 48 * len(stored_values)
                <= quota_bytes,
                "history independent storage bounds differ",
            )
            if index == len(history_inputs) - 1 and (
                mode == "trace" or quota_bytes == QUOTAS_BYTES[0]
            ):
                require(
                    raw_counters["cache_hits"] > 0 and raw_counters["cache_misses"] == 0,
                    "history did not regain warm hits",
                )
    if reference_steps is None:
        raise ValueError("missing history reference")
    distinct_keys = {
        digest(key)
        for step in reference_steps
        for key in array(object_record(step["workload"])["offered_keys"])
    }
    require(
        len(distinct_keys) > METADATA_ENTRIES_MAX and marker["distinct_keys"] == len(distinct_keys),
        "history churn control differs",
    )
    return len(history_runs) * len(history_inputs)
