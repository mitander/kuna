//! Assemble an attributable native Linux archive. No installation, profile selection or support
//! qualification occurs here. The source snapshot and checksums describe the exact build inputs.

use std::{
    collections::BTreeMap,
    env, fs,
    path::{Component, Path, PathBuf},
    process::Command,
};

use sha2::{Digest, Sha256};

const TARGET: &str = "x86_64-unknown-linux-gnu";
const FLAGS: &str = "-Ctarget-cpu=x86-64\x1f-Clinker=cc";
const NAME: &str = "kuna-linux-x86_64";

/// Prepares an archive in a new destination directory whose parent already exists.
/// A destination inside the checkout must be Git-ignored. Failure can leave partial output.
pub(super) fn prepare(arguments: &[String]) -> Result<(), String> {
    let output = output_path(arguments)?;
    if env::consts::OS != "linux" || env::consts::ARCH != "x86_64" {
        return Err(
            "package requires native Linux x86-64. Cross-compilation is not qualification".into(),
        );
    }

    let root = env::current_dir().map_err(|error| error.to_string())?;
    let output = if output.is_absolute() {
        output
    } else {
        root.join(output)
    };
    // The output must not become an input to its own source inventory.
    if output.starts_with(&root)
        && !Command::new("git")
            .args(["check-ignore", "--quiet", "--no-index", "--"])
            .arg(&output)
            .status()
            .map_err(|error| error.to_string())?
            .success()
    {
        return Err("package output inside the checkout must be Git-ignored (use .build/)".into());
    }

    let source = source_files()?;
    let revision = capture(Command::new("git").args(["rev-parse", "HEAD"]))?;
    let delta = capture_bytes(Command::new("git").args(["diff", "--binary", "HEAD", "--"]))?;

    let toolchain = toolchain()?;
    let compiler =
        capture(Command::new("rustup").args(["which", "--toolchain", &toolchain, "rustc"]))?;
    let compiler_version = capture(Command::new(&compiler).arg("-vV"))?;
    if !compiler_version.contains(&format!("host: {TARGET}")) {
        return Err(format!("package compiler must run on {TARGET}"));
    }

    // Refuse even an empty existing destination. A failed assembly remains visibly partial and is
    // never repaired by deleting or overwriting somebody else's files.
    fs::create_dir(&output).map_err(|error| format!("create {}: {error}", output.display()))?;
    let package = output.join(NAME);
    fs::create_dir(&package).map_err(|error| error.to_string())?;

    for (path, expected) in &source {
        let bytes = read(path)?;
        if digest(&bytes) != *expected {
            return Err(format!("source changed while copying: {path}"));
        }
        let snapshot = package.join("source").join(path);
        put(&snapshot, &bytes)?;
        fs::set_permissions(
            &snapshot,
            fs::metadata(path)
                .map_err(|error| error.to_string())?
                .permissions(),
        )
        .map_err(|error| error.to_string())?;
    }
    put(&package.join("source.patch"), &delta)?;
    put(&package.join("README.md"), b"# Prepared Kuna Linux archive\n\nRead [the operator guide](source/docs/protected-access.md#use-a-prepared-linux-archive) before installation.\nThe executable is `bin/kuna`. Configuration templates are in `source/config/`.\nSource and its [license](source/LICENSE) are retained under `source/`.\nThis archive does not qualify an installed service, client or capacity profile.\n")?;

    let command = build_command(&toolchain, &compiler);
    let command_identity = format!("{command:?}");
    let binary = super::build_binary_with(command, Some(&package.join("build.log")))?;
    let bytes = read(&binary)?;
    put(&package.join("bin/kuna"), &bytes)?;
    executable(&package.join("bin/kuna"))?;

    let runtime = capture(
        Command::new("readelf")
            .args(["--program-headers", "--dynamic", "--version-info"])
            .arg(&binary),
    )?;
    put(&package.join("runtime.txt"), runtime.as_bytes())?;

    let cargo_version = capture(Command::new("cargo").args([&format!("+{toolchain}"), "-Vv"]))?;
    let rustflags = FLAGS.split('\x1f').collect::<Vec<_>>();
    let binary_sha256 = digest(&bytes);
    let build_os = capture(Command::new("uname").args(["-srvmo"]))?;
    let os_release =
        String::from_utf8(read("/etc/os-release")?).map_err(|error| error.to_string())?;
    let linker_driver = capture(Command::new("cc").arg("--version"))?;
    let linker = capture(Command::new("ld").arg("--version"))?;
    let libc = capture(Command::new("ldd").arg("--version"))?;

    let build = serde_json::json!({
        "schema_version": 1,
        "qualification": "package preparation only, no supported client, capacity or installed service",
        "source_revision": revision,
        "source_files_sha256": source,
        "source_delta": "source.patch plus the complete source/ snapshot (including nonignored new files)",
        "toolchain": toolchain,
        "compiler": compiler_version,
        "cargo": cargo_version,
        "target": TARGET,
        "cpu_baseline": "x86-64 (LLVM baseline, not x86-64-v2/v3/v4 or native)",
        "rustflags": rustflags,
        "cargo_command_prefix": command_identity,
        "cargo_diagnostics": "build.log (verbose compiler invocations or Cargo freshness diagnostics)",
        "cargo_build_arguments": super::BUILD_BINARY_ARGUMENTS,
        "binary_sha256": binary_sha256,
        "build_os": build_os,
        "os_release": os_release,
        "linker_driver": linker_driver,
        "linker": linker,
        "libc": libc,
        "runtime_requirements": "See runtime.txt for ELF interpreter, needed libraries and symbol versions. No minimum distribution is qualified.",
        "operating_profile": null,
    });
    put(
        &package.join("build.json"),
        &serde_json::to_vec_pretty(&build).map_err(|error| error.to_string())?,
    )?;

    if source_files()? != source {
        return Err("source changed during packaging. Discard this partial output and retry in a new directory".into());
    }

    let files = tree_files(&package)?;
    put(
        &package.join("SHA256SUMS"),
        checksum_text(&files).as_bytes(),
    )?;

    let archive = format!("{NAME}.tar.gz");
    super::run(
        Command::new("tar")
            .arg("-czf")
            .arg(output.join(&archive))
            .arg("-C")
            .arg(&output)
            .arg(NAME),
    )?;
    let archive_digest = digest(&read(output.join(&archive))?);
    put(
        &output.join("SHA256SUMS"),
        format!("{archive_digest}  {archive}\n").as_bytes(),
    )?;

    eprintln!(
        "Package prepared: {} (not installed or qualified)",
        output.join(archive).display()
    );
    Ok(())
}

