"""Protected qualification must fail rather than accept absent tools or skipped tests."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
import test_protected_access
from test_protected_access import main

_SETUP = Path(__file__).resolve().parents[1] / "setup-protected.sh"
_TOOLS = dict.fromkeys(("NGINX_BINARY", "HTPASSWD_BINARY", "OPENSSL_BINARY"), sys.executable)


def _setup(root: Path, source: Path, *, fail_apt: str = "") -> subprocess.CompletedProcess[bytes]:
    # Never make the host's apt-get or downloader available to setup.
    return subprocess.run(
        ["/bin/bash", _SETUP, root / "tools", source],
        cwd=root,
        env={"PATH": str(root), "CONTROL": str(root), "FAIL_APT": fail_apt},
        capture_output=True,
        timeout=10 if fail_apt else 5,
    )


@pytest.mark.parametrize("failure", ["update", "download"])
def test_index_refresh_is_private_and_failures_stop_provisioning(
    tmp_path: Path, failure: str
) -> None:
    (tmp_path / "mkdir").symlink_to("/bin/mkdir")
    apt = tmp_path / "apt-get"
    apt.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$APT_CONFIG" > "$CONTROL/$1"\n'
        'test "$1" != "$FAIL_APT" || exit 17\n'
    )
    apt.chmod(0o755)
    tools = tmp_path / "tools"
    sources = tmp_path / "distribution.sources"
    sources.write_text("Types: deb\n")
    result = _setup(tmp_path, sources, fail_apt=failure)
    assert result.returncode == 17
    assert (tmp_path / "download").exists() == (failure == "download")
    config = Path((tmp_path / "update").read_text().strip())
    assert config.parent == tools
    assert set(config.read_text().splitlines()) == {
        f'Dir::Etc::Parts "{tools}/apt/empty";',
        'Dir::Etc::main "/dev/null";',
        f'Dir::Etc::sourcelist "{sources}";',
        f'Dir::Etc::sourceparts "{tools}/apt/empty";',
        f'Dir::State::lists "{tools}/apt/lists";',
        f'Dir::Cache "{tools}/apt/cache";',
        'APT::Update::Error-Mode "any";',
    }


def test_invalid_sources_fail_before_creating_the_tool_root(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    (tmp_path / "mkdir").symlink_to("/bin/mkdir")
    unsafe = tmp_path / 'source"; injected'
    unsafe.touch()
    (tmp_path / "relative.sources").touch()
    for source in (tmp_path / "missing", unsafe, Path("relative.sources")):
        result = _setup(tmp_path, source)
        assert result.returncode == 2
        assert os.fsencode(source) not in result.stdout + result.stderr
        assert not tools.exists()


@pytest.mark.parametrize("problem", [*_TOOLS, "OpenSSL 3"])
def test_tool_failure_prevents_test_execution(problem: str) -> None:
    version = subprocess.CompletedProcess([], 0, "OpenSSL 1.1.1\n")
    available = {name: path for name, path in _TOOLS.items() if name != problem}
    with (
        patch.dict(os.environ, available, clear=True),
        patch.object(subprocess, "run", return_value=version),
        patch.object(unittest, "main", side_effect=AssertionError("unexpected test run")),
        pytest.raises(RuntimeError, match=problem),
    ):
        main()


_CONTROL = "test_upstream_headers_keepalive_and_lost_reply_are_not_retried"
_CONTROL_ID = f"test_protected_access.ProtectedAccessTests.{_CONTROL}"
_MISSING = f"missing: {_CONTROL_ID}"
_UNEXPECTED = "unexpected: test_protected_access.ProtectedAccessTests.test_extra"


@pytest.mark.parametrize(
    ("state", "selection", "mismatches"),
    [
        ("passed", [_CONTROL], []),
        ("missing", [], [_MISSING]),
        ("added", [_CONTROL, "test_extra"], [_UNEXPECTED]),
        ("duplicate", [_CONTROL, _CONTROL], [f"duplicate: {_CONTROL_ID}"]),
        ("substituted", [_CONTROL], [_MISSING, "unexpected: unrelated.case"]),
        ("skipped", [_CONTROL], [_MISSING]),
        ("failed", [_CONTROL], [_MISSING]),
        ("retirement-failed", [_CONTROL], [_MISSING]),
    ],
)
def test_only_the_complete_successful_inventory_qualifies(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
    selection: list[str],
    mismatches: list[str],
) -> None:
    def passed(case: unittest.TestCase) -> None:
        pass

    def control(case: unittest.TestCase) -> None:
        if state == "substituted":
            monkeypatch.setattr(case, "id", lambda: "unrelated.case")
        elif state == "skipped":
            case.skipTest("control")
        elif state == "failed":
            case.fail("control")
        elif state == "retirement-failed":
            case.addCleanup(case.fail, "fixture did not retire")

    cases = test_protected_access.ProtectedAccessTests
    names = list(unittest.defaultTestLoader.getTestCaseNames(cases))
    names.remove(_CONTROL)
    for name in ("setUp", *names, "test_extra"):
        monkeypatch.setattr(cases, name, passed, raising=False)
    monkeypatch.setattr(cases, _CONTROL, control)
    monkeypatch.setattr(cases, "__unittest_skip__", False, raising=False)

    # unittest.main resolves CLI names against the module running as __main__.
    argv = [f"ProtectedAccessTests.{name}" for name in names + selection]
    monkeypatch.setitem(sys.modules, "__main__", test_protected_access)
    monkeypatch.setattr(sys, "argv", ["test_protected_access.py", *argv])
    version = subprocess.CompletedProcess([], 0, "OpenSSL 3.5.0\n")
    with patch.dict(os.environ, _TOOLS), patch.object(subprocess, "run", return_value=version):
        exit_code = main()

    output, errors = capsys.readouterr()
    assert exit_code == (0 if state == "passed" else 1), output + errors
    if state == "retirement-failed":
        assert "fixture did not retire" in errors
    assert ("inventory mismatch" in output) == bool(mismatches)
    if mismatches:
        assert [line.strip() for line in output.splitlines()[1:]] == mismatches
