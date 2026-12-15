"""Collect only object PUT counts and timeout actions from a private nginx fixture."""

import hashlib
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import TypedDict

from kuna_tooling.evidence_files import EvidenceFiles
from kuna_tooling.evidence_json import integer, object_record, records, text

_ACCESS_LOG = "trial-put.access"
_ERROR_LOG = "trial-put.error"
_ROUTE = rb"/rust-ci/v1/[0-9a-f]/[0-9a-f]/[0-9a-f]/([0-9a-f]{64})"
_ACCESS = re.compile(rb"(\d{1,20}) (\d{1,20}) " + _ROUTE + rb" (\d{3}) (\d{1,20}|-) (\d{1,20}|-)")
# Require the main request's upstream immediately after the request line. nginx inserts
# 'subrequest: "/verify"' between these fields for timeouts on the authentication leg.
_ACTION = re.compile(
    rb"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d \[error\] (\d{1,20})#\d+: \*(\d{1,20}) upstream timed out "
    rb"\(110: Connection timed out\) while ([^,]+), client: 127\.0\.0\.1, server: _, "
    rb'request: "PUT ' + _ROUTE + rb' HTTP/1\.[01]", upstream: '
)
_KNOWN_PHASES = {
    b"connecting to upstream",
    b"sending request to upstream",
    b"reading response header from upstream",
    b"reading upstream",
}


class ProxyPut(TypedDict):
    key: str
    nginx_pid: int
    connection: int
    status: int
    upstream_sent_bytes: int | None
    upstream_received_bytes: int | None
    timeout_phase: str | None


def render(config: str) -> str:
    """Change logging only. Both files are relative to the fixture's private nginx prefix."""
    original = "    access_log off;"
    if config.count(original) != 1:
        raise ValueError("unexpected nginx access log configuration")
    return config.replace(
        original,
        f"""    log_subrequest off;
    map "$request_method:$request_uri" $trial_put {{
        default 0;
        "~^PUT:/rust-ci/v1/([0-9a-f]/){{3}}[0-9a-f]{{64}}$" 1;
    }}
    log_format trial_put_format '$pid $connection $uri $status '
                                '$upstream_bytes_sent $upstream_bytes_received';
    access_log {_ACCESS_LOG} trial_put_format if=$trial_put;
    error_log stderr crit;
    error_log {_ERROR_LOG} error;""",
    )


def decode(access: bytes, errors: bytes) -> list[ProxyPut]:
    """The profile closes each connection. Neither keys nor connection numbers alone are unique."""
    actions: defaultdict[tuple[int, int], list[tuple[str, str]]] = defaultdict(list)
    for line in errors.splitlines(keepends=True):
        if line.endswith(b"\n") and (match := _ACTION.match(line)):
            identity = int(match[1]), int(match[2])
            phase = match[3].decode() if match[3] in _KNOWN_PHASES else "unknown"
            actions[identity].append((match[4].decode(), phase))

    puts: list[ProxyPut] = []
    connections: Counter[tuple[int, int]] = Counter()
    for line in access.splitlines(keepends=True):
        match = _ACCESS.fullmatch(line.removesuffix(b"\n"))
        if not match or not line.endswith(b"\n"):
            raise ValueError("incomplete PUT access record")
        pid, connection = int(match[1]), int(match[2])
        connections[pid, connection] += 1
        puts.append(
            ProxyPut(
                key=match[3].decode(),
                nginx_pid=pid,
                connection=connection,
                status=int(match[4]),
                upstream_sent_bytes=None if match[5] == b"-" else int(match[5]),
                upstream_received_bytes=None if match[6] == b"-" else int(match[6]),
                timeout_phase=None,
            )
        )

    for put in puts:
        identity = put["nginx_pid"], put["connection"]
        matches = actions[identity]
        if connections[identity] == len(matches) == 1 and matches[0][0] == put["key"]:
            put["timeout_phase"] = matches[0][1]
        elif put["status"] == 504 or matches:
            put["timeout_phase"] = "unknown"
    return puts


def _expected_puts(record: dict[str, object]) -> Counter[tuple[str, int]]:
    results = records(record.get("operations", [])) + records(record.get("auxiliary", []))
    results.extend(
        object_record(offer["result"])
        for offer in records(record.get("offered", []))
        if "result" in offer
    )
    if "split_put" in record:
        results.append(object_record(record["split_put"]))
    # Replacement keys repeat. Aborted uploads can add nginx rows without a client status.
    return Counter(
        (text(result["key"]), integer(result["status"]))
        for result in results
        if result.get("method") == "PUT" and result.get("status") is not None
    )


def _observed_puts(puts: list[ProxyPut]) -> Counter[tuple[str, int]]:
    return Counter((put["key"], put["status"]) for put in puts)


class PutCapture:
    """One window, including any restarts. The fixture owns the private directory until retirement."""

    def __init__(self, workspace: Path, record: dict[str, object]) -> None:
        self.workspace = workspace
        self.record = record

    def configure(self, config: str) -> str:
        diagnostic = render(config)
        for name in (_ACCESS_LOG, _ERROR_LOG):
            (self.workspace / name).touch(mode=0o600, exist_ok=False)
        self.record["diagnostic_config_sha256"] = hashlib.sha256(diagnostic.encode()).hexdigest()
        return diagnostic

    def wait_for_failure_log(self) -> None:
        """A failure can reach the client before nginx appends its access row. Avoid racing TERM."""
        try:
            expected = _expected_puts(self.record)
        except (KeyError, ValueError):
            # A partial workload record must not replace the original exception.
            return
        if not any(status != 201 for _, status in expected):
            return
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            # This live read is only a shutdown hint. Collect the evidence again after retirement.
            try:
                access = EvidenceFiles(self.workspace).read(_ACCESS_LOG)
                if not expected - _observed_puts(decode(access, b"")):
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.01)

    def collect(self, sensitive_values: list[str]) -> None:
        """Read after nginx exits, before workspace removal. Don't replace a workload failure."""
        self.record["proxy_capture_retired"] = True
        try:
            files = EvidenceFiles(self.workspace)
            access, errors = files.read(_ACCESS_LOG), files.read(_ERROR_LOG)
            if any(value.encode() in log for value in sensitive_values for log in (access, errors)):
                self.record["proxy_capture_error"] = "sensitive data in nginx diagnostics"
                return
            puts = decode(access, errors)
            self.record["proxy_puts"] = puts
            if not puts or _expected_puts(self.record) - _observed_puts(puts):
                self.record["proxy_capture_error"] = "missing PUT access records"
        except (OSError, ValueError, KeyError) as error:
            self.record["proxy_capture_error"] = type(error).__name__
