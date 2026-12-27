"""Inventory and hash qualification inputs relative to the workspace, independent of Git HEAD."""

from pathlib import Path

from kuna_tooling.evidence_files import EvidenceFiles

ROOT = Path(__file__).resolve().parents[2]


def source_paths(root: Path) -> list[str]:
    """List qualification inputs without relying on the checkout location or Git HEAD."""
    input_paths = [
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "clippy.toml",
        "dprint.json",
        "ruff.toml",
        "pyrightconfig.json",
        "pytest.ini",
        ".cargo/config.toml",
        ".cargo/mutants.toml",
        ".coveragerc",
        "xtask/Cargo.toml",
    ]

    # docs-check reads every root and nested guide. The archive template is under xtask/src.
    docs = root / "docs"
    if docs.is_symlink():
        raise ValueError("expected a local documentation directory")
    input_paths.extend(path.name for path in root.glob("*.md"))
    input_paths.extend(str(path.relative_to(root)) for path in docs.rglob("*.md"))

    input_directories: list[Path] = []
    for package_root in (root / "crates").iterdir():
        manifest = package_root / "Cargo.toml"
        if not package_root.is_dir() or not manifest.is_file():
            continue
        source = package_root / "src"
        if not source.is_dir():
            raise ValueError(f"missing package source directory: {source.relative_to(root)}")
        input_directories.append(source)
        input_paths.append(str(manifest.relative_to(root)))
        if (package_root / "build.rs").is_file():
            input_paths.append(str((package_root / "build.rs").relative_to(root)))

    input_directories.extend(
        [
            root / "xtask/src",
            root / "tests",
            root / "config",
            root / ".github/workflows",
            root / ".github/actions",
        ]
    )
    for directory in input_directories:
        input_paths.extend(
            str(path.relative_to(root))
            for path in directory.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        )
    return sorted(input_paths)


def source_manifest(root: Path) -> str:
    """Hash the maintained input inventory in its workspace-relative manifest format."""
    source = EvidenceFiles(root)
    return "".join(f"{source.sha256(path)}  {path}\n" for path in source_paths(root))