fn output_path(arguments: &[String]) -> Result<PathBuf, String> {
    match arguments {
        [option, path] if option == "--output" && !path.is_empty() => {
            let path = PathBuf::from(path);
            if path
                .components()
                .any(|part| matches!(part, Component::ParentDir))
            {
                return Err("package output must not contain '..'".into());
            }
            Ok(path)
        }
        _ => Err("usage: cargo xtask package --output NEW_DIR (parent must exist)".into()),
    }
}

fn toolchain() -> Result<String, String> {
    // Keep the compiler pin at its existing owner instead of introducing a package-specific pin.
    let text =
        String::from_utf8(read("rust-toolchain.toml")?).map_err(|error| error.to_string())?;
    text.lines()
        .find_map(|line| {
            line.strip_prefix("channel = \"")
                .and_then(|value| value.strip_suffix('"'))
                .map(str::to_owned)
        })
        .ok_or_else(|| "rust-toolchain.toml has no compiler channel".into())
}

fn build_command(toolchain: &str, compiler: &str) -> Command {
    let mut command = Command::new("cargo");
    command
        .args([
            &format!("+{toolchain}"),
            "--config",
            "build.rustc-wrapper=\"\"",
            "--config",
            "build.rustc-workspace-wrapper=\"\"",
        ])
        .args(["--config", "profile.release.overflow-checks=true", "--verbose"])
        .env("CARGO_BUILD_TARGET", TARGET)
        .env("CARGO_PROFILE_RELEASE_OVERFLOW_CHECKS", "true")
        .env("RUSTC", compiler)
        .env("CARGO_ENCODED_RUSTFLAGS", FLAGS)
        .env("RUSTUP_AUTO_INSTALL", "0")
        .env_remove("RUSTFLAGS")
        .env_remove("RUSTC_WRAPPER")
        .env_remove("RUSTC_WORKSPACE_WRAPPER")
        .env_remove("CARGO_BUILD_RUSTC_WRAPPER")
        .env_remove("CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER");
    command
}

