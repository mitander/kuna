"""Feed the saturation observer synthetic inspection replies, without running nginx or Kuna."""

import json
import os
from unittest.mock import Mock, patch

from kuna_tooling.protected_access import ProtectedNginx
from test_protected_access import ProtectedAccessTests


def main() -> None:
    control = os.environ["INSPECTION_CONTROL"]
    private_detail = "fixture key\n" + os.environ["SENTINEL"] + "\n"
    proxy = Mock(spec=ProtectedNginx)
    proxy.sensitive_values.return_value = (
        [private_detail] if control in ("escaped-value", "escaped-key") else []
    )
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

    # Use a valid alternative spelling of newlines (including those in the private detail).
    def reply(record: dict[str, object]) -> tuple[int, bytes]:
        return 200, json.dumps(record).replace(r"\n", r"\u000a").encode()

    replies = [
        reply(capture),
        (401, b""),
        (401, b""),
        (401, b""),
        (404, b""),
        reply({"core": after}),
    ]

    case = ProtectedAccessTests("test_saturated_operator_authentication_and_healthy_reuse")
    case.setUp()
    try:
        for index in range(16):
            (case.root / f".upload-{index}").write_bytes(b"private bytes")
        with patch.object(case, "request", side_effect=replies):
            case.observe_saturated_operator(proxy, case.root, 0.1)
    finally:
        if not case.doCleanups():
            raise RuntimeError("inspection fixture cleanup failed")


if __name__ == "__main__":
    main()
