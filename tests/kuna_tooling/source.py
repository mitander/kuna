"""Inventory and hash qualification inputs relative to the workspace, independent of Git HEAD."""

import hashlib
from pathlib import Path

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
        ".cargo/config.toml",
        ".cargo/mutants.toml",
        ".coveragerc",
        "xtask/Cargo.toml",
    ]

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
    return "".join(
        f"{hashlib.sha256((root / path).read_bytes()).hexdigest()}  {path}\n"
        for path in source_paths(root)
    )
