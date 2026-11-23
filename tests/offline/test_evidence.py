"""Challenge common identity and post-retirement completion independently of dispatch."""

import os
import shutil
import subprocess
import sys
import unittest
from copy import deepcopy
from pathlib import Path

from kuna_tooling.evidence_json import array, object_record
from kuna_tooling.verify_evidence import verify_assembled_data

from .evidence_fixture import EvidenceFixture, sha256


class AssembledEvidenceTests(EvidenceFixture):
    def assembled(self, suite: str | None) -> None:
        self.artifacts = self.run_root
        for directory in ("client", "bench", "protected"):
            if (self.run_root / directory).exists():
                shutil.rmtree(self.run_root / directory)
        phases = ["bootstrap", "setup", "ci", "native", "replay", "replay-again", "versions"]
        if suite is not None:
            self.artifacts = self.run_root / suite
            self.artifacts.mkdir()
            if suite == "client":
                phases += ["client-clone", "client-identity", "client-prepare", "client-journey"]
                # No replica of client semantics. Its live entry point owns those checks.
                self.identity("client-identity.json", {"profile": "pinned client"})
                self.json("client-completed.json", {"completed": True})
            elif suite == "protected":
                phases += [
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "protected-transport",
                    "protected-client",
                ]
                self.identity("client/identity.json", {"transport": "nginx-tls-unix"})
                self.json("client/completed.json", {"completed": True})
            elif suite == "bench":
                self.identity("benchmark-identity.json", {"repetitions": 1})
                self.json("benchmark-completed.json", {"completed": True, "repetitions": 1})
                phases += ["benchmark"]
            else:
                self.fail("unknown fixture suite")
        self.artifacts = self.run_root
        records: list[dict[str, object]] = []
        for name in phases:
            record: dict[str, object] = {"name": name, "status": "passed", "log": name + ".log"}
            if name in ("replay", "replay-again"):
                record["output"] = name + ".json"
            records.append(record)
            self.write(name + ".log", b"phase output\n")
        self.summary: dict[str, object] = {
            "suite": suite,
            "source_manifest_sha256": self.source_sha256,
            "binary_sha256": self.binary_sha256,
            "phases": records,
        }

    def verify(self) -> None:
        verify_assembled_data(self.run_root, self.source, self.summary)

    def test_outer_acceptance_does_not_import_client_or_workload_implementations(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from kuna_tooling import verify_evidence; unexpected = {'kuna_tooling.client', 'kuna_tooling.client_evidence', 'kuna_tooling.ripgrep', 'kuna_tooling.compiler_probe', 'kuna_tooling.client_fixture', 'kuna_tooling.benchmark', 'kuna_tooling.benchmark_evidence', 'kuna_tooling.run'} & sys.modules.keys(); assert not unexpected, unexpected",
            ],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_selected_work_accepts_complete_identity_and_post_retirement_completion(self) -> None:
        for suite in (None, "client", "bench", "protected"):
            self.assembled(suite)
            self.verify()
        for suite, diagnostic, completion in (
            ("client", "results.json", "client-completed.json"),
            ("bench", "bench-repeat-0/benchmark.json", "benchmark-completed.json"),
            ("protected", "client/results.json", "client/completed.json"),
        ):
            self.assembled(suite)
            self.write(
                f"{suite}/{diagnostic}", b"diagnostic file is not a second acceptance format"
            )
            self.verify()
            (self.artifacts / suite / completion).unlink()
            with self.assertRaises(OSError):
                self.verify()

    def test_protected_entrypoint_binds_its_own_identity_without_client_cli_files(self) -> None:
        self.assembled("protected")
        client = self.run_root / "protected/client"
        self.assertFalse((client / "client-identity.json").exists())
        self.assertFalse((client / "client-completed.json").exists())
        self.verify()
        identity = self.read_record("protected/client/identity.json")
        for field in ("binary_sha256", "source_manifest_sha256"):
            self.json("protected/client/identity.json", {**identity, field: "0" * 64})
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "source/binary identity"),
            ):
                self.verify()
        self.json("protected/client/identity.json", identity)
        (client / "identity.json").unlink()
        with self.assertRaises(OSError):
            self.verify()

    def test_missing_failed_or_wrong_phase_selection_cannot_complete(self) -> None:
        self.assembled("client")
        original = deepcopy(self.summary)
        phases = array(original["phases"])
        corruptions: list[dict[str, object]] = [
            {"suite": None},
            {"phases": []},
            {"phases": phases[:-1]},
            {"phases": [*phases, phases[0]]},
        ]
        for changes in corruptions:
            self.summary = {**original, **changes}
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.verify()
        self.summary = deepcopy(original)
        object_record(array(self.summary["phases"])[0])["status"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete phase"):
            self.verify()
        self.summary = original
        (self.run_root / "ci.log").unlink()
        with self.assertRaises(OSError):
            self.verify()

    def test_paths_and_retired_or_combined_selections_are_rejected(self) -> None:
        self.assembled("client")
        client = self.artifacts / "client"
        client.rename(self.artifacts / "elsewhere")
        client.symlink_to(self.artifacts / "elsewhere", target_is_directory=True)
        with self.assertRaises(OSError):
            self.verify()
        for suite in ("../elsewhere", "reuse", "history", ["client"], ["client", "bench"]):
            self.summary["suite"] = suite
            with self.subTest(suite=suite), self.assertRaisesRegex(ValueError, "unknown suite"):
                self.verify()

    def test_protected_identity_rejects_a_link_above_the_client_directory(self) -> None:
        self.assembled("protected")
        protected = self.run_root / "protected"
        protected.rename(self.run_root / "outside")
        protected.symlink_to(self.run_root / "outside", target_is_directory=True)
        with self.assertRaises(OSError):
            self.verify()

    def test_source_bytes_inventory_and_binary_are_independent_of_labels(self) -> None:
        self.assembled(None)
        path = self.source / "tests/fixture.py"
        original = path.read_bytes()
        path.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "source contents differ"):
            self.verify()
        path.write_bytes(original)
        extra = self.source / "tests/new.py"
        extra.write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        extra.unlink()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        path.write_bytes(original)
        self.write("kuna", b"wrong executable")
        with self.assertRaisesRegex(ValueError, "executable digest differs"):
            self.verify()

    def test_rehashing_an_incomplete_manifest_does_not_hide_omitted_source(self) -> None:
        self.assembled(None)
        manifest = b"".join(
            (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)[1:]
        )
        self.write("source-sha256.txt", manifest)
        self.summary["source_manifest_sha256"] = sha256(manifest)
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

    def test_clippy_policy_changes_invalidate_source_and_replay_identity(self) -> None:
        self.assembled(None)
        self.verify()

        changed_policy = b"allow-unwrap-in-tests = false\n"
        (self.source / "clippy.toml").write_bytes(changed_policy)
        with self.assertRaisesRegex(ValueError, r"source contents differ: clippy\.toml"):
            self.verify()

        updated_inputs = {**self.inputs, "clippy.toml": changed_policy}
        manifest = "".join(
            f"{sha256(contents)}  {path}\n" for path, contents in sorted(updated_inputs.items())
        ).encode()
        self.write("source-sha256.txt", manifest)
        self.summary["source_manifest_sha256"] = sha256(manifest)
        with self.assertRaisesRegex(ValueError, "replay source identity differs"):
            self.verify()

    def test_rehashing_manifest_cannot_hide_omitted_clippy_policy(self) -> None:
        self.assembled(None)
        manifest = b"".join(
            line
            for line in (self.artifacts / "source-sha256.txt")
            .read_bytes()
            .splitlines(keepends=True)
            if not line.endswith(b"  clippy.toml\n")
        )
        self.write("source-sha256.txt", manifest)
        self.summary["source_manifest_sha256"] = sha256(manifest)
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()

    def test_replay_semantics_remain_rust_owned_but_all_diagnostic_bytes_must_match(self) -> None:
        self.assembled(None)
        capture = deepcopy(self.replay)
        capture.update(simulation={"producer_owned": [1, 2]}, debug={"producer_owned": True})
        object_record(capture["bookmark"]).update(
            config={"producer_owned": True}, scheduler_version=99
        )
        self.write_replays(capture)
        self.verify()
        capture["debug"] = {"producer_owned": False}
        self.json("replay-again.json", capture)
        with self.assertRaisesRegex(ValueError, "replay differs"):
            self.verify()

    def test_replay_requires_requested_parameters_and_build_identity(self) -> None:
        self.assembled(None)
        corruptions: list[tuple[tuple[str, ...], object]] = [
            (("status",), "failed"),
            (("status",), None),
            (("bookmark",), []),
            (("bookmark", "schema_version"), 1),
            (("bookmark", "schema_version"), True),
            (("bookmark", "source_sha256"), "d" * 64),
            (("bookmark", "source_sha256"), "bad"),
            (("bookmark", "compiler_version"), ""),
            (("bookmark", "target"), ""),
            (("bookmark", "seed"), 8),
            (("bookmark", "seed"), "7"),
            (("bookmark", "event_prefix"), 0),
            (("bookmark", "event_prefix"), True),
            (("bookmark", "debug_stage"), "slot_reused"),
        ]
        for keys, value in corruptions:
            capture = deepcopy(self.replay)
            parent = capture
            for key in keys[:-1]:
                parent = object_record(parent[key])
            if value is None:
                del parent[keys[-1]]
            else:
                parent[keys[-1]] = value
            self.write_replays(capture)
            with self.subTest(keys=keys, value=value), self.assertRaises((ValueError, KeyError)):
                self.verify()
        self.write_replays(self.replay)
        self.verify()

    def test_completion_and_measurement_identity_cannot_be_forged_by_labels(self) -> None:
        for suite, name, fields in (
            ("client", "client-completed.json", {"completed": False}),
            ("client", "client-identity.json", {"configuration_sha256": "0" * 64}),
            ("client", "client-identity.json", {"binary_sha256": "f" * 64}),
            ("bench", "benchmark-completed.json", {"repetitions": 2}),
            ("bench", "benchmark-identity.json", {"binary_sha256": "f" * 64}),
        ):
            self.assembled(suite)
            self.artifacts = self.run_root / suite
            self.json(name, {**self.read_record(name), **fields})
            self.artifacts = self.run_root
            with self.subTest(suite=suite, name=name), self.assertRaises(ValueError):
                self.verify()


if __name__ == "__main__":
    unittest.main()
