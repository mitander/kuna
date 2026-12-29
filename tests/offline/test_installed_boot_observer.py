"""Controls for observation across reboot. No service or privileged operation runs here."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import test_installed_boot as boot
import test_installed_package as installed


def test_boot_observation_requires_a_new_kernel_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(boot, "STATE", tmp_path)
    monkeypatch.setattr(boot, "boot_id", lambda: "same")
    boot.save(tmp_path / "prepared.json", {"boot_id": "same"})
    trial = Mock(spec=installed.InstalledTrial)
    with pytest.raises(RuntimeError, match="same kernel boot"):
        boot.observe(trial)
    assert not trial.mock_calls
    assert not (tmp_path / "boot-observed.json").exists()


def test_runtime_acl_check_rejects_default_acl_despite_valid_access_entries() -> None:
    directory = b"user::rwx\ngroup::r-x\nother::---\n"
    default = directory

    def getfacl(arguments: list[str]) -> bytes:
        if arguments[-1] == "/run/kuna":
            # POSIXLY_CORRECT hides the default ACL unless explicitly requested.
            return default if "-d" in arguments else directory
        assert arguments[-1] in ("/run/kuna/data.sock", "/run/kuna/operator.sock")
        return b"user::rw-\ngroup::rw-\nother::---\n"

    with patch.object(installed, "command", getfacl):
        with pytest.raises(RuntimeError, match="unexpected installed default ACL"):
            boot.check_runtime_acls()
        default = b"\n"
        boot.check_runtime_acls()


@pytest.mark.parametrize(
    ("boot_id", "inode"), [("new", 11), ("old", 10)], ids=["changed-inode", "changed-boot"]
)
def test_conflict_requires_original_inode_and_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boot_id: str, inode: int
) -> None:
    boot.save(tmp_path / "conflict-before.json", {"boot_id": "new", "runtime": {"inode": 10}})
    boot.save(tmp_path / "refusals.json", {})
    monkeypatch.setattr(boot, "STATE", tmp_path)
    monkeypatch.setattr(boot, "boot_id", lambda: boot_id)
    monkeypatch.setattr(boot, "snapshot", Mock(return_value={"inode": inode}))
    with pytest.raises(RuntimeError, match="preparation changed conflict"):
        boot.observe_conflict()
    assert not (tmp_path / "conflict-observed.json").exists()
