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
    let channel = include_str!("rust-toolchain.toml")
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
    sources(Path::new("src"), &mut paths);
    for path in [
        "build.rs",
        "Cargo.toml",
        "Cargo.lock",
        "rust-toolchain.toml",
        "rustfmt.toml",
        "rustfmt-nightly.toml",
    ] {
        paths.push(PathBuf::from(path));
    }
    paths.sort();

    println!("cargo:rerun-if-changed=src");
    let mut hash = Sha256::new();
    for path in paths {
        println!("cargo:rerun-if-changed={}", path.display());
        hash.update(path.to_str().expect("source paths are UTF-8"));
        hash.update([0]);
        hash.update(fs::read(&path).expect("read source identity"));
        hash.update([0]);
    }

    println!("cargo:rustc-env=STUVA_SOURCE_SHA256={:x}", hash.finalize());
    println!("cargo:rustc-env=STUVA_COMPILER={}", compiler.trim());
    println!(
        "cargo:rustc-env=STUVA_TARGET={}",
        env::var("TARGET").expect("Cargo supplies TARGET")
    );
}

fn sources(directory: &Path, paths: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(directory).expect("enumerate source") {
        let entry = entry.expect("read source directory entry");
        let path = entry.path();
        if entry.file_type().expect("source file type").is_dir() {
            sources(&path, paths);
        } else {
            paths.push(path);
        }
    }
}
