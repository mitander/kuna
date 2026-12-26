"""Exercise the real Markdown gate on a checkout and its distributed layout."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kuna_tooling.markdown import check


class MarkdownTests(unittest.TestCase):
    xtask: Path

    @classmethod
    def setUpClass(cls) -> None:
        # Standalone discovery needs the current parser, including with a custom Cargo target.
        messages = subprocess.check_output(
            ["cargo", "build", "--locked", "--offline", "-p", "xtask", "--message-format=json"],
            cwd=Path(__file__).resolve().parents[2],
        )
        (executable,) = [
            message["executable"]
            for message in map(json.loads, messages.splitlines())
            if message["reason"] == "compiler-artifact" and message["target"]["name"] == "xtask"
        ]
        cls.xtask = Path(executable)

    def setUp(self) -> None:
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.archive = self.root / "xtask/src/package/README.md.in"
        self.archive.parent.mkdir(parents=True)
        self.archive.write_text("[Install](source/docs/guide.md#start) · [Notices](licenses/)\n")
        (self.root / "docs").mkdir()
        (self.root / "docs/guide.md").write_text("# Start\n[Home](../README.md)\n")
        self.readme = self.root / "README.md"
        self.readme.write_text("# Kuna\n")

    def test_links_resolve_against_headings_not_code(self) -> None:
        self.readme.write_text(
            "# Start `Kuna`!\n## Start Kuna-1\n## Start Kuna\n"
            "[Third](#start-kuna-2) `[Example](missing.md)`\n"
            "> ```markdown\n> [Ignored](missing.md)\n> ```\n"
            "> [Install [Linux]](docs/guide.md#gone)\n"
            "[File](docs/Guide.md)\n"
        )
        self.assertCountEqual(
            check(self.root, self.xtask),
            [
                "README.md:8: missing heading: docs/guide.md#gone",
                "README.md:9: missing path: docs/Guide.md",
            ],
        )

    def test_diagram_errors_do_not_hide_links_or_unclosed_fences(self) -> None:
        self.readme.write_text(
            "```text diagram\nA → one → data\nB → two  → inspection\n```\n"
            "```text diagram\n    done\nA ────╯ → ready\nB ┄┄┄╯ → ready\n```\n"
            "[Missing](gone.md)\n[Guide][page]\n```sh\n"
        )
        self.assertCountEqual(
            check(self.root, self.xtask),
            [
                "README.md:3:10: diagram: expected arrow in column 9",
                "README.md:8:6: diagram: center ╯ under an event",
                "README.md:10: missing path: gone.md",
                "README.md:11: use an inline link instead of a reference",
                "README.md:12: unclosed code fence",
            ],
        )

    def test_archive_links_use_the_distributed_tree(self) -> None:
        (self.root / "AGENTS.md").touch()
        self.archive.write_text("[Guide](docs/guide.md)\n[Omitted](source/AGENTS.md)\n")
        self.readme.write_text("[Local](AGENTS.md)\n")
        self.assertCountEqual(
            check(self.root, self.xtask),
            [
                "README.md:1: missing archive path: AGENTS.md",
                "xtask/src/package/README.md.in:1: missing archive path: docs/guide.md",
                "xtask/src/package/README.md.in:2: missing archive path: source/AGENTS.md",
            ],
        )

    def test_rejects_nonlocal_paths_and_linked_markdown_sources(self) -> None:
        self.readme.write_text("[Parent](%2e%2e/outside.md)\n")
        (self.root / "docs/other.md").symlink_to(self.readme)
        self.assertCountEqual(
            check(self.root, self.xtask),
            [
                "README.md:1: path outside documentation tree: %2e%2e/outside.md",
                "docs/other.md: expected a regular Markdown file",
            ],
        )

    def test_isolated_command_keeps_locations_but_escapes_control_characters(self) -> None:
        script = self.root / "tests/kuna_tooling/markdown.py"
        script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).parents[1] / "kuna_tooling/markdown.py", script)
        self.readme.write_text("[Lost](gone\x1b[2J.md)\n")
        (self.root / "other.md").write_text("[Lost](gone&#27;[2J.md)\n")
        result = subprocess.run(
            [sys.executable, "-IB", str(script), str(self.xtask)], capture_output=True, timeout=10
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(
            result.stderr,
            b"failed   Markdown links and diagrams\n"
            b"  README.md:1: unexpected control character '\\x1b'\n"
            b"  'other.md:1: missing path: gone\\x1b[2J.md'\n",
        )
