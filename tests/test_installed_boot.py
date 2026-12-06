"""Phased boot qualification on one separately authorized disposable Debian installation."""

import argparse
import grp
import json
import os
import pwd
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import time
from pathlib import Path

import test_access_permissions as access
import test_installed_package as installed

PREPARER = "kuna-prepare.service"
DROP_IN = Path("kuna.service.d/boot.conf")
STATE = Path("/var/lib/kuna-boot-trial")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
FIXTURE = Path("kuna-prepare.service.d/conflict.conf")
NAMES = ("data.sock", "operator.sock")


def boot_id() -> str:
    return BOOT_ID.read_text().strip()


def save(path: Path, value: object) -> None:
    with path.open("x") as output:
        json.dump(value, output, indent=2)
        output.write("\n")


def record(path: Path) -> dict[str, str]:
    value: object = json.loads(path.read_bytes())
    if not access.is_record(value):
        raise ValueError("expected a saved record")
    fields: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise ValueError("invalid saved field")
        fields[key] = item
    return fields


def snapshot(path: Path) -> dict[str, object]:
    """Record fixture names, physical identity, permissions and contents without following links."""
    meta = path.lstat()
    result: dict[str, object] = {
        "device": meta.st_dev,
        "inode": meta.st_ino,
        "mode": meta.st_mode,
        "uid": meta.st_uid,
        "gid": meta.st_gid,
    }
    if stat.S_ISDIR(meta.st_mode):
        result["acl"] = installed.command(["getfacl", "-cpn", str(path)]).decode()
        result["children"] = {p.name: snapshot(p) for p in path.iterdir()}
    elif stat.S_ISREG(meta.st_mode):
        result["sha256"] = installed.digest(path)
    elif stat.S_ISLNK(meta.st_mode):
        result["target"] = os.readlink(path)
    return result


def install_new(relative: Path, contents: bytes) -> None:
    path = installed.UNIT_DIRECTORY / relative
    if relative.parent != Path("."):
        path.parent.mkdir(mode=0o755)
        path.parent.chmod(0o755)
    with path.open("xb") as output:
        output.write(contents)
    path.chmod(0o644)


def identities(trial: installed.InstalledTrial) -> dict[str, str]:
    paths = (
        installed.CURRENT / "bin/kuna",
        trial.release / "build.json",
        trial.release / "source/config/check_runtime.py",
        installed.CAPACITY,
        installed.INSTANCE / "nginx.conf",
        installed.INSTANCE / "ca.pem",
        *(installed.UNIT_DIRECTORY / name for name in (*installed.UNITS, PREPARER, DROP_IN)),
        Path(__file__).resolve(),
        Path(installed.__file__).resolve(),
        Path(access.__file__).resolve(),
    )
    return {str(path): installed.digest(path) for path in paths}


def prepare(archive: Path, expected: str) -> None:
    installed.preflight(archive, expected)
    source = Path(__file__).resolve()
    access.require(
        source == Path("/opt/kuna-package-check/test_installed_boot.py")
        and source.stat().st_uid == 0
        and not source.stat().st_mode & 0o022,
        "trusted boot observer required",
    )
    for name in (PREPARER, "kuna-trial-retirement.service", *installed.UNITS):
        access.require(
            not installed.command(
                ["systemctl", "show", "-p", "FragmentPath", "--value", name], check=False
            ).strip()
            and not os.path.lexists(installed.UNIT_DIRECTORY / name),
            "existing unit",
        )
        details = installed.command(
            ["systemctl", "show", "-p", "DropInPaths", "--value", name], check=False
        )
        access.require(not details.strip(), "existing drop-ins")
        access.require(
            not os.path.lexists(installed.UNIT_DIRECTORY / (name + ".d")), "existing drop-in path"
        )
    access.require(
        installed.command(["systemctl", "is-enabled", "nginx.service"], check=False).strip()
        == b"masked",
        "mask vendor nginx before boot",
    )
    access.require(Path("/sys/fs/cgroup/cgroup.controllers").is_file(), "cgroup v2 required")
    installed.command(["getfacl", "--version"])
    installed.command(["setfacl", "--version"])
    STATE.mkdir(mode=0o700)
    private_archive = STATE / "input.tar.gz"
    shutil.copyfile(archive, private_archive)
    installed.check_archive(private_archive, expected)
    trial = installed.InstalledTrial(private_archive, expected, STATE)
    trial.provision()
    for name in installed.UNITS:
        access.require(
            installed.command(["systemctl", "is-enabled", name], check=False).strip()
            == b"disabled",
            "manual units already enabled",
        )
    trial.check_access()
    save(STATE / "credentials.private", trial.credentials)
    for relative in (Path(PREPARER), DROP_IN):
        install_new(relative, (trial.release / "source/config" / relative).read_bytes())
    installed.command(["systemctl", "daemon-reload"])
    installed.command(["systemd-analyze", "verify", PREPARER, *installed.UNITS])
    installed.command(["systemctl", "enable", PREPARER, installed.UNITS[0]])
    save(STATE / "identities.json", identities(trial))
    save(STATE / "prepared.json", {"boot_id": boot_id(), **trial.observations})