fn source_files() -> Result<BTreeMap<String, String>, String> {
    let files = capture(Command::new("git").args([
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
    ]))?;
    let mut inventory = BTreeMap::new();
    for path in files.split('\0').filter(|path| !path.is_empty()) {
        validate_path(path)?;
        match fs::symlink_metadata(path) {
            Ok(metadata) if metadata.is_file() => {
                inventory.insert(path.to_owned(), digest(&read(path)?));
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
            _ => return Err(format!("source is not a regular file: {path}")),
        }
    }
    Ok(inventory)
}

fn validate_path(path: &str) -> Result<(), String> {
    if path.contains(['\n', '\r', '\\'])
        || Path::new(path)
            .components()
            .any(|part| !matches!(part, Component::Normal(_)))
    {
        return Err(format!("unsupported source path: {path:?}"));
    }
    Ok(())
}

fn tree_files(root: &Path) -> Result<BTreeMap<String, String>, String> {
    let mut files = BTreeMap::new();
    let mut directories = vec![root.to_owned()];
    while let Some(directory) = directories.pop() {
        for entry in fs::read_dir(directory).map_err(|error| error.to_string())? {
            let entry = entry.map_err(|error| error.to_string())?;
            if entry
                .file_type()
                .map_err(|error| error.to_string())?
                .is_dir()
            {
                directories.push(entry.path());
            } else {
                let path = entry.path();
                let relative = path
                    .strip_prefix(root)
                    .map_err(|error| error.to_string())?
                    .to_str()
                    .ok_or("non-UTF-8 package path")?
                    .to_owned();
                files.insert(relative, digest(&read(path)?));
            }
        }
    }
    Ok(files)
}

fn checksum_text(files: &BTreeMap<String, String>) -> String {
    files
        .iter()
        .map(|(path, hash)| format!("{hash}  {path}\n"))
        .collect()
}

fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn read(path: impl AsRef<Path>) -> Result<Vec<u8>, String> {
    fs::read(path.as_ref()).map_err(|error| format!("read {}: {error}", path.as_ref().display()))
}

fn put(path: &Path, bytes: &[u8]) -> Result<(), String> {
    fs::create_dir_all(path.parent().ok_or("package file needs a parent")?)
        .map_err(|error| error.to_string())?;
    fs::write(path, bytes).map_err(|error| error.to_string())
}

#[cfg(unix)]
fn executable(path: &Path) -> Result<(), String> {
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).map_err(|error| error.to_string())
}

#[cfg(not(unix))]
fn executable(_path: &Path) -> Result<(), String> {
    Err("Linux packaging needs Unix permissions".into())
}

fn capture(command: &mut Command) -> Result<String, String> {
    String::from_utf8(capture_bytes(command)?)
        .map(|text| text.trim_end_matches('\n').to_owned())
        .map_err(|error| error.to_string())
}

fn capture_bytes(command: &mut Command) -> Result<Vec<u8>, String> {
    let output = command.output().map_err(|error| error.to_string())?;
    if !output.status.success() {
        return Err(format!(
            "{command:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        ));
    }
    Ok(output.stdout)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_package_output_path_requires_explicit_output_without_parent_traversal() {
        assert_eq!(
            output_path(&["--output".into(), ".build/package".into()]).unwrap(),
            Path::new(".build/package")
        );
        for arguments in
            [vec![], vec!["--output".into()], vec!["--output".into(), "../store".into()]]
        {
            assert!(output_path(&arguments).is_err());
        }
    }

    #[test]
    fn unit_package_source_paths_must_be_portable() {
        for path in ["/etc/kuna", "../store", "source\nentry", "source\\entry"] {
            assert!(validate_path(path).is_err());
        }
        validate_path("crates/kuna-engine/src/lib.rs").unwrap();
    }

    #[test]
    fn unit_package_digest_encodes_sha256_as_lowercase_hex() {
        assert_eq!(
            digest(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn unit_package_overrides_ambient_cpu_flags_and_keeps_custom_target_directory() {
        let command = build_command("1.98.0", "/pinned/rustc");
        assert_eq!(
            command.get_args().collect::<Vec<_>>(),
            [
                "+1.98.0",
                "--config",
                "build.rustc-wrapper=\"\"",
                "--config",
                "build.rustc-workspace-wrapper=\"\"",
                "--config",
                "profile.release.overflow-checks=true",
                "--verbose"
            ]
        );
        let environment: BTreeMap<_, _> = command.get_envs().collect();
        assert_eq!(
            environment[std::ffi::OsStr::new("CARGO_ENCODED_RUSTFLAGS")],
            Some(std::ffi::OsStr::new("-Ctarget-cpu=x86-64\x1f-Clinker=cc"))
        );
        assert_eq!(
            environment[std::ffi::OsStr::new("CARGO_BUILD_TARGET")],
            Some(std::ffi::OsStr::new("x86_64-unknown-linux-gnu"))
        );
        assert!(!environment.contains_key(std::ffi::OsStr::new("CARGO_TARGET_DIR")));
        assert_eq!(environment[std::ffi::OsStr::new("RUSTC_WRAPPER")], None);
    }
}
