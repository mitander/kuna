"""Independent owner, event/diff and aggregation controls using disposable Git histories."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from kuna_tooling.qualification_selection import checked_lanes, lanes_for_paths, require_success


class OwnerSelectionTests(unittest.TestCase):
    def test_current_consumers_select_literal_lane_sets(self) -> None:
        groups: tuple[tuple[set[str], tuple[str, ...]], ...] = (
            (
                {"client", "protected"},
                (
                    "tests/kuna_tooling/client.py",
                    "tests/kuna_tooling/client_evidence.py",
                    "tests/kuna_tooling/client_records.py",
                    "tests/kuna_tooling/client_command.py",
                    "tests/kuna_tooling/client_fixture.py",
                    "tests/kuna_tooling/compiler_probe.py",
                    "tests/kuna_tooling/ripgrep.py",
                    "tests/kuna_tooling/ripgrep_profile.py",
                    "tests/kuna_tooling/sccache.py",
                    "tests/kuna_tooling/sccache_evidence.py",
                    "tests/setup-client.sh",
                    "tests/offline/test_client.py",
                    "tests/offline/test_client_evidence.py",
                    "tests/offline/test_sccache.py",
                ),
            ),
            ({"bench", "protected"}, ("tests/kuna_tooling/http_wire.py",)),
            (
                {"bench"},
                (
                    "tests/kuna_tooling/benchmark_workload.py",
                    "tests/kuna_tooling/benchmark.py",
                    "tests/kuna_tooling/benchmark_evidence.py",
                    "tests/offline/test_benchmark.py",
                    "tests/offline/test_benchmark_evidence.py",
                ),
            ),
            (
                {"protected"},
                (
                    "config/protected.nginx.conf",
                    "tests/kuna_tooling/protected_access.py",
                    "tests/kuna_tooling/protected_client.py",
                    "tests/test_protected_access.py",
                    "tests/transport_backend_fixture.py",
                    "tests/test_access_permissions.py",
                    "tests/offline/test_access_config.py",
                    "tests/offline/test_protected_entrypoint.py",
                    "tests/setup-protected.sh",
                ),
            ),
            (
                {"client", "bench", "protected"},
                (
                    "tests/tooling.py",
                    "tests/kuna_tooling/__init__.py",
                    "tests/kuna_tooling/measurement.py",
                    "tests/kuna_tooling/resources.py",
                    "tests/kuna_tooling/server.py",
                    "tests/kuna_tooling/trace_proxy.py",
                    "tests/kuna_tooling/source.py",
                    "tests/kuna_tooling/evidence_identity.py",
                    "tests/kuna_tooling/evidence_files.py",
                    "tests/kuna_tooling/evidence_json.py",
                    "tests/kuna_tooling/verify_evidence.py",
                    "tests/kuna_tooling/cli.py",
                    "tests/kuna_tooling/run.py",
                    "tests/kuna_tooling/qualification_selection.py",
                    "tests/offline/evidence_fixture.py",
                    "tests/offline/test_evidence.py",
                    "tests/offline/test_files_evidence.py",
                    "tests/offline/test_linux.py",
                    "tests/offline/test_measurement.py",
                    "tests/offline/test_resources.py",
                    "tests/offline/test_server_fixture.py",
                    "tests/offline/test_qualification_selection.py",
                    "tests/test_server.py",
                    "tests/test_trace_proxy.py",
                    "xtask/src/main.rs",
                    "xtask/src/tools.rs",
                    "xtask/Cargo.toml",
                    ".github/workflows/check.yml",
                    "Cargo.toml",
                    "Cargo.lock",
                    "rust-toolchain.toml",
                    "rustfmt.toml",
                    "clippy.toml",
                    ".cargo/config.toml",
                    "dprint.json",
                    "ruff.toml",
                    "pyrightconfig.json",
                ),
            ),
            (
                set(),
                (
                    "README.md",
                    "docs/unrelated.md",
                    "crates/kuna-engine/src/operations.rs",
                    "crates/kuna-server/src/simulation/seeded.rs",
                    "tests/kuna_tooling/coverage_run.py",
                    "tests/offline/test_coverage.py",
                    ".github/workflows/coverage.yml",
                ),
            ),
        )
        for expected, paths in groups:
            for path in paths:
                with self.subTest(path=path):
                    self.assertEqual(lanes_for_paths([path]), expected)
        self.assertEqual(
            lanes_for_paths(["tests/kuna_tooling/benchmark.py", "tests/setup-client.sh"]),
            {"client", "bench", "protected"},
        )


class EventSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "Selection fixture")
        self.base = self.commit({"README.md": "base", "tests/kuna_tooling/client.py": "client"})

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.root), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, changes: dict[str, str | None], subject: str = "fixture") -> str:
        for name, contents in changes.items():
            path = self.root / name
            if contents is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
        self.git("add", "-A")
        self.git("commit", "-qm", subject)
        return self.git("rev-parse", "HEAD")

    def push(self, head: str, **changes: object) -> dict[str, object]:
        return {
            "before": self.base,
            "after": head,
            "ref": "refs/heads/main",
            "deleted": False,
            "forced": False,
            **changes,
        }

    def test_push_uses_whole_range_not_tip_subject_or_webhook_file_list(self) -> None:
        self.commit({"tests/kuna_tooling/benchmark.py": "measurement"})
        head = self.commit({"README.md": "unrelated tip"}, "docs: ordinary subject")
        self.assertEqual(checked_lanes(self.root, "push", self.push(head), head), {"bench"})

    def test_force_push_with_available_old_tip_still_selects_by_diff(self) -> None:
        old_tip = self.commit({"tests/kuna_tooling/benchmark.py": "old benchmark"})
        self.git("reset", "--hard", self.base)
        head = self.commit({"README.md": "rewritten tip"})
        event = self.push(head, before=old_tip, forced=True)

        self.assertEqual(checked_lanes(self.root, "push", event, head), {"bench"})

    def test_force_push_with_missing_old_tip_selects_all_lanes(self) -> None:
        head = self.commit({"README.md": "rewritten tip"})
        event = self.push(head, before="1" * 40, forced=True)

        self.assertEqual(
            checked_lanes(self.root, "push", event, head), {"client", "bench", "protected"}
        )
        with self.assertRaisesRegex(ValueError, "checkout differs"):
            checked_lanes(self.root, "push", event, self.base)

    def test_ordinary_docs_and_case_sensitive_explicit_full_subject(self) -> None:
        for subject, expected in (
            ("docs: ordinary", set[str]()),
            ("Qualify: not reserved", set[str]()),
            ("docs: body ignored\n\nqualify: not the subject", set[str]()),
            ("qualify: explicit full", {"client", "bench"}),
        ):
            head = self.commit({"README.md": subject}, subject)
            with self.subTest(subject=subject):
                self.assertEqual(checked_lanes(self.root, "push", self.push(head), head), expected)

    def test_deletions_renames_and_unusual_names_keep_old_and_new_owners(self) -> None:
        self.git("mv", "tests/kuna_tooling/client.py", "retired client\n.py")
        head = self.commit({"tests/kuna_tooling/benchmark.py": "new owner"})
        self.assertEqual(
            checked_lanes(self.root, "push", self.push(head), head),
            {"client", "bench", "protected"},
        )
        self.base = head
        head = self.commit({"tests/kuna_tooling/benchmark.py": None})
        self.assertEqual(checked_lanes(self.root, "push", self.push(head), head), {"bench"})

    def test_pr_selects_integrated_source_and_head_subject_not_merge_subject(self) -> None:
        self.git("checkout", "-qb", "topic")
        head = self.commit({"tests/kuna_tooling/benchmark.py": "head"}, "qualify: requested")
        self.git("checkout", "-q", "main")
        base = self.commit({"tests/kuna_tooling/resources.py": "new base owner"})
        self.git("merge", "--no-ff", "-qm", "merge without prefix", head)
        merge = self.git("rev-parse", "HEAD")
        event = {"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}
        # The base-only shared change is not attributed to the PR. The integrated head is.
        self.assertEqual(
            checked_lanes(self.root, "pull_request", event, merge), {"client", "bench"}
        )
        event = {"pull_request": {"base": {"sha": self.base}, "head": {"sha": head}}}
        with self.assertRaisesRegex(ValueError, "base/head merge"):
            checked_lanes(self.root, "pull_request", event, merge)
        with self.assertRaisesRegex(ValueError, "checkout differs"):
            checked_lanes(self.root, "pull_request", event, head)

    def test_manual_new_refs_and_lightweight_or_annotated_tags_are_conservative(self) -> None:
        head = self.commit({"README.md": "new tip"})
        events: list[tuple[str, dict[str, object]]] = [
            ("workflow_dispatch", {}),
            ("push", self.push(head, before="0" * 40)),
            ("push", self.push(head, ref="refs/tags/lightweight")),
        ]
        self.git("tag", "-am", "tag subject", "annotated")
        tag = self.git("rev-parse", "annotated")
        events.append(("push", self.push(tag, ref="refs/tags/annotated")))
        for name, event in events:
            with self.subTest(name=name, event=event):
                self.assertEqual(
                    checked_lanes(self.root, name, event, head), {"client", "bench", "protected"}
                )

    def test_unavailable_ambiguous_and_unsupported_bases_never_select_ordinary_only(self) -> None:
        head = self.commit({"README.md": "docs"})
        cases: list[tuple[str, dict[str, object]]] = [
            ("push", self.push(head, before="1" * 40)),
            ("push", self.push(head, before="1" * 40, forced="true")),
            ("push", self.push(head, before="HEAD~1", forced=True)),
            ("push", self.push(head, before=self.git("rev-parse", "HEAD^{tree}"), forced=True)),
            ("push", self.push(head, deleted=True)),
            ("push", self.push(head, after=self.base)),
            ("push", self.push(head, ref="ambiguous")),
            ("pull_request", {}),
            ("pull_request_target", {}),
            ("unknown", {}),
        ]
        for name, event in cases:
            with (
                self.subTest(name=name, event=event),
                self.assertRaises((ValueError, KeyError, subprocess.CalledProcessError)),
            ):
                checked_lanes(self.root, name, event, head)

    def test_hosted_entrypoint_emits_only_valid_boolean_outputs(self) -> None:
        head = self.commit({"tests/kuna_tooling/benchmark.py": "bench"})
        event = self.root / "event.json"
        event.write_text(json.dumps(self.push(head)))
        output = self.root / "outputs"
        result = subprocess.run(
            [sys.executable, "-m", "kuna_tooling.qualification_selection", "select"],
            cwd=self.root,
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_SHA": head,
                "GITHUB_EVENT_PATH": str(event),
                "GITHUB_OUTPUT": str(output),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text(), "client=false\nbench=true\nprotected=false\n")


class AggregationTests(unittest.TestCase):
    def needs(self, selected: set[str]) -> dict[str, object]:
        return {
            "check": {"result": "success"},
            "selection": {
                "result": "success",
                "outputs": {
                    lane: "true" if lane in selected else "false"
                    for lane in ("client", "bench", "protected")
                },
            },
            **{
                lane: {"result": "success" if lane in selected else "skipped"}
                for lane in ("client", "bench", "protected")
            },
        }

    def test_every_literal_lane_combination_and_only_intended_skips_can_pass(self) -> None:
        for selected in (
            set[str](),
            {"client"},
            {"bench"},
            {"protected"},
            {"client", "bench"},
            {"client", "protected"},
            {"bench", "protected"},
            {"client", "bench", "protected"},
        ):
            needs = self.needs(selected)
            require_success(needs)
            for lane in ("check", "selection", "client", "bench", "protected"):
                for result in ("failure", "cancelled", "skipped", "success", "", "missing"):
                    broken = deepcopy(needs)
                    broken[lane] = {"result": result}
                    if lane == "selection":
                        broken[lane] = {
                            "result": result,
                            "outputs": {
                                name: "true" if name in selected else "false"
                                for name in ("client", "bench", "protected")
                            },
                        }
                    if broken == needs:
                        continue
                    with (
                        self.subTest(selected=selected, lane=lane, result=result),
                        self.assertRaises((ValueError, KeyError)),
                    ):
                        require_success(broken)
                missing = deepcopy(needs)
                del missing[lane]
                with self.assertRaises(KeyError):
                    require_success(missing)

    def test_absent_or_nonboolean_selection_cannot_pass(self) -> None:
        for value in (None, True, False, "", "TRUE", "skipped"):
            needs = self.needs(set())
            needs["selection"] = {
                "result": "success",
                "outputs": {"client": value, "bench": "false", "protected": "false"},
            }
            with self.subTest(value=value), self.assertRaises(ValueError):
                require_success(needs)
        for outputs in ({}, {"client": "false"}, None):
            needs = self.needs(set())
            needs["selection"] = {"result": "success", "outputs": outputs}
            with self.assertRaises((ValueError, KeyError)):
                require_success(needs)
