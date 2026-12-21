"""Check local Markdown links and text diagrams without rendering pages or fetching URLs."""

import html
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

ARCHIVE_README = Path("xtask/src/package/README.md.in")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+)")
ANCHOR = re.compile(r"""<a\s+(?:id|name)=["']([^"']+)["']""")
# Kuna uses single-line inline links and images. Allow a parenthesized filename or a title.
LINK = re.compile(r"(?<!\\)\[([^\[\]]*)\]\(\s*(<[^>]+>|(?:[^\s()]|\([^()]*\))+)(?:\s+[^)]*)?\)")
DEFINITION = re.compile(r"^ {0,3}\[[^\]]+\]:")
REFERENCE = re.compile(r"(?<!\\)\[[^\[\]]+\]\[[^\[\]]*\]")

DIAGRAM_COLUMNS_MAX = 80
EVENT_MARKERS = "╰┴╯"
TIMELINE_GLYPHS = EVENT_MARKERS + "─┄"
INTERVAL = re.compile(r"╰?(?:─+|┄+)(?:┴(?:─+|┄+))*╯?")


@dataclass(frozen=True)
class Page:
    anchors: set[str]
    links: list[tuple[int, str]]
    errors: list[str]


def _slug(heading: str) -> str:
    """Approximate GitHub's heading IDs for the markup used in the guides."""
    text = LINK.sub(r"\1", heading)
    text = re.sub(r"<[^>]*>", "", text)
    text = re.sub(r"(?<!\w)_+(.+?)_+(?!\w)", r"\1", text)
    text = re.sub(r"\s+#+\s*$", "", text).strip()
    return re.sub(r"[^\w -]", "", html.unescape(text).lower()).replace(" ", "-")


def _diagram_error(rows: list[str], opening: int) -> str | None:
    """Report the first layout error per diagram, not every consequence of a shifted row."""
    timeline = False
    for number, row in enumerate(rows, opening + 1):
        if "\t" in row:
            return f"{number}: diagram: use spaces instead of tabs"
        if len(row) > DIAGRAM_COLUMNS_MAX:
            return f"{number}: diagram: exceeds {DIAGRAM_COLUMNS_MAX} columns"
        if "->" in row or "=>" in row or "<-" in row:
            return f"{number}: diagram: use → for arrows"
        for column, char in enumerate(row, 1):
            if char in TIMELINE_GLYPHS:
                timeline = True
            elif char != "→" and not " " <= char <= "~":
                return f"{number}:{column}: diagram: unsupported character {char!r}"
        if re.search(r"\S→|→\S", row):
            return f"{number}: diagram: leave space around →"

    if not any("→" in row for row in rows):
        return f"{opening}: diagram: expected a left-to-right path with →"
    if timeline:
        return _timeline_error(rows, opening)
    return _route_error(rows, opening)


def _route_error(rows: list[str], opening: int) -> str | None:
    longest_route: list[int] = []
    previous: list[int] = []
    for number, row in enumerate(rows, opening + 1):
        arrows = [index for index, char in enumerate(row) if char == "→"]
        if not arrows:
            continue

        # Alternatives branch from the preceding row. Short routes don't reset later columns.
        if row.lstrip().startswith("→"):
            if arrows[0] not in previous:
                return f"{number}:{arrows[0] + 1}: diagram: unaligned alternative"
            reference = previous[previous.index(arrows[0]) :]
        else:
            reference = longest_route
            if len(arrows) > len(longest_route):
                longest_route = arrows

        for actual, expected in zip(arrows, reference, strict=False):
            if actual != expected:
                return f"{number}:{actual + 1}: diagram: expected arrow in column {expected + 1}"
        previous = arrows
    return None


