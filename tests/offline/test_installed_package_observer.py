"""Negative controls for the installed observer. No installation or guest commands."""

import base64
import hashlib
import json
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from pathlib import Path
from typing import BinaryIO
from unittest.mock import Mock, call, patch

import pytest
import test_installed_package as installed
from test_installed_package import InstalledTrial


@pytest.fixture
def trial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InstalledTrial:
    monkeypatch.setattr(installed, "command", Mock(side_effect=AssertionError))
    monkeypatch.setattr(installed, "STORE", tmp_path / "store")
    installed.STORE.mkdir()
    trial = InstalledTrial(tmp_path / "archive", "0" * 64, tmp_path)
    trial.release = tmp_path / "release"
    return trial


def _archive(path: Path, name: str, kind: bytes = tarfile.REGTYPE) -> str:
    with tarfile.open(path, "w:gz") as package:
        member = tarfile.TarInfo(name)
        member.type = kind
        package.addfile(member)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        pytest.param("../escape", tarfile.REGTYPE, id="parent-path"),
        pytest.param("kuna-linux-x86_64/../escape", tarfile.REGTYPE, id="nested-parent-path"),
        pytest.param("/absolute", tarfile.REGTYPE, id="absolute-path"),
        pytest.param("kuna-linux-x86_64/link", tarfile.SYMTYPE, id="symlink"),
        pytest.param("kuna-linux-x86_64/hardlink", tarfile.LNKTYPE, id="hardlink"),
    ],
)
def test_archive_rejects_hostile_members_despite_valid_digest(
    tmp_path: Path, name: str, kind: bytes
) -> None:
    archive = tmp_path / "package.tar.gz"
    digest = _archive(archive, name, kind)
    with pytest.raises(RuntimeError, match="unsupported archive"):
        installed.check_archive(archive, digest)


def test_archive_digest_is_rechecked_after_private_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "package.tar.gz"
    digest = _archive(source, "kuna-linux-x86_64/bin/kuna")
    alternate = tmp_path / "other.tar.gz"
    _archive(alternate, "kuna-linux-x86_64/other")
    output = tmp_path / "results"
    args = ["check", f"--archive={source}", f"--archive-sha256={digest}"]
    monkeypatch.setattr(installed, "preflight", Mock())

    def substitute_archive(_source: BinaryIO, destination: BinaryIO) -> None:
        destination.write(alternate.read_bytes())

    with patch.object(InstalledTrial, "run", autospec=True) as run:
        monkeypatch.setattr(sys, "argv", [*args, f"--output={tmp_path / 'rejected'}"])
        with (
            patch.object(installed.shutil, "copyfileobj", substitute_archive),
            pytest.raises(RuntimeError, match="outer archive digest differs"),
        ):
            installed.main()
        run.assert_not_called()

        monkeypatch.setattr(sys, "argv", [*args, f"--output={output}"])
        installed.main()
    selected: InstalledTrial = run.call_args.args[0]
    private = selected.private_archive
    assert selected.archive_sha256 == digest
    assert selected.evidence_directory == output == private.parent
    assert not private.samefile(source)
    assert private.read_bytes() == source.read_bytes()
    assert private.stat().st_mode & 0o777 == 0o600
    assert output.stat().st_mode & 0o777 == 0o700


def test_install_rejects_reserved_output_before_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "reserved"
    alias = tmp_path / "alias"
    alias.symlink_to(store)
    monkeypatch.setattr(installed, "RESERVED_PATHS", (store,))
    monkeypatch.setattr(installed, "preflight", Mock(side_effect=AssertionError))
    for output in (store, store / "results", alias / "results"):
        args = ["check", "--archive=unused", "--archive-sha256=" + "0" * 64, f"--output={output}"]
        monkeypatch.setattr(sys, "argv", args)
        with pytest.raises(RuntimeError, match="reserved install layout"):
            installed.main()
        assert not store.exists()


