"""Workspace-relative qualification input inventory, independent of Git HEAD."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def source_paths(root: Path) -> list[str]:
    """List qualification inputs without relying on the checkout location or Git HEAD."""
    paths = [
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
        "dprint.json",
        "ruff.toml",
        ".cargo/config.toml",
        "xtask/Cargo.toml",
        "xtask/dprint-exec.json",
    ]
    for package in (root / "crates").iterdir():
        paths.append(str((package / "Cargo.toml").relative_to(root)))
        if (package / "build.rs").is_file():
            paths.append(str((package / "build.rs").relative_to(root)))
    directories = [*root.glob("crates/*/src"), root / "xtask/src", root / "tests"]
    for directory in directories:
        paths.extend(
            str(path.relative_to(root))
            for path in directory.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        )
    return sorted(paths)
