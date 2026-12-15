"""Feed the saturation observer synthetic inspection replies, without running nginx or Kuna."""

import json
import os
import tempfile
from pathlib import Path

from test_protected_access import observe_saturated_operator, save_observations


def main() -> None:
    control = os.environ["INSPECTION_CONTROL"]
    private_detail = "fixture key\n" + os.environ["SENTINEL"] + "\n"
    sensitive = [private_detail] if control in ("escaped-value", "escaped-key") else []
    detail = {private_detail: None} if control == "escaped-key" else [private_detail]
    core = {"reserved_bytes": 800, "private_detail": detail}
    capture: dict[str, object] = {
        "core": core,
        "engine": {"available": 8},
        "operator": {"connections_max": 2},
        "connections": [1] * 16,
        "readiness": "saturated",
    }
    after = {**core, "private_detail": "changed"} if control == "changed-core" else core

    # Use a valid alternative spelling of newlines, including those in the private detail.
    def reply(record: dict[str, object]) -> bytes:
        return json.dumps(record).replace(r"\n", r"\u000a").encode()

    # Challenge each role on the operator listener and hide inspection on the data listener.
    replies = iter(
        [
            ("operator", True, 200, reply(capture)),
            (None, True, 401, b""),
            ("reader", True, 401, b""),
            ("writer", True, 401, b""),
            ("writer", False, 404, b""),
            ("operator", True, 200, reply({"core": after})),
        ]
    )
    with tempfile.TemporaryDirectory() as directory:
        store = Path(directory)
        for index in range(16):
            (store / f".upload-{index}").write_bytes(private_detail.encode() + b"a")

        def inspect(role: str | None, operator: bool) -> tuple[int, bytes]:
            expected_role, expected_listener, status, body = next(replies)
            if (role, operator) != (expected_role, expected_listener):
                raise RuntimeError("unexpected inspection role or listener")
            if control == "changed-upload" and role is None:
                (store / ".upload-0").write_bytes(private_detail.encode() + b"b")
            return status, body

        observations: list[dict[str, object]] = []
        try:
            result = observe_saturated_operator(inspect, store, sensitive, 0.1)
            if next(replies, None) is not None:
                raise RuntimeError("missing inspection request")
            observations.append(result)
        finally:
            save_observations("Synthetic.saturation", observations)


if __name__ == "__main__":
    main()
