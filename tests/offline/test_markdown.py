"""Exercise the documentation gate against an isolated checkout and its archive layout."""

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
        # Standalone unittest discovery also needs the current parser, including with a custom target.
        messages = subprocess.check_output(
            [
                "cargo",
                "build",
                "--locked",
                "--offline",
                "-p",
                "xtask",
                "--message-format=json-render-diagnostics",
            ],
            cwd=Path(__file__).resolve().parents[2],
        )
        (executable,) = [
            message["executable"]
            for message in map(json.loads, messages.splitlines())
            if message["reason"] == "compiler-artifact" and message["target"]["name"] == "xtask"
        ]
        cls.xtask = Path(executable)

    def check(self) -> list[str]:
        return check(self.root, self.xtask)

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
        self.assertEqual(self.check(), [])

    def test_nested_link_labels_and_quoted_code_use_markdown_syntax(self) -> None:
        self.readme.write_text(
            "> ```markdown\n> [Example](ignored.md)\n> ```\n"
            "> [Install [Linux]](missing.md)\n\n"
            "    [Indented example](ignored.md)\n\n"
            "![Image [old]](missing.png)\n"
        )
        self.assertEqual(
            self.check(),
            ["README.md:4: missing path: missing.md", "README.md:8: missing path: missing.png"],
        )

    def test_quoted_diagrams_keep_source_lines_and_require_explicit_closure(self) -> None:
        self.readme.write_text(
            "> ```text diagram\n> A → B\n> ```  \n\n"
            "> ~~~text diagram\n> A -> B\n> ~~~\n\n"
            "> ```md\n> [Ignored](ignored.md)\n\n"
            "[Outside](missing.md)\n\n```\n"
        )
        self.assertCountEqual(
            self.check(),
            [
                "README.md:6: diagram: use → for arrows",
                "README.md:9: unclosed code fence",
                "README.md:12: missing path: missing.md",
                "README.md:14: unclosed code fence",
            ],
        )

    def test_final_quote_prefix_does_not_close_a_fence(self) -> None:
        self.readme.write_text("> ```md\n> example\n> ")
        self.assertEqual(self.check(), ["README.md:1: unclosed code fence"])

    def test_indented_diagram_cannot_hide_a_tab_in_the_source(self) -> None:
        self.readme.write_text(" ```text diagram\n\tA → B\n ```\n")
        self.assertEqual(self.check(), ["README.md:2: diagram: use spaces instead of tabs"])

    def test_unresolved_reference_does_not_consume_an_inline_link(self) -> None:
        self.readme.write_text("[Guide][Missing](gone.md)\n")
        self.assertEqual(
            self.check(),
            [
                "README.md:1: use an inline link instead of a reference",
                "README.md:1: missing path: gone.md",
            ],
        )

    def test_reference_definitions_and_uses_are_rejected_outside_code(self) -> None:
        self.readme.write_text(
            "[Guide][page] and [page][]\n\n[page]: docs/guide.md\n\n"
            "> ```markdown\n> [label]: example.md\n> ```\n"
        )
        self.assertEqual(
            self.check(),
            [
                "README.md:1: use an inline link instead of a reference",
                "README.md:3: use an inline link instead of a reference",
            ],
        )

    def test_reports_multiple_missing_paths_and_fragments_with_source_lines(self) -> None:
        self.readme.write_text(
            "# Guide\n[Missing](docs/gone.md) [Here](#lost)\n"
            "> [Link](docs/guide.md#gone)\n![Image](gone.png)\n"
        )
        self.assertCountEqual(
            self.check(),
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
        self.assertEqual(self.check(), [])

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
        self.assertEqual(self.check(), ["README.md:10:8: diagram: expected arrow in column 7"])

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
            self.check(),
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
        self.assertEqual(self.check(), [])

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
                (error,) = self.check()
                self.assertTrue(error.startswith("xtask/src/package/README.md.in:"), error)
                self.assertIn(problem, error)

    def test_fenced_heading_does_not_replace_the_archive_installation_anchor(self) -> None:
        (self.root / "docs/guide.md").write_text("# Install\n~~~sh\n# Start\n~~~\n")
        self.assertEqual(
            self.check(),
            ["xtask/src/package/README.md.in:1: missing heading: source/docs/guide.md#start"],
        )

    def test_archive_links_use_the_distributed_tree(self) -> None:
        (self.root / "AGENTS.md").touch()
        self.archive.write_text("[Guide](docs/guide.md)\n[Omitted](source/AGENTS.md)\n")
        self.assertEqual(
            self.check(),
            [
                "xtask/src/package/README.md.in:1: missing archive path: docs/guide.md",
                "xtask/src/package/README.md.in:2: missing archive path: source/AGENTS.md",
            ],
        )

    def test_path_spelling_must_match_each_directory_entry(self) -> None:
        self.readme.write_text("[File](docs/Guide.md)\n[Directory](Docs/guide.md)\n")
        self.assertEqual(
            self.check(),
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
            self.check(),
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
            self.check(),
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
            self.check(),
            [
                "README.md:1: path outside documentation tree: %2e%2e/outside.md",
                "docs/other.md: expected a regular Markdown file",
            ],
        )
