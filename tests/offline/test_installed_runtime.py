"""Exercise the Linux pre-start policy without changing host accounts or /run."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from config import check_runtime, check_verifier


@pytest.fixture(autouse=True)
def service_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = SimpleNamespace(pw_uid=1001)
    group = SimpleNamespace(gr_gid=1002)
    monkeypatch.setattr(check_runtime.pwd, "getpwnam", Mock(return_value=owner))
    monkeypatch.setattr(check_runtime.grp, "getgrnam", Mock(return_value=group))
    monkeypatch.setattr(os, "geteuid", lambda: owner.pw_uid)
    monkeypatch.setattr(os, "getegid", lambda: group.gr_gid)


def test_root_backend_identity_is_never_accepted() -> None:
    with (
        patch.object(check_runtime.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=0)),
        patch.object(os, "geteuid", return_value=0),
        pytest.raises(SystemExit, match="identity"),
    ):
        check_runtime.main()


def test_backend_requires_empty_real_directory_without_acls(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    # chmod can silently clear setgid if the parent supplied a group we don't belong to.
    os.chown(runtime, -1, os.getgid())
    real_open, fstat = os.open, os.fstat

    def open_directory(name: str, flags: int) -> int:
        assert name == "/run/kuna"
        return real_open(runtime, flags)

    def metadata(fd: int) -> SimpleNamespace:
        return SimpleNamespace(st_uid=1001, st_gid=1002, st_mode=fstat(fd).st_mode)

    with (
        patch.object(os, "open", open_directory),
        patch.object(os, "fstat", metadata),
        patch.object(os, "listxattr", create=True) as attrs,
    ):
        for mode in (0o750, 0o2700):
            runtime.chmod(mode)
            with pytest.raises(SystemExit, match="mode"):
                check_runtime.main()
        runtime.chmod(0o2750)
        for acl in ("system.posix_acl_access", "system.posix_acl_default"):
            attrs.return_value = [acl]
            with pytest.raises(SystemExit, match="ACL"):
                check_runtime.main()
        attrs.return_value = []
        check_runtime.main()

        occupied = runtime / "operator.sock"
        occupied.write_bytes(b"foreign")
        with pytest.raises(SystemExit, match="occupied"):
            check_runtime.main()
        occupied.unlink()
        runtime.rename(tmp_path / "target")
        runtime.symlink_to("target")
        with pytest.raises(SystemExit, match="not a real directory"):
            check_runtime.main()


@pytest.mark.parametrize("case", ["absent", "occupied", "dangling", "mode", "acl", "parent"])
def test_verifier_refuses_unsafe_parents_and_occupied_names(
    tmp_path: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "proxy"
    verifier = instance / "verifier"
    verifier.mkdir(parents=True)
    instance.chmod(0o700)
    verifier.chmod(0o750 if case == "mode" else 0o700)
    endpoint = verifier / "check.sock"
    monkeypatch.setattr(check_verifier, "INSTANCE", instance)
    monkeypatch.setattr(check_verifier, "ENDPOINT", endpoint)
    if case == "occupied":
        endpoint.write_bytes(b"not a socket")
    if case == "dangling":
        endpoint.symlink_to("missing")
    before = endpoint.lstat() if os.path.lexists(endpoint) else None

    # Bind ownership to the opened directory, not the order of fstat calls.
    fstat = os.fstat

    def metadata(fd: int) -> SimpleNamespace:
        meta = fstat(fd)
        if os.path.samestat(meta, tmp_path.stat()):
            return SimpleNamespace(st_uid=0, st_gid=0, st_mode=0o755)
        uid = 0 if case == "parent" and os.path.samestat(meta, instance.stat()) else 1001
        return SimpleNamespace(st_uid=uid, st_gid=1002, st_mode=meta.st_mode)

    attrs = ["system.posix_acl_default"] if case == "acl" else []
    with (
        patch.object(os, "fstat", metadata),
        patch.object(os, "listxattr", return_value=attrs, create=True),
    ):
        if case == "absent":
            check_verifier.prepare()
        else:
            with pytest.raises(SystemExit, match="verifier"):
                check_verifier.prepare()
    if before is not None:
        assert os.path.samestat(before, endpoint.lstat())
    else:
        assert not os.path.lexists(endpoint)
