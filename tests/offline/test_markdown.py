"""Exercise the documentation gate against an isolated checkout and its archive layout."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kuna_tooling.markdown import check


class MarkdownTests(unittest.TestCase):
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

    def test_links_skip_code_and_resolve_github_heading_collisions(self) -> None:
        (self.root / "diagram (1).svg").touch()
        self.readme.write_text(
            """# Start `Kuna`!
## Start Kuna-1
## Start Kuna
<a name="old-start"></a>
[First](#start-kuna) [Third](#start-kuna-2) [Alias](#old-start)
![Example](diagram%20(1).svg)
> [!NOTE]
> [See `Start`](docs/guide.md#start)

[External](https://example.invalid/ignore#missing)
`[Not a link](missing.md)` and `[Example][label]`
````markdown
```sh
[Not a link](missing.md)
[label]: missing.md
```
````
"""
        )
        self.assertEqual(check(self.root), [])

    def test_reports_multiple_missing_paths_and_fragments_with_source_lines(self) -> None:
        self.readme.write_text(
            "# Guide\n[Missing](docs/gone.md) [Here](#lost)\n"
            "> [Link](docs/guide.md#gone)\n![Image](gone.png)\n"
        )
        self.assertCountEqual(
            check(self.root),
            [
                "README.md:2: missing path: docs/gone.md",
                "README.md:2: missing heading: #lost",
                "README.md:3: missing heading: docs/guide.md#gone",
                "README.md:4: missing path: gone.png",
            ],
        )

    def test_isolated_command_keeps_locations_but_escapes_control_characters(self) -> None:
        script = self.root / "tests/kuna_tooling/markdown.py"
        script.parent.mkdir(parents=True)
        shutil.copyfile(Path(__file__).parents[1] / "kuna_tooling/markdown.py", script)
        self.readme.write_text("[Lost](gone\x1b[2J.md)\n")
        result = subprocess.run(
            [sys.executable, "-IB", str(script)], capture_output=True, timeout=10
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(
            result.stderr,
            b"failed   Markdown links and diagrams\n  'README.md:1: missing path: gone\\x1b[2J.md'\n",
        )

    def test_diagrams_allow_event_markers_branches_and_exactly_eighty_columns(self) -> None:
        self.readme.write_text(
            """```text diagram
      start   done
read  ──┴───────╯ → old
write   ╰───────╯ → new
wait      ┄┄┄┄┄┄╯ → new
```

~~~~text diagram
A → gate → yes → B
         → no  → C
~~~~
"""
        )
        self.archive.write_text("```text diagram\n" + "a" * 76 + " → b\n```\n")
        self.assertEqual(check(self.root), [])

    def test_short_routes_and_alternatives_preserve_full_route_columns(self) -> None:
        self.readme.write_text(
            """```text diagram
A → x → y
      → z
B → z
C → x → y
```
```text diagram
A → x → y
B → z
C → x  → y
```
"""
        )
        self.assertEqual(check(self.root), ["README.md:10:8: diagram: expected arrow in column 7"])

    def test_shifted_routes_and_events_report_columns_without_skipping_links(self) -> None:
        self.readme.write_text(
            """# Guide
```text diagram
A → one → data
B → two  → inspection
```
```text diagram
    done
A ────╯ → ready
B ┄┄┄╯ → ready
```
[Missing](gone.md)
"""
        )
        self.assertCountEqual(
            check(self.root),
            [
                "README.md:4:10: diagram: expected arrow in column 9",
                "README.md:9:6: diagram: center ╯ under an event",
                "README.md:11: missing path: gone.md",
            ],
        )

    def test_diagram_rules_apply_only_to_marked_fences(self) -> None:
        self.readme.write_text(
            "```text\n\t┌─ inconsistent -> output\n```\n"
            "````markdown\n```text diagram\n←\n```\n````\n"
            "```sh\n# →\n```\n"
        )
        self.assertEqual(check(self.root), [])

    def test_diagram_rejects_broken_strokes_and_ambiguous_columns(self) -> None:
        for row, problem in (
            ("a\t→ b", "spaces instead of tabs"),
            ("a" * 77 + " → b", "exceeds 80 columns"),
            ("a -> b", "use → for arrows"),
            ("a ─► b", "unsupported character"),
            ("a → 中", "unsupported character"),
            ("a ──→ b", "leave space around →"),
            ("a →b", "leave space around →"),
            ("  → b", "unaligned alternative"),
            ("a → b\n   → c", "unaligned alternative"),
            ("a ─┬─ b\n   ╰─ → c", "unsupported character"),
            ("a to b", "expected a left-to-right path"),
            ("a → b ──", "start a timeline with event labels"),
            ("    end\na ───╯  → b", "one space around timeline arrows"),
            ("    end\na ───╯ →  b", "one space around timeline arrows"),
            ("    end\na ── ─╯ → b", "disconnected stroke"),
            ("    end\na ─┄─╯ → b", "disconnected stroke"),
            ("    end\na ───┴ → b", "disconnected stroke"),
            ("    end   later\na ───╯ → b", "event has no marker"),
        ):
            with self.subTest(row=row):
                self.archive.write_text(f"```text diagram\n{row}\n```\n")
                (error,) = check(self.root)
                self.assertTrue(error.startswith("xtask/src/package/README.md.in:"), error)
                self.assertIn(problem, error)

    def test_fenced_heading_does_not_replace_the_archive_installation_anchor(self) -> None:
        (self.root / "docs/guide.md").write_text("# Install\n~~~sh\n# Start\n~~~\n")
        self.assertEqual(
            check(self.root),
            ["xtask/src/package/README.md.in:1: missing heading: source/docs/guide.md#start"],
        )

    def test_archive_links_use_the_distributed_tree(self) -> None:
        (self.root / "AGENTS.md").touch()
        self.archive.write_text("[Guide](docs/guide.md)\n[Omitted](source/AGENTS.md)\n")
        self.assertEqual(
            check(self.root),
            [
                "xtask/src/package/README.md.in:1: missing archive path: docs/guide.md",
                "xtask/src/package/README.md.in:2: missing archive path: source/AGENTS.md",
            ],
        )

    def test_path_spelling_must_match_each_directory_entry(self) -> None:
        self.readme.write_text("[File](docs/Guide.md)\n[Directory](Docs/guide.md)\n")
        self.assertEqual(
            check(self.root),
            [
                "README.md:1: missing path: docs/Guide.md",
                "README.md:2: missing path: Docs/guide.md",
            ],
        )

    def test_bundled_pages_cannot_link_to_checkout_only_instructions(self) -> None:
        (self.root / "AGENTS.md").write_text("[Local](docs/AGENTS.md)\n")
        (self.root / "docs/AGENTS.md").write_text("# Local\n")
        (self.root / "docs/guide.md").write_text("# Start\n[Instructions](../AGENTS.md)\n")
        self.readme.write_text("[Local](docs/AGENTS.md#local)\n")
        self.assertCountEqual(
            check(self.root),
            [
                "docs/guide.md:2: missing archive path: ../AGENTS.md",
                "README.md:1: missing archive path: docs/AGENTS.md#local",
            ],
        )

    def test_references_and_unclosed_fences_cannot_hide_broken_links(self) -> None:
        self.readme.write_text(
            "[Guide][missing] [Other](gone.md)\n[Install][]\n[Install]: docs/guide.md#start\n```sh\n"
        )
        self.assertCountEqual(
            check(self.root),
            [
                "README.md:1: use an inline link instead of a reference",
                "README.md:1: missing path: gone.md",
                "README.md:2: use an inline link instead of a reference",
                "README.md:3: use an inline link instead of a reference",
                "README.md:4: unclosed code fence",
            ],
        )

    def test_rejects_nonlocal_paths_and_linked_markdown_sources(self) -> None:
        self.readme.write_text("[Parent](%2e%2e/outside.md)\n")
        (self.root / "docs/other.md").symlink_to(self.readme)
        self.assertCountEqual(
            check(self.root),
            [
                "README.md:1: path outside documentation tree: %2e%2e/outside.md",
                "docs/other.md: expected a regular Markdown file",
            ],
        )