@pytest.mark.parametrize(
    ("diagnostic", "expected"),
    [
        pytest.param("BLOCKED: PID 57", "BLOCKED", id="owner"),
        pytest.param(
            "INCOMPLETE: TCP port 18443: ambiguous listener", "INCOMPLETE", id="ambiguous"
        ),
        pytest.param("exception", "no verdict", id="unknown"),
        pytest.param(
            "INCOMPLETE: '/proc/12/task/12/fd/8': Permission denied.",
            "INCOMPLETE: '/proc/12/task/12/fd/8': Permission denied.",
            id="lookup",
        ),
    ],
)
def test_failed_capture_neither_stops_units_nor_exports_stderr(
    trial: InstalledTrial, tmp_path: Path, diagnostic: str, expected: str
) -> None:
    output = tmp_path / "checker-output"
    output.write_text(diagnostic + " do-not-export")
    with (
        output.open("rb") as stream,
        patch.object(trial, "ready", return_value=321),
        patch.object(installed, "unit_state", return_value={"MainPID": "321"}),
        patch.object(subprocess, "Popen") as launch,
        patch.object(installed, "stop") as stop,
    ):
        launch.return_value.__enter__.return_value.stdout = stream
        with pytest.raises(RuntimeError) as failure:
            trial.check_stop(installed.STORE)
        stop.assert_not_called()
        assert str(failure.value) == f"shutdown checker exited during live capture: {expected}"


def test_journal_redacts_rotated_credentials(trial: InstalledTrial) -> None:
    secrets: list[bytes] = []
    for password, hashed in (("first", "$2y$12$one"), ("second", "$2b$12$two")):
        line = f"operator:{hashed}\n"
        result = subprocess.CompletedProcess(["htpasswd"], 0, stdout=line.encode())
        with (
            patch.object(installed.secrets, "token_urlsafe", return_value=password),
            patch.object(subprocess, "run", return_value=result) as generate,
        ):
            assert trial.new_password("operator") == line
        assert generate.call_args.args[0] == ["htpasswd", "-niB", "-C", "12", "operator"]
        assert generate.call_args.kwargs["input"] == (password + "\n").encode()
        assert generate.call_args.kwargs["capture_output"] is True
        credential = b"Basic " + base64.b64encode(f"operator:{password}".encode())
        assert trial.credentials["operator"] == credential.decode()
        secrets.extend((password.encode(), hashed.encode(), credential))

    with (
        patch.object(installed, "command", return_value=b"journal\n" + b"\n".join(secrets)),
        pytest.raises(RuntimeError, match="credential leak"),
    ):
        trial.save_journal()
    journal = (trial.evidence_directory / "service-journal.log").read_bytes()
    assert b"journal" in journal and all(secret not in journal for secret in secrets)


def test_verifier_refusal_needs_a_fresh_scoped_journal_entry() -> None:
    old, new = "a" * 32, "b" * 32
    state = {"ActiveState": "failed", "InvocationID": old}
    message = "verifier endpoint occupied"

    def refusal() -> str:
        return installed.require_start_refusal(
            "kuna-verifier.service", state, previous=old, uid=123, message_expected=message
        )

    with patch.object(installed, "command", return_value=message.encode()) as journal:
        with pytest.raises(RuntimeError, match=r"new kuna-verifier\.service invocation"):
            refusal()
        state["InvocationID"] = new
        assert refusal() == new
        assert {
            f"_SYSTEMD_INVOCATION_ID={new}",
            "_SYSTEMD_UNIT=kuna-verifier.service",
            "_UID=123",
        }.issubset(journal.call_args.args[0])
        journal.return_value = b"nginx: bind failed\n"
        with pytest.raises(RuntimeError, match="expected pre-start refusal"):
            refusal()


def test_saturation_waits_for_all_upload_prefixes(tmp_path: Path) -> None:
    envelope = b"KUNA0001" + bytes(40)
    prefix = envelope + b"x"
    for slot in range(15):
        (tmp_path / f".upload-{slot}-1").write_bytes(prefix)
    last = tmp_path / ".upload-15-1"

    def finish_write(_seconds: float) -> None:
        last.write_bytes(prefix)

    with patch.object(installed, "time") as clock:
        for body in (None, b"y", b"xx", b""):
            if body is not None:
                last.write_bytes(envelope + body)
            clock.monotonic.side_effect = (0, 0, 1, 3)
            with pytest.raises(RuntimeError, match="16 private upload prefixes"):
                installed.wait_for_upload_prefixes(tmp_path)

        clock.monotonic.side_effect = (0, 0, 1, 3)
        clock.sleep.side_effect = finish_write
        uploads = installed.wait_for_upload_prefixes(tmp_path)
    assert uploads == {f".upload-{i}-1": prefix for i in range(16)}


