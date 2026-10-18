//! Bind replay bookmarks to maintained source, toolchain and target. Cargo owns rebuild decisions.

use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

use sha2::{Digest, Sha256};

fn main() {
    let compiler = Command::new(env::var_os("RUSTC").expect("Cargo supplies RUSTC"))
        .arg("--version")
        .output()
        .expect("read compiler identity");
    assert!(compiler.status.success());

    let compiler = String::from_utf8(compiler.stdout).expect("compiler identity is UTF-8");
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let channel = include_str!("../../rust-toolchain.toml")
        .lines()
        .find_map(|line| {
            line.strip_prefix("channel = \"")
                .and_then(|value| value.strip_suffix('"'))
        })
        .expect("quoted toolchain channel");
    assert!(
        compiler.starts_with(&format!("rustc {channel} ")),
        "use rust-toolchain.toml's exact compiler"
    );

    let mut paths = Vec::new();
    for entry in fs::read_dir(root.join("crates")).expect("enumerate product packages") {
        let package = entry.expect("read product package").path();
        let directory = package
            .strip_prefix(&root)
            .expect("package is in workspace");
        sources(&root, &directory.join("src"), &mut paths);
        paths.push(directory.join("Cargo.toml"));
        if package.join("build.rs").is_file() {
            paths.push(directory.join("build.rs"));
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
        paths.push(PathBuf::from(path));
    }
    paths.sort();

    println!("cargo:rerun-if-changed={}", root.join("crates").display());
    let mut hash = Sha256::new();
    for path in paths {
        println!("cargo:rerun-if-changed={}", root.join(&path).display());
        hash.update(path.to_str().expect("source paths are UTF-8"));
        hash.update([0]);
        hash.update(fs::read(root.join(&path)).expect("read source identity"));
        hash.update([0]);
    }

    println!("cargo:rustc-env=KUNA_SOURCE_SHA256={:x}", hash.finalize());
    println!("cargo:rustc-env=KUNA_COMPILER={}", compiler.trim());
    println!(
        "cargo:rustc-env=KUNA_TARGET={}",
        env::var("TARGET").expect("Cargo supplies TARGET")
    );
}

fn sources(root: &Path, directory: &Path, paths: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(root.join(directory)).expect("enumerate source") {
        let entry = entry.expect("read source directory entry");
        let absolute = entry.path();
        let path = absolute
            .strip_prefix(root)
            .expect("source is in workspace")
            .to_owned();
        if entry.file_type().expect("source file type").is_dir() {
            sources(root, &path, paths);
        } else {
            paths.push(path);
        }
    }
}
