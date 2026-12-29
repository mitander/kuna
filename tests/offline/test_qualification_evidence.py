"""Challenge the real checker without replaying the coordinator for each corrupt file."""

import json
import shutil
import unittest
from pathlib import Path

import pytest
import test_protected_access
from kuna_tooling.evidence_json import object_record, records
from kuna_tooling.run import Suite
from kuna_tooling.source import source_manifest
from kuna_tooling.verify_evidence import verify_assembled_data

from offline.qualification_fixture import (
    BINARY,
    PHASES,
    WORKLOAD_FILES,
    identity,
    make_source,
    manifest,
    replay,
    sha256,
)


def write(path: Path, record: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


class Evidence:
    def __init__(self, root: Path, suite: Suite | None = None) -> None:
        self.source = root / "source"
        self.files = root / "artifacts"
        self.files.mkdir()
        self.summary: dict[str, object] = {"suite": suite, "binary_sha256": sha256(BINARY)}
        self.replace_manifest(make_source(self.source))
        (self.files / "kuna").write_bytes(BINARY)
        (self.files / "binary-sha256.txt").write_text(f"{sha256(BINARY)}  kuna\n")
        phases: list[dict[str, str]] = []
        for name in PHASES[suite]:
            phase = {"name": name, "status": "passed", "log": f"{name}.log"}
            (self.files / phase["log"]).touch()
            if name in ("replay", "replay-again"):
                phase["output"] = f"{name}.json"
                write(self.files / phase["output"], replay())
            phases.append(phase)
        self.summary["phases"] = phases

        self.profile: dict[str, object] = {"profile": "pinned client"}
        if suite in ("transport", "protected", "capacity"):
            templates = {
                "config_sha256": sha256((self.source / "config/protected.nginx.conf").read_bytes()),
                "verifier_config_sha256": sha256(
                    (self.source / "config/verifier.conf").read_bytes()
                ),
            }
            nginx = sha256(b"nginx")
            self.profile = {"transport": "nginx-tls-unix", "nginx_sha256": nginx, **templates}
            cases = test_protected_access.ProtectedAccessTests
            for case in unittest.defaultTestLoader.getTestCaseNames(cases):
                name = f"ProtectedAccessTests.{case}"
                write(
                    self.files / f"protected/transport/{name}.json",
                    {
                        "test": f"__main__.{name}",
                        "kuna_sha256": sha256(BINARY),
                        "proxy_sha256": nginx,
                        **templates,
                    },
                )
        if suite is not None and suite in WORKLOAD_FILES:
            path, completion, _ = WORKLOAD_FILES[suite]
            write(self.files / path, identity(self.source_digest, self.profile))
            write(self.files / completion, {"completed": True})

    def replace_manifest(self, data: bytes) -> None:
        (self.files / "source-sha256.txt").write_bytes(data)
        self.source_digest = sha256(data)
        self.summary["source_manifest_sha256"] = self.source_digest

    def verify(self) -> None:
        verify_assembled_data(self.files, self.source, self.summary)


@pytest.mark.parametrize("suite", WORKLOAD_FILES)
def test_workload_requires_matching_identity_and_completion(tmp_path: Path, suite: Suite) -> None:
    run = Evidence(tmp_path, suite)
    path, completion, diagnostic = (run.files / p for p in WORKLOAD_FILES[suite])
    run.verify()
    for field in ("binary_sha256", "source_manifest_sha256", "configuration_sha256"):
        write(path, {**identity(run.source_digest, run.profile), field: "0" * 64})
        with pytest.raises(ValueError, match="measurement"):
            run.verify()
    path.unlink()
    with pytest.raises(FileNotFoundError):
        run.verify()

    write(path, identity(run.source_digest, run.profile))
    for diagnostics in (False, True):
        if diagnostics:
            diagnostic.write_bytes(b"not a second acceptance format")
        write(completion, {"completed": True})
        run.verify()
        write(completion, {"completed": False})
        with pytest.raises(ValueError, match="missing completion"):
            run.verify()
    completion.unlink()
    with pytest.raises(FileNotFoundError):
        run.verify()


@pytest.mark.parametrize("suite", ["transport", "protected", "capacity"])
def test_transport_binds_every_case_to_the_same_inputs(tmp_path: Path, suite: Suite) -> None:
    run = Evidence(tmp_path, suite)
    run.verify()
    case = "test_verifier_loss_fails_closed_before_backend_access"
    path = run.files / f"protected/transport/ProtectedAccessTests.{case}.json"
    original = object_record(json.loads(path.read_bytes()))
    for field in ("test", "kuna_sha256", "config_sha256", "verifier_config_sha256", "proxy_sha256"):
        write(path, {**original, field: "0" * 64})
        with pytest.raises(ValueError, match="transport"):
            run.verify()
    path.unlink()
    with pytest.raises(FileNotFoundError):
        run.verify()


@pytest.mark.parametrize("suite", ["protected", "capacity"])
def test_transport_rejects_rehashed_profile_mismatches(tmp_path: Path, suite: Suite) -> None:
    run = Evidence(tmp_path, suite)
    for field in ("transport", "nginx_sha256", "config_sha256", "verifier_config_sha256"):
        missing = run.profile.copy()
        del missing[field]
        for profile in (
            missing,
            {**missing, field: "plain" if field == "transport" else sha256(b"other")},
        ):
            write(run.files / WORKLOAD_FILES[suite][0], identity(run.source_digest, profile))
            with pytest.raises(ValueError, match="transport profile"):
                run.verify()


def test_phase_inventory_requires_exact_selection_and_logs(tmp_path: Path) -> None:
    run = Evidence(tmp_path, "transport")
    for suite in (None, "client", "protected", "capacity", "../elsewhere", ["client", "capacity"]):
        with pytest.raises(ValueError, match=r"inventory|unknown"):
            verify_assembled_data(run.files, run.source, {**run.summary, "suite": suite})
    phases = records(run.summary["phases"])
    for invalid in ([], phases[:-1], [*phases, phases[0]]):
        with pytest.raises(ValueError, match="inventory"):
            verify_assembled_data(run.files, run.source, {**run.summary, "phases": invalid})
    phases[0]["status"] = "failed"
    with pytest.raises(ValueError, match="incomplete phase"):
        run.verify()
    phases[0]["status"] = "passed"
    (run.files / "ci.log").unlink()
    with pytest.raises(FileNotFoundError):
        run.verify()


@pytest.mark.parametrize("suite", ["client", "protected"])
def test_workload_rejects_symlinked_directories(tmp_path: Path, suite: Suite) -> None:
    run = Evidence(tmp_path, suite)
    directory = run.files / suite
    directory.rename(tmp_path / "elsewhere")
    directory.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(OSError, match=suite):
        run.verify()


@pytest.mark.parametrize(
    "name,file_size_mib_max",
    [("kuna", 128), ("source-sha256.txt", 4)],
    ids=["binary", "source-manifest"],
)
def test_file_size_limit_is_checked_before_digest(
    tmp_path: Path, name: str, file_size_mib_max: int
) -> None:
    run = Evidence(tmp_path)
    with (run.files / name).open("wb") as stream:
        stream.truncate(file_size_mib_max * 1024**2 + 1)
    with pytest.raises(ValueError, match="exceeds byte bound"):
        run.verify()


def test_inventory_requires_packages_and_the_retained_executable(tmp_path: Path) -> None:
    run = Evidence(tmp_path)
    crates = run.source / "crates"
    (crates / ".DS_Store").touch()
    scratch = crates / "scratch"
    (scratch / "src").mkdir(parents=True)
    (scratch / "src/lib.rs").touch()
    run.verify()
    (scratch / "Cargo.toml").touch()
    with pytest.raises(ValueError, match="inventory differs"):
        run.verify()
    shutil.rmtree(scratch / "src")
    with pytest.raises(ValueError, match="missing package source directory"):
        run.verify()
    (scratch / "Cargo.toml").unlink()
    replacement = b"wrong executable"
    (run.files / "kuna").write_bytes(replacement)
    with pytest.raises(ValueError, match="executable digest differs"):
        run.verify()
    (run.files / "binary-sha256.txt").write_text(f"{sha256(replacement)}  kuna\n")
    with pytest.raises(ValueError, match="executable digest differs"):
        run.verify()


def test_manifest_rejects_missing_inputs_even_after_rehashing(tmp_path: Path) -> None:
    run = Evidence(tmp_path)
    lines = manifest(run.source).splitlines(keepends=True)
    for name in (
        ".cargo/config.toml",
        "clippy.toml",
        "README.md",
        "STYLE.md",
        "docs/configuration.md",
        "docs/testing/evidence.md",
        "xtask/src/package/README.md.in",
    ):
        run.replace_manifest(
            b"".join(line for line in lines if not line.endswith(f"  {name}\n".encode()))
        )
        with pytest.raises(ValueError, match="inventory differs"):
            run.verify()


def test_manifest_detects_added_and_removed_python_inputs(tmp_path: Path) -> None:
    run = Evidence(tmp_path)
    original = run.source / "tests/offline/test_qualification_evidence.py"
    added = original.with_name("new.py")
    added.touch()
    with pytest.raises(ValueError, match="inventory differs"):
        run.verify()
    added.unlink()
    run.verify()
    original.unlink()
    with pytest.raises(ValueError, match="inventory differs"):
        run.verify()


def test_manifest_includes_guides_and_tests_outside_replay_identity(
    tmp_path: Path,
) -> None:
    run = Evidence(tmp_path)
    run.verify()
    for name in ("docs/configuration.md", "tests/fixture.py", "clippy.toml"):
        (run.source / name).write_bytes(b"edited")
        with pytest.raises(ValueError, match="source contents differ"):
            run.verify()
        run.replace_manifest(manifest(run.source))
        if name == "clippy.toml":
            with pytest.raises(ValueError, match="replay source identity differs"):
                run.verify()
        else:
            run.verify()
    guide = run.source / "README.md"
    guide.unlink()
    guide.symlink_to(run.files / "kuna")
    with pytest.raises(OSError, match=r"README\.md"):
        source_manifest(run.source)


def test_replay_binds_request_and_build_but_not_debug_layout(tmp_path: Path) -> None:
    run = Evidence(tmp_path)
    capture = replay()
    capture.update(simulation={"producer_owned": [1, 2]}, debug={"producer_owned": True})
    bookmark = object_record(capture["bookmark"])
    bookmark.update(config={"producer_owned": True}, scheduler_version=99)
    first, second = run.files / "replay.json", run.files / "replay-again.json"
    write(first, capture)
    write(second, capture)
    run.verify()
    write(second, {**capture, "debug": {"producer_owned": False}})
    with pytest.raises(ValueError, match="replay differs"):
        run.verify()

    for field, value in (
        ("schema_version", 1),
        ("schema_version", True),
        ("source_sha256", "d" * 64),
        ("source_sha256", "bad"),
        ("compiler_version", ""),
        ("target", ""),
        ("seed", 8),
        ("seed", "7"),
        ("event_prefix", 0),
        ("event_prefix", True),
        ("debug_stage", "slot_reused"),
    ):
        invalid = {**capture, "bookmark": {**bookmark, field: value}}
        write(first, invalid)
        write(second, invalid)
        with pytest.raises(ValueError, match=r"replay|SHA-256"):
            run.verify()
    broken: list[dict[str, object]] = [{"status": "failed"}, {"bookmark": []}]
    for fields in broken:
        write(first, {**capture, **fields})
        write(second, {**capture, **fields})
        with pytest.raises(ValueError, match=r"failed replay|expected JSON object"):
            run.verify()
    del capture["status"]
    write(first, capture)
    write(second, capture)
    with pytest.raises(KeyError, match="status"):
        run.verify()