@pytest.fixture
def lifecycle(trial: InstalledTrial, monkeypatch: pytest.MonkeyPatch) -> InstalledTrial:
    monkeypatch.setattr(trial, "start", Mock())
    monkeypatch.setattr(trial, "check_value", Mock())
    monkeypatch.setattr(installed, "stop_and_clear", Mock())
    return trial


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param((), id="missing-marker"),
        pytest.param((".kuna", "a" * 64), id="published-value"),
        pytest.param((".kuna", ".upload-0-1"), id="private-upload"),
    ],
)
def test_empty_restart_rejects_wrong_inventory(
    lifecycle: InstalledTrial, contents: tuple[str, ...]
) -> None:
    for name in contents:
        (installed.STORE / name).touch()
    with pytest.raises(RuntimeError, match="just the ownership marker"):
        lifecycle.check_empty_restart()
    assert "empty_store_restart" not in lifecycle.observations


def test_empty_restart_requires_reader_miss(trial: InstalledTrial) -> None:
    (installed.STORE / ".kuna").touch()
    events = Mock()
    events.request.side_effect = [(200, b""), (404, b"")]
    with (
        patch.object(trial, "start", events.start),
        patch.object(installed, "stop_and_clear", events.stop),
        patch.object(trial, "request", events.request),
    ):
        with pytest.raises(RuntimeError, match="served a hit"):
            trial.check_empty_restart()
        assert "empty_store_restart" not in trial.observations
        trial.check_empty_restart()
    assert trial.observations["empty_store_restart"] is True

    # A miss on first startup alone cannot prove a restart.
    restart = [call.start(), call.stop(), call.start(), call.request("GET", TARGET, role="reader")]
    assert events.mock_calls == restart * 2


def test_recovery_rejects_extra_published_file(lifecycle: InstalledTrial) -> None:
    (installed.STORE / ("a" * 64)).write_bytes(b"value")
    before = {"a" * 64: hashlib.sha256(b"value").hexdigest()}
    extra = installed.STORE / ("c" * 64)
    extra.touch()
    with pytest.raises(RuntimeError, match="recovery changed storage"):
        lifecycle.restart_after_interruption(before)
    assert "stop_restart_and_interruption_recovery" not in lifecycle.observations
    extra.unlink()
    lifecycle.restart_after_interruption(before)
    assert lifecycle.observations["stop_restart_and_interruption_recovery"] is True