def require_new_boot(receipt: str) -> None:
    previous: object = json.loads((STATE / receipt).read_bytes())
    if not access.is_record(previous) or not isinstance(previous.get("boot_id"), str):
        raise ValueError("missing previous boot identity")
    access.require(previous["boot_id"] != boot_id(), "same kernel boot")


def check_runtime_acls() -> None:
    for path, permissions in (
        (installed.RUNTIME, ["user::rwx", "group::r-x", "other::---"]),
        *((installed.RUNTIME / name, ["user::rw-", "group::rw-", "other::---"]) for name in NAMES),
    ):
        acl = installed.command(["getfacl", "-a", "-cpn", str(path)]).decode().strip().splitlines()
        access.require(acl == permissions, "unexpected installed access ACL")

    # POSIXLY_CORRECT hides the directory's default ACL unless explicitly requested.
    default_acl = installed.command(["getfacl", "-d", "-cpn", str(installed.RUNTIME)])
    access.require(not default_acl.strip(), "unexpected installed default ACL")


def observe(trial: installed.InstalledTrial) -> None:
    require_new_boot("prepared.json")
    access.require(
        identities(trial) == record(STATE / "identities.json"), "installed inputs changed"
    )
    trial.verify_release(trial.release)
    trial.observations["binary_sha256"] = installed.digest(trial.release / "bin/kuna")
    trial.credentials = record(STATE / "credentials.private")
    trial.context = ssl.create_default_context(cafile=str(installed.INSTANCE / "ca.pem"))
    access.require(installed.unit_state(PREPARER)["ActiveState"] == "active", "preparer not active")
    trial.ready()
    trial.check_value()
    trial.check_routes(read_only=True)
    trial.check_process_boundary()
    trial.observations["runtime"] = endpoint_receipt()
    check_runtime_acls()
    meta = installed.RUNTIME.lstat()
    access.require(
        (meta.st_mode, meta.st_uid, meta.st_gid)
        == (stat.S_IFDIR | 0o2750, pwd.getpwnam("kuna").pw_uid, grp.getgrnam("kuna-edge").gr_gid),
        "runtime metadata differs",
    )
    access.require(
        {p.name for p in installed.RUNTIME.iterdir()} == set(NAMES), "unexpected runtime names"
    )
    save(
        STATE / "boot-observed.json",
        {"boot_id": boot_id(), "archive_sha256": trial.archive_sha256, **trial.observations},
    )


def gateway_refused() -> None:
    installed.command(["systemctl", "reset-failed", *installed.UNITS])
    result = subprocess.run(
        ["systemctl", "start", installed.UNITS[0]], capture_output=True, timeout=30
    )
    access.require(result.returncode != 0, "gateway start succeeded")
    for name in installed.UNITS:
        installed.retired(name)
    for port in (installed.DATA_PORT, installed.OPERATOR_PORT):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))


def endpoint_receipt() -> dict[str, object]:
    runtime = installed.RUNTIME
    access.require(
        sorted(p.name for p in runtime.iterdir()) == sorted(NAMES), "unknown runtime entries"
    )
    before = snapshot(runtime)
    pid = int(installed.unit_state("kuna.service")["MainPID"])
    expected = (pid, pwd.getpwnam("kuna").pw_uid, grp.getgrnam("kuna-edge").gr_gid)
    for name in NAMES:
        path = runtime / name
        access.require(stat.S_ISSOCK(path.lstat().st_mode), "not a socket entry")
        # A name in /proc/net/unix survives rename. Connect through the current directory
        # entry to identify its listener by peer credentials without sending a request.
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            probe.connect(str(path))
            credentials = probe.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
            )
            access.require(
                struct.unpack("iII", credentials) == expected, "unproven backend listener"
            )
    access.require(snapshot(runtime) == before, "runtime changed during endpoint identification")
    return before


