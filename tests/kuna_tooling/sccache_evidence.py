"""Read consumed sccache counters independently of client execution and producer records."""

from collections.abc import Mapping

from kuna_tooling.evidence_json import count, object_record


def client_statistics(result: Mapping[str, object]) -> dict[str, object]:
    envelope = object_record(result["stats"])
    return object_record(envelope["stats"])


def client_counts(statistics: Mapping[str, object], counter: str) -> dict[str, object]:
    group = object_record(statistics[counter])
    return object_record(group["counts"])


def hits(result: Mapping[str, object]) -> int:
    values = client_counts(client_statistics(result), "cache_hits")
    return sum(count(value) for value in values.values())