@pytest.mark.parametrize("runs_old_release", [True, False], ids=["old-inode", "value-lost-on-stop"])
def test_replacement_checks_running_inode_and_pre_stop_inventory(
    lifecycle: InstalledTrial,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runs_old_release: bool,
) -> None:
    current = tmp_path / "current"
    monkeypatch.setattr(installed, "CURRENT", current)
    monkeypatch.setattr(installed, "INSTANCE", tmp_path / "instance")
    monkeypatch.setattr(installed, "UNIT_DIRECTORY", tmp_path / "units")
    monkeypatch.setattr(lifecycle, "verify_release", Mock())
    monkeypatch.setattr(lifecycle, "failed_start", Mock())
    binary = lifecycle.release / "bin/kuna"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"same executable bytes")
    lifecycle.observations["binary_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    value = installed.STORE / ("a" * 64)
    value.write_bytes(b"saved")

    proc = tmp_path / "proc/321"
    proc.mkdir(parents=True)
    (proc / "exe").symlink_to(binary if runs_old_release else current / "bin/kuna")
    options = (
        "--unix-socket /run/kuna/data.sock --operator-socket /run/kuna/operator.sock "
        "--entries-max 32 --disk-bytes-max 16777216 --core-pool-bytes-max 8388608"
    )
    arguments = [str(current / "bin/kuna"), str(installed.STORE), *options.split()]
    (proc / "cmdline").write_bytes(("\0".join(arguments) + "\0").encode())
    monkeypatch.setattr(installed, "Path", {"/proc/321": proc}.__getitem__)
    monkeypatch.setattr(installed, "unit_state", {"kuna.service": {"MainPID": "321"}}.__getitem__)

    def lose_value(*, evidence: dict[str, object]) -> None:
        value.unlink()
        evidence["stopped"] = True

    monkeypatch.setattr(installed, "stop_and_clear", lose_value)
    evidence: dict[str, object] = {}
    error = "running release differs" if runs_old_release else "final stop changed storage"
    with pytest.raises(RuntimeError, match=error):
        lifecycle.replace_and_remove(evidence)
    assert value.exists() is runs_old_release
    assert bool(evidence) is not runs_old_release
    assert not (tmp_path / "unrelated.keep").exists()


def test_retirement_blocks_restoration_while_service_is_live(
    lifecycle: InstalledTrial, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capacity = tmp_path / "capacity.env"
    capacity.write_bytes(b"original")
    template = lifecycle.release / "source/config/capacity.env.example"
    template.parent.mkdir(parents=True)
    template.write_bytes(b"invalid")
    monkeypatch.setattr(installed, "CAPACITY", capacity)
    monkeypatch.setattr(lifecycle, "check_stop", Mock(return_value=8))
    monkeypatch.setattr(lifecycle, "failed_start", Mock(side_effect=RuntimeError("start failed")))
    monkeypatch.setattr(installed, "unit_state", Mock(return_value={"MainPID": "5"}))
    with pytest.raises(RuntimeError, match="still has a main process"):
        lifecycle.check_lifecycle()
    assert capacity.read_bytes() == b"invalid"


INACTIVE = {"MainPID": "0", "ControlGroup": "", "ActiveState": "inactive"}


def test_retirement_checks_descendants_even_without_main_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installed, "unit_state", {"kuna.service": INACTIVE}.__getitem__)
    monkeypatch.setattr(installed, "CGROUP_ROOT", tmp_path)
    group = tmp_path / "system.slice/kuna.service"
    group.mkdir(parents=True)
    events = group / "cgroup.events"
    events.write_text("populated 1\nfrozen 0\n")
    with pytest.raises(RuntimeError, match="live descendants"):
        installed.retired("kuna.service")
    events.write_text("populated 0\nfrozen 0\n")
    installed.retired("kuna.service")

    events.unlink()
    group.rmdir()
    with pytest.raises(FileNotFoundError):
        installed.retired("kuna.service")
    (group.parent / "cgroup.controllers").touch()
    installed.retired("kuna.service")


@pytest.mark.parametrize(
    "failure",
    [None, "removal failed", "retirement unresolved"],
    ids=["clean-stop", "removal-failed", "retirement-unresolved"],
)
def test_retirement_retries_only_owned_units_and_keeps_each_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    proxy = "kuna-proxy.service"
    units = [proxy, "kuna-verifier.service", "kuna.service"]
    trial = Mock(
        spec=InstalledTrial, evidence_directory=tmp_path, observations={}, owned_units=units.copy()
    )
    (tmp_path / "system.slice").mkdir()
    (tmp_path / "system.slice/cgroup.controllers").touch()
    monkeypatch.setattr(installed, "CGROUP_ROOT", tmp_path)
    states = {name: {**INACTIVE, "InvocationID": name} for name in units}
    command = Mock(return_value=b"")
    clear = Mock()
    monkeypatch.setattr(installed, "unit_state", states.__getitem__)
    monkeypatch.setattr(installed, "command", command)
    monkeypatch.setattr(installed, "clear_endpoints", clear)

    expected: dict[str, object] = {name: {"state": dict(state)} for name, state in states.items()}
    retries = ["kuna.service"] if failure else []
    timed_out = failure == "retirement unresolved"
    if timed_out:
        retries = units
        command.side_effect = [subprocess.TimeoutExpired("stop", 1), b"", b""]
        states[proxy] = {"MainPID": "5"}
        expected[proxy] = {
            "state": {"MainPID": "5"},
            "stop_error": "TimeoutExpired",
            "retirement_error": "RuntimeError",
        }

    def remove(evidence: dict[str, object]) -> None:
        try:
            installed.stop_and_clear(evidence=evidence)
        finally:
            # Final cleanup sees fresh states. It must not replace the first attempt.
            assert evidence == expected
            command.side_effect = None
            states.clear()
            states.update({name: INACTIVE.copy() for name in retries})
        trial.owned_units = ["kuna.service"] if failure else []
        if failure:
            raise RuntimeError("removal failed")

    trial.replace_and_remove.side_effect = remove
    with pytest.raises(RuntimeError, match=failure) if failure else nullcontext():
        InstalledTrial.run(trial)
    assert clear.called is not timed_out
    assert command.call_args_list == [call(["systemctl", "stop", name]) for name in units + retries]
    for unit in retries:
        expected[unit] = {"state": INACTIVE, "previous_attempt": expected[unit]}
    completed = tmp_path / "completed.json"
    assert completed.exists() == (failure is None)
    report = tmp_path / "observations.json" if failure else completed
    assert json.loads(report.read_bytes())["final_retirement"] == expected


@pytest.mark.parametrize("blocked", [False, True], ids=["observations-file", "stderr-fallback"])
def test_install_failure_preserves_retirement_evidence(
    trial: InstalledTrial, tmp_path: Path, capsys: pytest.CaptureFixture[str], blocked: bool
) -> None:
    observations = tmp_path / "observations.json"
    if blocked:
        observations.mkdir()
    trial.owned_units.append("kuna.service")
    state = {"MainPID": "4", "ControlGroup": "/owned/kuna", "ActiveState": "active"}
    with (
        patch.object(trial, "provision", side_effect=ValueError("trial failed")),
        patch.object(installed, "command", return_value=b"") as command,
        patch.object(installed, "unit_state", return_value=state),
        pytest.raises(ValueError, match="trial failed"),
    ):
        trial.run()
    stops = [call.args[0] for call in command.call_args_list if call.args[0][0] == "systemctl"]
    assert stops == [["systemctl", "stop", "kuna.service"]]
    assert (tmp_path / "service-journal.log").exists()
    assert not (tmp_path / "completed.json").exists()
    report = json.loads(capsys.readouterr().err if blocked else observations.read_text())
    assert report["final_retirement"] == {
        "kuna.service": {"state": state, "retirement_error": "RuntimeError"}
    }


# Match each sent request, not its position or the trial's self-reported inventory.
Route = tuple[str, str, str | None, bool]
TARGET = "/rust-ci/v1/a/a/a/" + "a" * 64
ROUTES: dict[Route, int] = {
    ("GET", TARGET, None, False): 401,
    ("PUT", TARGET, "reader", False): 401,
    ("GET", TARGET, "operator", False): 401,
    ("PUT", TARGET, "operator", False): 401,
    ("GET", "/_inspect", None, True): 401,
    ("GET", "/_inspect", "reader", True): 401,
    ("GET", "/_inspect", "writer", True): 401,
    ("GET", "/_inspect", "operator", True): 200,
    ("GET", "/_inspect", "writer", False): 404,
    ("GET", TARGET, "operator", True): 404,
}


def _route_id(route: Route) -> str:
    method, path, role, operator = route
    listener = "operator" if operator else "data"
    target = "object" if path == TARGET else "inspection"
    return f"{listener}-{method}-{target}-as-{role or 'anonymous'}"


@pytest.mark.parametrize(
    ("scenario", "fault"),
    [
        pytest.param("installed", None, id="installed"),
        pytest.param("post-boot", None, id="post-boot"),
    ]
    + [
        pytest.param("grant", route, id=f"grant-{_route_id(route)}")
        for route, status in ROUTES.items()
        if status != 200
    ]
    + [
        pytest.param("hidden-write", route, id=f"hidden-write-{_route_id(route)}")
        for route in ROUTES
        if route[0] == "PUT"
    ],
)
def test_routes_require_exact_grants_and_no_hidden_writes(
    trial: InstalledTrial, scenario: str, fault: Route | None
) -> None:
    read_only = scenario == "post-boot"
    pending = {
        route: status for route, status in ROUTES.items() if not read_only or route[0] == "GET"
    }

    def request(
        method: str, path: str, *, role: str | None, operator: bool = False, body: bytes | None
    ) -> tuple[int, bytes]:
        # Catch a hidden write before a later request can overwrite its evidence.
        if fault is not None and fault not in pending:
            pytest.fail(f"continued after {scenario} on {fault}")
        route = (method, path, role, operator)
        status = pending.pop(route)
        if method == "GET":
            assert body is None
        if route == fault:
            if scenario == "grant":
                return (201 if method == "PUT" else 200), b""
            assert body and body != installed.PAYLOAD
            (installed.STORE / ("a" * 64)).write_bytes(body)
        return status, b""

    with (
        patch.object(trial, "request", request),
        patch.object(trial, "start"),
        patch.object(trial, "check_process_boundary", side_effect=AssertionError),
    ):
        if fault is None:
            trial.check_routes(read_only=read_only)
            assert not pending
        else:
            error = "changed storage" if scenario == "hidden-write" else "role/route differs"
            with pytest.raises(RuntimeError, match=error):
                trial.check_access()
            assert fault not in pending
