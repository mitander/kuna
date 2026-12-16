"""Challenge common identity and post-retirement completion independently of dispatch."""

import shutil
import unittest
from copy import deepcopy

import test_protected_access
from kuna_tooling.evidence_json import array, object_record
from kuna_tooling.source import source_manifest
from kuna_tooling.verify_evidence import verify_assembled_data

from offline.evidence_fixture import EvidenceFixture, sha256
from offline.import_isolation import assert_import_isolated


class AssembledEvidenceTests(EvidenceFixture):
    def assembled(self, suite: str | None) -> None:
        for suite_name in ("client", "bench", "protected"):
            suite_artifacts = self.artifacts / suite_name
            if suite_artifacts.exists():
                shutil.rmtree(suite_artifacts)

        phase_names = ["setup", "ci", "native", "replay", "replay-again", "versions"]
        if suite in ("transport", "protected"):
            phase_names.append("protected-transport")
            cases = test_protected_access.ProtectedAccessTests
            for case in unittest.defaultTestLoader.getTestCaseNames(cases):
                name = f"ProtectedAccessTests.{case}"
                self.write_json(
                    f"protected/transport/{name}.json",
                    {
                        "test": f"__main__.{name}",
                        "kuna_sha256": self.binary_sha256,
                        "config_sha256": sha256(self.inputs["config/protected.nginx.conf"]),
                        "verifier_config_sha256": sha256(self.inputs["config/verifier.conf"]),
                        "proxy_sha256": sha256(b"nginx"),
                    },
                )
        if suite not in (None, "transport"):
            if suite == "client":
                phase_names += [
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "client-journey",
                ]
                # No replica of client semantics. Its live entry point owns those checks.
                self.write_identity("client/client-identity.json", {"profile": "pinned client"})
                self.write_json("client/client-completed.json", {"completed": True})
            elif suite == "protected":
                phase_names += [
                    "client-clone",
                    "client-identity",
                    "client-prepare",
                    "protected-client",
                ]
                self.write_identity(
                    "protected/client/identity.json",
                    {
                        "transport": "nginx-tls-unix",
                        "nginx_sha256": sha256(b"nginx"),
                        "config_sha256": sha256(self.inputs["config/protected.nginx.conf"]),
                        "verifier_config_sha256": sha256(self.inputs["config/verifier.conf"]),
                    },
                )
                self.write_json("protected/client/completed.json", {"completed": True})
            elif suite == "bench":
                self.write_identity("bench/benchmark-identity.json", {"repetitions": 1})
                self.write_json(
                    "bench/benchmark-completed.json", {"completed": True, "repetitions": 1}
                )
                phase_names += ["benchmark"]
            else:
                self.fail("unknown fixture suite")

        phase_records: list[dict[str, object]] = []
        for phase_name in phase_names:
            log_path = f"{phase_name}.log"
            record: dict[str, object] = {"name": phase_name, "status": "passed", "log": log_path}
            if phase_name in ("replay", "replay-again"):
                record["output"] = f"{phase_name}.json"
            phase_records.append(record)
            self.write_bytes(log_path, b"phase output\n")
        self.summary: dict[str, object] = {
            "suite": suite,
            "source_manifest_sha256": self.source_manifest_sha256,
            "binary_sha256": self.binary_sha256,
            "phases": phase_records,
        }

    def verify(self) -> None:
        verify_assembled_data(self.artifacts, self.source_root, self.summary)

    def test_outer_acceptance_does_not_import_client_or_workload_implementations(self) -> None:
        assert_import_isolated(
            "from kuna_tooling import verify_evidence",
            forbidden={
                "kuna_tooling.client.journey",
                "kuna_tooling.client.evidence",
                "kuna_tooling.client.ripgrep",
                "kuna_tooling.client.compiler_probe",
                "kuna_tooling.client.fixture",
                "kuna_tooling.benchmark.campaign",
                "kuna_tooling.benchmark.evidence",
                "kuna_tooling.benchmark.capacity.evidence",
                "kuna_tooling.run",
                "test_protected_access",
            },
        )

    def test_selected_work_accepts_complete_identity_and_post_retirement_completion(self) -> None:
        for suite in (None, "client", "bench", "transport", "protected"):
            with self.subTest(suite=suite):
                self.assembled(suite)
                self.verify()

        for suite, diagnostic_path, completion_path in (
            ("client", "results.json", "client-completed.json"),
            ("bench", "bench-repeat-0/benchmark.json", "benchmark-completed.json"),
            ("protected", "client/results.json", "client/completed.json"),
        ):
            with self.subTest(suite=suite, completion_path=completion_path):
                self.assembled(suite)
                self.write_bytes(
                    f"{suite}/{diagnostic_path}",
                    b"diagnostic file is not a second acceptance format",
                )
                self.verify()

                (self.artifacts / suite / completion_path).unlink()
                with self.assertRaises(OSError):
                    self.verify()

    def test_transport_alone_cannot_certify_other_work(self) -> None:
        self.assembled("transport")
        self.verify()
        for suite in (None, "client", "protected", "bench", "installed", "permissions", "capacity"):
            self.summary["suite"] = suite
            with self.subTest(suite=suite), self.assertRaisesRegex(ValueError, "inventory|unknown"):
                self.verify()

    def test_both_protected_runs_require_each_transport_case_on_the_same_inputs(self) -> None:
        case = "test_verifier_loss_fails_closed_before_backend_access"
        path = f"protected/transport/ProtectedAccessTests.{case}.json"
        for suite in ("transport", "protected"):
            self.assembled(suite)
            original = self.read_record(path)
            for field in (
                "test",
                "kuna_sha256",
                "config_sha256",
                "verifier_config_sha256",
                "proxy_sha256",
            ):
                self.write_json(path, {**original, field: "0" * 64})
                with (
                    self.subTest(suite=suite, field=field),
                    self.assertRaisesRegex(ValueError, "transport"),
                ):
                    self.verify()
            (self.artifacts / path).unlink()
            with self.assertRaises(FileNotFoundError):
                self.verify()

    def test_protected_client_must_use_the_verified_transport_profile(self) -> None:
        self.assembled("protected")
        path = "protected/client/identity.json"
        profile = object_record(self.read_record(path)["configuration"])
        for field in ("transport", "nginx_sha256", "config_sha256", "verifier_config_sha256"):
            # Rehash the changed configuration so its own digest still passes.
            changed = {**profile, field: "plain" if field == "transport" else sha256(b"other")}
            missing = profile.copy()
            del missing[field]
            for configuration in (changed, missing):
                with self.subTest(field=field, present=field in configuration):
                    self.write_identity(path, configuration)
                    with self.assertRaisesRegex(ValueError, "transport profile"):
                        self.verify()

    def test_protected_entrypoint_binds_its_own_identity_without_client_cli_files(self) -> None:
        self.assembled("protected")
        client = self.artifacts / "protected/client"
        self.assertFalse((client / "client-identity.json").exists())
        self.assertFalse((client / "client-completed.json").exists())
        self.verify()

        identity = self.read_record("protected/client/identity.json")
        for field in ("binary_sha256", "source_manifest_sha256"):
            self.write_json("protected/client/identity.json", {**identity, field: "0" * 64})
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "source/binary identity"),
            ):
                self.verify()
        self.write_json("protected/client/identity.json", identity)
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
        (self.artifacts / "ci.log").unlink()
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
        protected = self.artifacts / "protected"
        protected.rename(self.artifacts / "outside")
        protected.symlink_to(self.artifacts / "outside", target_is_directory=True)
        with self.assertRaises(OSError):
            self.verify()

    def test_source_bytes_inventory_and_binary_are_independent_of_labels(self) -> None:
        self.assembled(None)
        path = self.source_root / "tests/fixture.py"
        original = path.read_bytes()
        path.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "source contents differ"):
            self.verify()
        path.write_bytes(original)
        extra = self.source_root / "tests/new.py"
        extra.write_bytes(b"extra")
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        extra.unlink()
        path.unlink()
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        path.write_bytes(original)
        self.write_bytes("kuna", b"wrong executable")
        with self.assertRaisesRegex(ValueError, "executable digest differs"):
            self.verify()

    def test_product_inputs_ignore_nonpackages_but_require_each_packages_source(self) -> None:
        self.assembled(None)
        crates = self.source_root / "crates"
        (crates / ".DS_Store").touch()
        scratch = crates / "scratch"
        (scratch / "src").mkdir(parents=True)
        (scratch / "src/lib.rs").touch()
        self.verify()

        (scratch / "Cargo.toml").touch()
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.verify()
        shutil.rmtree(scratch / "src")
        with self.assertRaisesRegex(ValueError, "missing package source directory"):
            self.verify()

    def test_changed_guide_invalidates_the_run_but_not_the_replay(self) -> None:
        self.assembled(None)
        (self.source_root / "docs/configuration.md").write_text("Changed default\n")
        with self.assertRaisesRegex(ValueError, r"source contents differ: docs/configuration\.md"):
            self.verify()

        manifest = source_manifest(self.source_root).encode()
        self.write_bytes("source-sha256.txt", manifest)
        self.summary["source_manifest_sha256"] = sha256(manifest)
        self.verify()

    def test_identifying_guides_does_not_follow_links_before_docs_check(self) -> None:
        guide = self.source_root / "README.md"
        guide.unlink()
        guide.symlink_to(self.artifacts / "kuna")
        with self.assertRaises(OSError):
            source_manifest(self.source_root)

    def test_clippy_policy_changes_invalidate_source_and_replay_identity(self) -> None:
        self.assembled(None)
        self.verify()

        changed_policy = b"allow-unwrap-in-tests = false\n"
        (self.source_root / "clippy.toml").write_bytes(changed_policy)
        with self.assertRaisesRegex(ValueError, r"source contents differ: clippy\.toml"):
            self.verify()

        updated_inputs = {**self.inputs, "clippy.toml": changed_policy}
        manifest = "".join(
            f"{sha256(contents)}  {path}\n" for path, contents in sorted(updated_inputs.items())
        ).encode()
        self.write_bytes("source-sha256.txt", manifest)
        self.summary["source_manifest_sha256"] = sha256(manifest)
        with self.assertRaisesRegex(ValueError, "replay source identity differs"):
            self.verify()

    def test_rehashing_an_incomplete_manifest_does_not_hide_omitted_source(self) -> None:
        self.assembled(None)
        lines = (self.artifacts / "source-sha256.txt").read_bytes().splitlines(keepends=True)
        for path in (
            ".cargo/config.toml",
            "clippy.toml",
            "README.md",
            "STYLE.md",
            "docs/configuration.md",
            "docs/testing/evidence.md",
            "xtask/src/package/README.md.in",
        ):
            with self.subTest(path=path):
                manifest = b"".join(
                    line for line in lines if not line.endswith(f"  {path}\n".encode())
                )
                self.write_bytes("source-sha256.txt", manifest)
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
        self.write_json("replay-again.json", capture)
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
            artifact_path = f"{suite}/{name}"
            with self.subTest(artifact_path=artifact_path, fields=fields):
                self.assembled(suite)
                self.write_json(artifact_path, {**self.read_record(artifact_path), **fields})

                with self.assertRaises(ValueError):
                    self.verify()


if __name__ == "__main__":
    unittest.main()