def _timeline_error(rows: list[str], opening: int) -> str | None:
    if not rows[0].strip() or not rows[0].isascii():
        return f"{opening + 1}: diagram: start a timeline with event labels"

    # Two or more spaces separate labels. For even widths use the right middle column.
    events = {(m.start() + m.end()) // 2 for m in re.finditer(r"\S+(?: \S+)*", rows[0])}
    marked: set[int] = set()
    for number, row in enumerate(rows[1:], opening + 2):
        if "  →" in row or "→  " in row:
            return f"{number}: diagram: use one space around timeline arrows"
        for word in re.finditer(r"\S+", row):
            if not any(char in TIMELINE_GLYPHS for char in word[0]):
                continue
            if not INTERVAL.fullmatch(word[0]) or not any(c in EVENT_MARKERS for c in word[0]):
                return f"{number}:{word.start() + 1}: diagram: disconnected stroke"
        for column, char in enumerate(row):
            if char not in EVENT_MARKERS:
                continue
            if column not in events:
                return f"{number}:{column + 1}: diagram: center {char} under an event"
            marked.add(column)
    if missing := events - marked:
        return f"{opening + 1}:{min(missing) + 1}: diagram: event has no marker"
    return None


def _parse(text: str) -> Page:
    anchors: set[str] = set()
    headings: set[str] = set()
    links: list[tuple[int, str]] = []
    errors: list[str] = []
    fence = ""
    fence_start = 0
    diagram = False
    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        marker = FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not line[marker.end() :].strip():
                if diagram:
                    error = _diagram_error(lines[fence_start : number - 1], fence_start)
                    if error:
                        errors.append(error)
                fence = ""
            continue
        if marker:
            fence = marker[1]
            fence_start = number
            diagram = line[marker.end() :].split() == ["text", "diagram"]
            continue

        if heading := HEADING.match(line):
            base = _slug(heading[1])
            slug = base
            suffix = 0
            while slug in headings:
                suffix += 1
                slug = f"{base}-{suffix}"
            headings.add(slug)

        # Keep the brackets around code labels such as [`Config`](...) visible.
        line = re.sub(r"(`+)[^`]*?\1", "code", line)
        anchors.update(ANCHOR.findall(line))
        if DEFINITION.match(line) or REFERENCE.search(line):
            errors.append(f"{number}: use an inline link instead of a reference")
        links.extend((number, match[2]) for match in LINK.finditer(line))

    if fence:
        errors.append(f"{fence_start}: unclosed code fence")
    return Page(anchors | headings, links, errors)


def _check_link(root: Path, pages: dict[Path, Page], source: Path, target: str) -> str | None:
    destination = urlsplit(target.strip("<>"))
    if destination.scheme or destination.netloc:
        return None

    path = unquote(destination.path)
    fragment = unquote(destination.fragment)
    if not path:
        relative = source
    else:
        # The archive README lives beside source/ and the generated notices, not in xtask/.
        parent = Path() if source == ARCHIVE_README else source.parent
        relative = Path(os.path.normpath(parent / path))
        if relative.is_absolute() or ".." in relative.parts:
            return "path outside documentation tree"
        if source == ARCHIVE_README:
            if relative == Path("licenses"):
                return None
            if not relative.is_relative_to("source"):
                return "missing archive path"
            relative = relative.relative_to("source")

        # Releases omit AGENTS.md at every depth, including from the bundled source tree.
        if source.name != "AGENTS.md" and relative.name == "AGENTS.md":
            return "missing archive path"
        if not (root / relative).resolve().is_relative_to(root):
            return "path outside checkout"
        # A case-insensitive checkout can resolve a link that GitHub and Linux won't.
        directory = root
        for part in relative.parts:
            if part not in os.listdir(directory):
                return "missing path"
            directory /= part
        if not directory.exists():
            return "missing path"
    if fragment and (relative.suffix == ".md" or relative == ARCHIVE_README):
        if relative not in pages or fragment not in pages[relative].anchors:
            return "missing heading"
    return None


def check(root: Path) -> list[str]:
    """Check diagrams as each guide is parsed, then resolve links against all the headings."""
    root = root.resolve()
    docs = root / "docs"
    if docs.is_symlink() or not docs.is_dir():
        return ["docs: expected a local documentation directory"]
    sources = [*root.glob("*.md"), *docs.rglob("*.md"), root / ARCHIVE_README]
    pages: dict[Path, Page] = {}
    failures: list[str] = []
    for source in sorted(sources):
        name = source.relative_to(root)
        try:
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or source.resolve() != source:
                raise ValueError("expected a regular Markdown file")
            if info.st_size > 2 * 1024 * 1024:
                raise ValueError("Markdown file exceeds 2 MiB")
            pages[name] = _parse(source.read_text(encoding="utf-8"))
        except (OSError, ValueError, RuntimeError) as error:
            failures.append(f"{name}: {error}")

    for name, page in pages.items():
        failures.extend(f"{name}:{message}" for message in page.errors)
        for number, target in page.links:
            try:
                error = _check_link(root, pages, name, target)
            except (OSError, ValueError, RuntimeError) as exc:
                error = str(exc)
            if error:
                failures.append(f"{name}:{number}: {error}: {target}")
    return failures


def main() -> int:
    failures = check(Path(__file__).resolve().parents[2])
    # This gate runs with -I and cannot import checkout modules.
    if failures:
        print("failed   Markdown links and diagrams", file=sys.stderr)
        for failure in failures:
            print("  " + (failure if failure.isprintable() else ascii(failure)), file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
