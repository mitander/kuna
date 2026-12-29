"""Check readiness and read barriers with deliberately wrong inspection responses.

FixtureReadinessTests in test_server exercises failed startup and reaping on real children.
"""

import json
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from kuna_tooling import server
from kuna_tooling.server import Daemon


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch) -> Iterator[Daemon]:
    monkeypatch.setattr(server, "unused_port", lambda: 0)
    instance = Daemon(Path("unused"), startup_attempts=2)
    try:
        yield instance
    finally:
        instance.stop()


@pytest.mark.parametrize(
    "pid",
    [None, True, 24680.0, "24680", 24681],
    ids=["null", "boolean", "float", "string", "wrong-pid"],
)
def test_readiness_rejects_invalid_or_foreign_pid_without_retry(
    daemon: Daemon, pid: object
) -> None:
    core = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
    response = json.dumps({"process_id": pid, "core": core}).encode()
    daemon.request = Mock(return_value=(200, response))
    with (
        patch.object(server, "binary_path", return_value=Path("unused")),
        patch.object(subprocess, "Popen") as spawn,
    ):
        spawn.return_value.pid = 24680
        spawn.return_value.poll.return_value = None
        with pytest.raises(RuntimeError, match="owned Kuna process"):
            daemon.start()
    daemon.request.assert_called_once_with("GET", "/_inspect")


def _inspection_response(
    *,
    operation: object = None,
    close_debt: int = 0,
    reader: object = None,
    transfers_truncated: bool = False,
    event_position: int = 8,
) -> tuple[int, bytes]:
    inspection = {
        "engine": {"operations": [None, operation]},
        "close_debt": close_debt,
        "core": {
            "reserved_bytes": 0,
            "stored_bytes": 61,
            "disk_bytes_max": 1024,
            "event_position": event_position,
            "readers": [None, reader],
            "transfers_truncated": transfers_truncated,
        },
    }
    return 200, json.dumps(inspection).encode()


def test_read_only_action_waits_for_all_close_owners_to_clear(daemon: Daemon) -> None:
    settled = _inspection_response(event_position=9)
    daemon.request = Mock(
        side_effect=[
            _inspection_response(operation={"phase": "awaiting_application"}),
            _inspection_response(close_debt=1),
            _inspection_response(reader={"generation": 1}),
            settled,
            settled,
        ]
    )
    with patch.object(time, "sleep"), daemon.expect_unchanged_core():
        assert daemon.request.call_count == 4


def test_read_only_action_rejects_core_mutation_even_with_equal_charges(daemon: Daemon) -> None:
    daemon.request = Mock(return_value=_inspection_response())
    with pytest.raises(AssertionError, match="Core changed"), daemon.expect_unchanged_core():
        daemon.request.return_value = _inspection_response(event_position=9)


def test_settled_inspection_rejects_truncated_transfers(daemon: Daemon) -> None:
    daemon.request = Mock(side_effect=[_inspection_response(transfers_truncated=True)])
    with pytest.raises(RuntimeError, match="truncated"):
        daemon.settled_inspection()


@pytest.mark.parametrize(
    ("status", "body", "error", "reason"),
    [
        pytest.param(404, b"not JSON", RuntimeError, "inspection returned 404", id="http-404"),
        pytest.param(503, b"not JSON", RuntimeError, "inspection returned 503", id="http-503"),
        pytest.param(200, b'{"core":', json.JSONDecodeError, None, id="truncated-json"),
        pytest.param(200, b"null", RuntimeError, "missing its core snapshot", id="null-root"),
        pytest.param(200, b"[]", RuntimeError, "missing its core snapshot", id="array-root"),
        pytest.param(200, b"{}", RuntimeError, "missing its core snapshot", id="empty-root"),
        pytest.param(
            200, b'{"other":{}}', RuntimeError, "missing its core snapshot", id="missing-core"
        ),
        pytest.param(200, b'{"core":null}', RuntimeError, "invalid byte counters", id="null-core"),
        pytest.param(200, b'{"core":{}}', RuntimeError, "invalid byte counters", id="empty-core"),
    ],
)
def test_core_snapshot_checks_status_before_json_and_counters(
    daemon: Daemon, status: int, body: bytes, error: type[Exception], reason: str | None
) -> None:
    daemon.request = Mock(return_value=(status, body))
    with pytest.raises(error, match=reason):
        daemon.snapshot()


_MISSING = object()


@pytest.mark.parametrize("field", ["reserved_bytes", "stored_bytes", "disk_bytes_max"])
@pytest.mark.parametrize(
    "value",
    [_MISSING, None, True, False, 1.5, "51", [], {}],
    ids=["missing", "null", "true", "false", "float", "string", "array", "object"],
)
def test_core_snapshot_requires_integer_byte_counters(
    daemon: Daemon, field: str, value: object
) -> None:
    core: dict[str, object] = {"reserved_bytes": 0, "stored_bytes": 51, "disk_bytes_max": 1024}
    if value is _MISSING:
        del core[field]
    else:
        core[field] = value
    daemon.request = Mock(return_value=(200, json.dumps({"core": core}).encode()))
    with pytest.raises(RuntimeError, match="invalid byte counters"):
        daemon.snapshot()
