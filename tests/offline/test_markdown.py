"""Exercise the real Markdown gate on a checkout and its distributed layout."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from kuna_tooling.markdown import check


@pytest.fixture(scope="module")
def xtask() -> Path:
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
    return Path(executable)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    archive = tmp_path / "xtask/src/package/README.md.in"
    archive.parent.mkdir(parents=True)
    archive.write_text("[Install](source/docs/guide.md#start) · [Notices](licenses/)\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("# Start\n[Home](../README.md)\n")
    (tmp_path / "README.md").write_text("# Kuna\n")
    return tmp_path


def test_links_resolve_against_headings_not_code(checkout: Path, xtask: Path) -> None:
    (checkout / "README.md").write_text(
        "# Start `Kuna`!\n## Start Kuna-1\n## Start Kuna\n"
        "[Third](#start-kuna-2) `[Example](missing.md)`\n"
        "> ```markdown\n> [Ignored](missing.md)\n> ```\n"
        "> [Install [Linux]](docs/guide.md#gone)\n"
        "[File](docs/Guide.md)\n"
    )
    assert sorted(check(checkout, xtask)) == [
        "README.md:8: missing heading: docs/guide.md#gone",
        "README.md:9: missing path: docs/Guide.md",
    ]


def test_diagram_fences_ignore_content_but_require_closure(checkout: Path, xtask: Path) -> None:
    (checkout / "README.md").write_text(
        "```text diagram\nA\t-> [Ignored](missing.md)\n```\n"
        "[Missing](gone.md)\n[Guide][page]\n"
        "> ```text diagram\n> [Ignored](missing.md)\n"
    )
    assert sorted(check(checkout, xtask)) == [
        "README.md:4: missing path: gone.md",
        "README.md:5: use an inline link instead of a reference",
        "README.md:6: unclosed code fence",
    ]


def test_archive_links_use_the_distributed_tree(checkout: Path, xtask: Path) -> None:
    (checkout / "AGENTS.md").touch()
    archive = checkout / "xtask/src/package/README.md.in"
    archive.write_text("[Guide](docs/guide.md)\n[Omitted](source/AGENTS.md)\n")
    (checkout / "README.md").write_text("[Local](AGENTS.md)\n")
    assert sorted(check(checkout, xtask)) == [
        "README.md:1: missing archive path: AGENTS.md",
        "xtask/src/package/README.md.in:1: missing archive path: docs/guide.md",
        "xtask/src/package/README.md.in:2: missing archive path: source/AGENTS.md",
    ]


def test_markdown_rejects_nonlocal_paths_and_linked_sources(checkout: Path, xtask: Path) -> None:
    (checkout / "README.md").write_text("[Parent](%2e%2e/outside.md)\n")
    (checkout / "docs/other.md").symlink_to(checkout / "README.md")
    assert sorted(check(checkout, xtask)) == [
        "README.md:1: path outside documentation tree: %2e%2e/outside.md",
        "docs/other.md: expected a regular Markdown file",
    ]


def test_diagnostics_preserve_locations_and_escape_control_characters(
    checkout: Path, xtask: Path
) -> None:
    script = checkout / "tests/kuna_tooling/markdown.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).parents[1] / "kuna_tooling/markdown.py", script)
    (checkout / "README.md").write_text("[Lost](gone\x1b[2J.md)\n")
    (checkout / "other.md").write_text("[Lost](gone&#27;[2J.md)\n")
    result = subprocess.run(
        [sys.executable, "-IB", str(script), str(xtask)], capture_output=True, timeout=10
    )
    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr == (
        b"failed   Markdown links and fences\n"
        b"  README.md:1: unexpected control character '\\x1b'\n"
        b"  'other.md:1: missing path: gone\\x1b[2J.md'\n"
    )
