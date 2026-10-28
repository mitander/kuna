//! Bind replay bookmarks to maintained source, toolchain and target. Cargo owns rebuild decisions.

use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

use sha2::{Digest, Sha256};

fn main() {
    let compiler_output = Command::new(env::var_os("RUSTC").expect("Cargo supplies RUSTC"))
        .arg("--version")
        .output()
        .expect("read compiler identity");
    assert!(compiler_output.status.success());

    let compiler_version =
        String::from_utf8(compiler_output.stdout).expect("compiler identity is UTF-8");
    let workspace_root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let toolchain_channel = include_str!("../../rust-toolchain.toml")
        .lines()
        .find_map(|line| {
            line.strip_prefix("channel = \"")
                .and_then(|value| value.strip_suffix('"'))
        })
        .expect("quoted toolchain channel");
    assert!(
        compiler_version.starts_with(&format!("rustc {toolchain_channel} ")),
        "use rust-toolchain.toml's exact compiler"
    );

    let mut source_paths = Vec::new();
    for entry in fs::read_dir(workspace_root.join("crates")).expect("enumerate product packages") {
        let package_directory = entry.expect("read product package").path();
        let relative_directory = package_directory
            .strip_prefix(&workspace_root)
            .expect("package is in workspace");
        collect_source_paths(
            &workspace_root,
            &relative_directory.join("src"),
            &mut source_paths,
        );
        source_paths.push(relative_directory.join("Cargo.toml"));
        if package_directory.join("build.rs").is_file() {
            source_paths.push(relative_directory.join("build.rs"));
        }
    }
    for path in [
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
        ".cargo/config.toml",
        "dprint.json",
        "ruff.toml",
    ] {
        source_paths.push(PathBuf::from(path));
    }
    source_paths.sort();

    println!(
        "cargo:rerun-if-changed={}",
        workspace_root.join("crates").display()
    );
    let mut source_identity = Sha256::new();
    for path in source_paths {
        println!(
            "cargo:rerun-if-changed={}",
            workspace_root.join(&path).display()
        );
        source_identity.update(path.to_str().expect("source paths are UTF-8"));
        source_identity.update([0]);
        source_identity.update(fs::read(workspace_root.join(&path)).expect("read source identity"));
        source_identity.update([0]);
    }

    println!(
        "cargo:rustc-env=KUNA_SOURCE_SHA256={:x}",
        source_identity.finalize()
    );
    println!("cargo:rustc-env=KUNA_COMPILER={}", compiler_version.trim());
    println!(
        "cargo:rustc-env=KUNA_TARGET={}",
        env::var("TARGET").expect("Cargo supplies TARGET")
    );
    for (identity, variable) in [
        ("KUNA_BUILD_PROFILE", "PROFILE"),
        ("KUNA_OPT_LEVEL", "OPT_LEVEL"),
        ("KUNA_RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"),
    ] {
        println!(
            "cargo:rustc-env={identity}={}",
            env::var(variable).unwrap_or_default()
        );
    }
}

fn collect_source_paths(
    workspace_root: &Path,
    relative_directory: &Path,
    paths: &mut Vec<PathBuf>,
) {
    for entry in fs::read_dir(workspace_root.join(relative_directory)).expect("enumerate source") {
        let entry = entry.expect("read source directory entry");
        let absolute_path = entry.path();
        let relative_path = absolute_path
            .strip_prefix(workspace_root)
            .expect("source is in workspace")
            .to_owned();
        if entry.file_type().expect("source file type").is_dir() {
            collect_source_paths(workspace_root, &relative_path, paths);
        } else {
            paths.push(relative_path);
        }
    }
}
