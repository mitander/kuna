"""Read-only precondition for installed backend startup under the service identity."""

import errno
import grp
import os
import pwd
import stat


def main() -> None:
    owner = pwd.getpwnam("kuna").pw_uid
    group = grp.getgrnam("kuna-edge").gr_gid
    if owner == 0 or os.geteuid() != owner or os.getegid() != group:
        raise SystemExit("unexpected backend identity")

    try:
        directory = os.open("/run/kuna", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        if error.errno in (errno.ENOTDIR, errno.ELOOP):
            raise SystemExit("runtime path is not a real directory") from error
        raise
    try:
        meta = os.fstat(directory)
        if (meta.st_uid, meta.st_gid, stat.S_IMODE(meta.st_mode)) != (owner, group, 0o2750):
            raise SystemExit("unexpected runtime directory ownership or mode")
        if {"system.posix_acl_access", "system.posix_acl_default"}.intersection(
            os.listxattr(directory)
        ):
            raise SystemExit("unexpected runtime directory ACL")
        with os.scandir(directory) as entries:
            if next(entries, None) is not None:
                raise SystemExit("runtime directory is occupied")
    finally:
        os.close(directory)


if __name__ == "__main__":
    main()