def check_refusals() -> None:
    observed: object = json.loads((STATE / "boot-observed.json").read_bytes())
    access.require(
        access.is_record(observed) and observed.get("boot_id") == boot_id(),
        "observe this successful boot first",
    )
    runtime = installed.RUNTIME
    live = endpoint_receipt()
    access.require(
        access.is_record(observed) and observed.get("runtime") == live,
        "runtime changed since boot observation",
    )
    installed.stop()
    access.require(snapshot(runtime) == live, "runtime changed before clearing retired endpoints")
    for name in NAMES:
        (runtime / name).unlink()
    private = installed.STORE / ".upload-0-1"
    with private.open("xb") as output:
        output.write(b"must survive pre-start refusal")
    stored = snapshot(installed.STORE)
    results: dict[str, object] = {}

    def refused(label: str, expected_message: str) -> None:
        before = snapshot(runtime)
        previous = installed.unit_state("kuna.service")["InvocationID"]
        gateway_refused()
        state = installed.unit_state("kuna.service")
        invocation = state["InvocationID"]
        access.require(
            installed.unit_state(PREPARER)["ActiveState"] == "active"
            and state["ActiveState"] == "failed"
            and len(invocation) == 32
            and invocation != previous
            and int(invocation, 16) != 0,
            "refusal did not reach a new prepared backend invocation",
        )
        installed.command(["journalctl", "--sync"])
        messages = (
            installed.command(
                [
                    "journalctl",
                    "-b",
                    "--no-pager",
                    "-o",
                    "cat",
                    f"_SYSTEMD_INVOCATION_ID={invocation}",
                    "_SYSTEMD_UNIT=kuna.service",
                    f"_UID={uid}",
                ]
            )
            .decode()
            .splitlines()
        )
        access.require(
            expected_message in messages, "backend verifier did not report the expected refusal"
        )
        access.require(
            snapshot(runtime) == before and snapshot(installed.STORE) == stored,
            "refusal changed fixture",
        )
        results[label] = {"runtime": before, "invocation": invocation, "refusal": expected_message}

    uid = pwd.getpwnam("kuna").pw_uid
    gid = grp.getgrnam("kuna-edge").gr_gid
    for label, owner, group, mode in (
        ("owner", 0, gid, 0o2750),
        ("group", uid, 0, 0o2750),
        ("mode", uid, gid, 0o2700),
    ):
        os.chown(runtime, owner, group)
        runtime.chmod(mode)
        refused(label, "unexpected runtime directory ownership or mode")
    os.chown(runtime, uid, gid)
    runtime.chmod(0o2750)
    for acl in ("u:kunaoutside:r-x", "d:u:kunaoutside:r-x"):
        installed.command(["setfacl", "-m", acl, str(runtime)])
        refused(acl, "unexpected runtime directory ACL")
        installed.command(["setfacl", "-b", str(runtime)])
        installed.command(["setfacl", "-k", str(runtime)])
    foreign = runtime / "foreign"
    foreign.write_bytes(b"not a socket")
    refused("unexpected_name", "runtime directory is occupied")
    foreign.unlink()
    with socket.socket(socket.AF_UNIX) as listener:
        operator = runtime / "operator.sock"
        listener.bind(str(operator))
        os.chown(operator, uid, gid)
        operator.chmod(0o660)
        listener.listen()
        refused("occupied_operator", "runtime directory is occupied")
        listener.setblocking(False)
        try:
            connection, _ = listener.accept()
        except BlockingIOError:
            pass
        else:
            connection.close()
            raise RuntimeError("foreign listener received a connection")
    operator.unlink()
    moved = runtime.with_name("kuna-trial-link-target")
    access.require(not os.path.lexists(moved), "link target conflict")
    runtime.rename(moved)
    runtime.symlink_to(moved)
    target = snapshot(moved)
    refused("symlink", "runtime path is not a real directory")
    access.require(snapshot(moved) == target, "link target changed")
    runtime.unlink()
    moved.rmdir()
    installed.command(["systemctl", "stop", PREPARER])
    gateway_refused()
    access.require(
        not os.path.lexists(runtime) and snapshot(installed.STORE) == stored,
        "inactive preparer repaired layout",
    )
    save(STATE / "refusals.json", {"boot_id": boot_id(), "cases": results, "store": stored})


