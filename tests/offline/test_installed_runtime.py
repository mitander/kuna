"""Exercise the Linux pre-start policy without changing host accounts or /run."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config import check_runtime


class RuntimeCheckTests(unittest.TestCase):
    def test_only_empty_real_directory_with_expected_metadata_is_accepted(self) -> None:
        owner, group = 1001, 1002
        real_open, real_stat = os.open, os.fstat

        def service_owned(fd: int) -> SimpleNamespace:
            return SimpleNamespace(st_uid=owner, st_gid=group, st_mode=real_stat(fd).st_mode)

        for case, message in (
            ("empty", None),
            ("mode", "mode"),
            ("access", "ACL"),
            ("default", "ACL"),
            ("occupied", "occupied"),
            ("link", "not a real directory"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                runtime = root / "runtime"
                runtime.mkdir()
                runtime.chmod(0o2700 if case == "mode" else 0o2750)
                if case == "occupied":
                    (runtime / "operator.sock").touch()
                path = root / "alias" if case == "link" else runtime
                if case == "link":
                    path.symlink_to(runtime)
                attrs = ["system.posix_acl_" + case] if case in ("access", "default") else []

                def open_directory(name: str, flags: int, fixture: Path = path) -> int:
                    self.assertEqual(name, "/run/kuna")
                    return real_open(fixture, flags)

                with (
                    patch.object(
                        check_runtime.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=owner)
                    ),
                    patch.object(
                        check_runtime.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=group)
                    ),
                    patch.object(os, "geteuid", return_value=owner),
                    patch.object(os, "getegid", return_value=group),
                    patch.object(os, "fstat", side_effect=service_owned),
                    patch.object(os, "open", side_effect=open_directory),
                    patch.object(os, "listxattr", return_value=attrs, create=True),
                ):
                    if message is None:
                        check_runtime.main()
                    else:
                        with self.assertRaisesRegex(SystemExit, message):
                            check_runtime.main()

    def test_root_service_identity_is_never_accepted(self) -> None:
        with (
            patch.object(check_runtime.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=0)),
            patch.object(check_runtime.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=1002)),
            patch.object(os, "geteuid", return_value=0),
            patch.object(os, "getegid", return_value=1002),
            self.assertRaisesRegex(SystemExit, "identity"),
        ):
            check_runtime.main()
