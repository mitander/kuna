//! Include the locked crates' redistribution texts and the pinned Rust standard library's notices.

use std::{fs, path::Path, process::Command};

use serde_json::Value;

use super::{capture, put, read};

/// Copies the local toolchain and crate notices without downloading or installing anything.
/// Includes build and tooling dependencies too. This is an attribution inventory, not a link map.
/// A dependency with a new license layout needs review rather than silently shipping no text.
pub(super) fn copy(destination: &Path, packages: &[Value], compiler: &str) -> Result<(), String> {
    let sysroot = capture(Command::new(compiler).args(["--print", "sysroot"]))?;
    let rust_docs = Path::new(&sysroot).join("share/doc/rust");
    let std_notices = "COPYRIGHT-library.html";
    put(
        &destination.join("rust").join(std_notices),
        &read(rust_docs.join(std_notices))?,
    )?;
    copy_files(
        &rust_docs.join("licenses"),
        &destination.join("rust/licenses"),
        |_| true,
    )?;

    let mut index = String::from(
        "Kuna: see source/LICENSE. Rust standard library: see rust/COPYRIGHT-library.html.\n\nLocked registry packages (including build tools):\n",
    );
    for package in packages
        .iter()
        .filter(|package| !package["source"].is_null())
    {
        let field = |key: &str| {
            package[key]
                .as_str()
                .ok_or_else(|| format!("missing Cargo package field {key}"))
        };
        let name = field("name")?;
        let version = field("version")?;
        let license = field("license")?;
        let source = Path::new(field("manifest_path")?)
            .parent()
            .ok_or("missing crate directory")?;
        let directory = format!("{name}-{version}");
        copy_files(source, &destination.join(&directory), crate_notice)?;
        index.push_str(&format!("{directory}: {license}\n"));
    }
    put(&destination.join("INDEX.txt"), index.as_bytes())
}

fn crate_notice(name: &str) -> bool {
    let name = name.to_ascii_uppercase();
    ["LICENSE", "LICENCE", "COPYING", "COPYRIGHT", "NOTICE", "UNLICENSE"]
        .iter()
        .any(|prefix| name.starts_with(prefix))
}

fn copy_files(
    source: &Path,
    destination: &Path,
    include: impl Fn(&str) -> bool,
) -> Result<(), String> {
    let mut copied = false;
    for entry in
        fs::read_dir(source).map_err(|error| format!("read {}: {error}", source.display()))?
    {
        let entry = entry.map_err(|error| error.to_string())?;
        let filename = entry.file_name();
        if !include(filename.to_str().ok_or("non-UTF-8 notice filename")?) {
            continue;
        }
        if !entry
            .file_type()
            .map_err(|error| error.to_string())?
            .is_file()
        {
            return Err(format!("review notice layout in {}", source.display()));
        }
        put(&destination.join(filename), &read(entry.path())?)?;
        copied = true;
    }
    if !copied {
        return Err(format!(
            "missing redistribution texts in {}",
            source.display()
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_package_keeps_supplemental_notices_not_only_the_primary_license() {
        for name in
            ["LICENSE", "LICENSE-UNICODE", "COPYRIGHT", "COPYING", "UNLICENSE", "NOTICE.txt"]
        {
            assert!(crate_notice(name));
        }
        assert!(!crate_notice("Cargo.toml"));
    }
}