def retirement_control() -> None:
    # This test-only unit deliberately leaves a bounded child in its cgroup when its
    # main process stops. Never apply KillMode=process to either installed service.
    name = "kuna-trial-retirement.service"
    install_new(
        Path(name),
        b"[Service]\nType=exec\nKillMode=process\nExecStart=/bin/sh -c 'sleep 30 & wait'\n",
    )
    installed.command(["systemctl", "daemon-reload"])
    installed.command(["systemctl", "start", name])
    state = installed.unit_state(name)
    directory = Path("/sys/fs/cgroup") / state["ControlGroup"].lstrip("/")
    deadline = time.monotonic() + 5
    while len((directory / "cgroup.procs").read_text().split()) < 2:
        access.require(time.monotonic() < deadline, "retirement fixture child not observed")
        time.sleep(0.05)
    installed.command(["systemctl", "stop", name])
    state = installed.unit_state(name)
    access.require(
        state["MainPID"] == "0"
        and "populated 1" in (directory / "cgroup.events").read_text().splitlines(),
        "missing live descendant control",
    )
    try:
        installed.retired(name)
    except RuntimeError as error:
        access.require("live descendants" in str(error), "wrong retirement refusal")
    else:
        raise RuntimeError("accepted an occupied cgroup")
    deadline = time.monotonic() + 35
    while directory.exists():
        try:
            if "populated 0" in (directory / "cgroup.events").read_text().splitlines():
                break
        except FileNotFoundError:
            continue
        access.require(time.monotonic() < deadline, "fixture did not retire")
        time.sleep(0.1)
    installed.retired(name)
    (installed.UNIT_DIRECTORY / name).unlink()
    installed.command(["systemctl", "daemon-reload"])
    save(STATE / "retirement.json", state)


def arm_conflict() -> None:
    # The fixture runs in the next boot before the first production mkdir. It records
    # the sentinel and directory inodes while they still exist on that boot's /run.
    source = Path(__file__).resolve()
    access.require(
        source == Path("/opt/kuna-package-check/test_installed_boot.py"),
        "install the observer at the documented path",
    )
    install_new(
        FIXTURE,
        f"[Service]\nReadWritePaths={STATE}\nExecStartPre=/usr/bin/python3 -EB {source} seed-conflict\n".encode(),
    )
    installed.command(["systemctl", "daemon-reload"])


def seed_conflict() -> None:
    require_new_boot("refusals.json")
    installed.RUNTIME.mkdir(mode=0o700)
    (installed.RUNTIME / "foreign").write_bytes(b"existing directory must survive boot")
    save(
        STATE / "conflict-before.json",
        {"boot_id": boot_id(), "runtime": snapshot(installed.RUNTIME)},
    )


def observe_conflict() -> None:
    before: object = json.loads((STATE / "conflict-before.json").read_bytes())
    refusals: object = json.loads((STATE / "refusals.json").read_bytes())
    access.require(
        access.is_record(before)
        and before.get("boot_id") == boot_id()
        and before.get("runtime") == snapshot(installed.RUNTIME),
        "preparation changed conflict",
    )
    access.require(
        access.is_record(refusals) and refusals.get("store") == snapshot(installed.STORE),
        "failed boot changed store",
    )
    state = installed.retired(PREPARER)
    access.require(
        state["ActiveState"] == "failed" and state["ExecMainStatus"] != "0", "preparer did not fail"
    )
    for unit in installed.UNITS:
        installed.retired(unit)
    save(STATE / "conflict-observed.json", {"boot_id": boot_id(), "preparer": state})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("prepare", "observe", "refusals", "seed-conflict", "observe-conflict")
    )
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    access.require(os.geteuid() == 0, "authorized guest root required")
    os.umask(0o077)
    expected = Path("/etc/kuna-package-qualification").read_text().strip()
    if args.phase != "seed-conflict":
        access.require(
            os.environ.get("KUNA_ISOLATED_PACKAGE_TEST") == "1", "explicit guest opt-in required"
        )
    if args.phase == "prepare":
        if args.archive is None:
            parser.error("prepare needs --archive")
        prepare(args.archive, expected)
        return
    access.require(
        STATE.lstat().st_mode == stat.S_IFDIR | 0o700 and STATE.stat().st_uid == 0,
        "private trial state required",
    )
    trial = installed.InstalledTrial(STATE / "input.tar.gz", expected, STATE)
    installed.check_archive(trial.private_archive, expected)
    if args.phase == "observe":
        observe(trial)
    elif args.phase == "refusals":
        retirement_control()
        check_refusals()
        arm_conflict()
    elif args.phase == "seed-conflict":
        seed_conflict()
    else:
        observe_conflict()


if __name__ == "__main__":
    main()
