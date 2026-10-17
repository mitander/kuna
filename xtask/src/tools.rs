//! Checksum-pinned repository-local formatters. Checks use local plugins and cannot fetch them.

use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

use super::{run, stdout};

const FORMAT_TOOLCHAIN: &str = "nightly-2026-07-03";
const DPRINT_VERSION: &str = "0.60.1";
const RUFF_VERSION: &str = "0.16.6";
const DPRINT_DIGESTS: [&str; 4] = [
    "5612c587a34dfbbda37162d46755f9e8c6a4efba7950920b2a308ea84ce0886a",
    "03fd8908f9b418bdc4701347ff0527a59d1c08db2bc09a9f5d8101eb711e7fe2",
    "551fd5b0ce32a83682f6aaa425317db54402451a0ab66b46c0e11e17900f7db8",
    "b495103be1c01ba097449d73af3d76bbcef3deb291b87e9b7db6e8d12d497ef6",
];
const RUFF_DIGESTS: [&str; 4] = [
    "0696335ef16615d8c7445ad438750eb0f55b3da6f153df21265a7c6d5750254f",
    "3c1b99f65b8bf2df64ff099ee072e11b4652813e2c164ec875a26fc9e99be88f",
    "87cce7e591603efa979be9044ac00835638a5d9052947070b6e2e7c0cdb21940",
    "77513748c833b435b82453ba20e07db808ef6c5121945ede80a6cf21bee468a4",
];
const EXEC_VERSION: &str = "0.8.0";
const EXEC_DIGESTS: [&str; 4] = [
    "63d1b8ce91de1a8c28f0452bd99e31afed2d9e97f82263cc48f50e76b4cf24ef",
    "5466142ea72e1ba4485468a4d79542444bf1b4b1c7084c45de7464ef4b2a56bc",
    "b690ac15fdeaa870f6927553e426daaa4b09223be39d95b2b67d6f6f098e2201",
    "f05acbb0f0fa4cdab2b9df752c6df4db98fff28b56e8c9abe4757554c9607b94",
];
const PLUGINS: [(&str, &str); 3] = [
    (
        "markdown-0.22.0.wasm",
        "0155dfc4789350a145bc0970a7110bc94f342e365c0a9905cd965c032ecdf2c5",
    ),
    (
        "json-0.21.0.wasm",
        "188a08916eeccf2414e06c8b51d8f44d3695f055a0d63cef39eace0a11e247bc",
    ),
    (
        "toml-0.9.0.wasm",
        "776e088ed4255a51a80e3640e5fd20b15661147e86df3e99611aaa37e9c59852",
    ),
];

/// Repository-local tool paths. Constructing them does not establish installation or identity.
pub(super) struct Tools {
    root: PathBuf,
    pub(super) ruff: PathBuf,
}

impl Tools {
    /// Selects this checkout's `.dev-tools` paths without I/O or provisioning.
    pub(super) fn local() -> Self {
        Self::at(&Path::new(env!("CARGO_MANIFEST_DIR")).join("../.dev-tools"))
    }

    fn at(root: &Path) -> Self {
        Self {
            root: root.to_owned(),
            ruff: root.join("bin/ruff"),
        }
    }

    /// Runs installed version probes and verifies plugin checksums without installing anything.
    /// Missing or mismatched tools fail with an explicit setup instruction.
    pub(super) fn check(&self) -> Result<(), String> {
        for (path, expected) in [
            (
                self.root.join("bin/dprint"),
                format!("dprint {DPRINT_VERSION}"),
            ),
            (self.ruff.clone(), format!("ruff {RUFF_VERSION}")),
        ] {
            let observed = stdout(Command::new(path).arg("--version"))
                .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
            if observed != expected {
                return Err(format!(
                    "expected {expected}, found {observed}. Run cargo xtask setup."
                ));
            }
        }
        for (name, digest) in PLUGINS {
            verify(&self.root.join("plugins").join(name), digest)?;
        }
        let (target, index) = host_target()?;
        verify(&self.exec_archive(target), EXEC_DIGESTS[index])?;
        stdout(local_rustup().args(["which", "--toolchain", FORMAT_TOOLCHAIN, "rustfmt"]))
            .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
        Ok(())
    }

    fn exec_archive(&self, target: &str) -> PathBuf {
        self.root
            .join("plugins")
            .join(format!("exec-{EXEC_VERSION}-{target}.zip"))
    }

    /// Runs a fixed xtask-selected dprint operation with this checkout's config, plugins and cache.
    /// The caller checks tool readiness first. The operation is trusted contributor code, not input.
    pub(super) fn dprint(&self, operation: &str) -> Result<(), String> {
        run(Command::new(self.root.join("bin/dprint"))
            .args([operation, "--config", "dprint.json"])
            .env("DPRINT_CACHE_DIR", self.root.join("cache")))
    }
}

fn local_rustup() -> Command {
    let mut command = Command::new("rustup");
    // Rustup 1.29 defaults to installing missing toolchains, even during `which`.
    command.env("RUSTUP_AUTO_INSTALL", "0");
    command
}

fn host_target() -> Result<(&'static str, usize), String> {
    match (env::consts::ARCH, env::consts::OS) {
        ("x86_64", "linux") => Ok(("x86_64-unknown-linux-gnu", 0)),
        ("aarch64", "linux") => Ok(("aarch64-unknown-linux-gnu", 1)),
        ("x86_64", "macos") => Ok(("x86_64-apple-darwin", 2)),
        ("aarch64", "macos") => Ok(("aarch64-apple-darwin", 3)),
        (arch, os) => Err(format!("no pinned tools for {arch}-{os}")),
    }
}

/// Provisions Rust components and checksum-pinned local formatters using network access.
/// May leave completed provisioning on failure. Does not fetch Cargo dependencies, alter shell
/// configuration or change the default toolchain. Only the explicit setup lane calls this function.
pub(super) fn setup() -> Result<(), String> {
    let (target, index) = host_target()?;
    let tools = Tools::local();

    fs::create_dir_all(tools.root.join("bin")).map_err(|error| error.to_string())?;
    fs::create_dir_all(tools.root.join("plugins")).map_err(|error| error.to_string())?;

    for component in ["clippy", "rustfmt"] {
        run(Command::new("rustup").args(["component", "add", component]))?;
    }
    run(Command::new("rustup").args([
        "toolchain",
        "install",
        FORMAT_TOOLCHAIN,
        "--profile",
        "minimal",
        "--component",
        "rustfmt",
    ]))?;

    let dprint_archive = tools.root.join("dprint.zip");
    download(
        &format!(
            "https://github.com/dprint/dprint/releases/download/{DPRINT_VERSION}/dprint-{target}.zip"
        ),
        &dprint_archive,
        DPRINT_DIGESTS[index],
    )?;
    run(Command::new("unzip")
        .args(["-o", "-q"])
        .arg(&dprint_archive)
        .arg("dprint")
        .arg("-d")
        .arg(tools.root.join("bin")))?;
    fs::remove_file(dprint_archive).map_err(|error| error.to_string())?;

    let ruff_archive = tools.root.join("ruff.tar.gz");
    download(
        &format!(
            "https://github.com/astral-sh/ruff/releases/download/{RUFF_VERSION}/ruff-{target}.tar.gz"
        ),
        &ruff_archive,
        RUFF_DIGESTS[index],
    )?;
    run(Command::new("tar")
        .arg("-xzf")
        .arg(&ruff_archive)
        .arg("-C")
        .arg(tools.root.join("bin"))
        .args(["--strip-components=1", &format!("ruff-{target}/ruff")]))?;
    fs::remove_file(ruff_archive).map_err(|error| error.to_string())?;

    for (name, digest) in PLUGINS {
        download(
            &format!("https://plugins.dprint.dev/{name}"),
            &tools.root.join("plugins").join(name),
            digest,
        )?;
    }
    download(
        &format!(
            "https://plugins.dprint.dev/dprint/dprint-plugin-exec/{EXEC_VERSION}/asset/dprint-plugin-exec-{target}.zip"
        ),
        &tools.exec_archive(target),
        EXEC_DIGESTS[index],
    )?;
    tools.check()?;

    tools.dprint("output-file-paths")
}

fn download(url: &str, path: &Path, digest: &str) -> Result<(), String> {
    if path.is_file() && verify(path, digest).is_ok() {
        return Ok(());
    }

    run(Command::new("curl")
        .args([
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            "=https",
            "--max-time",
            "120",
            "--output",
        ])
        .arg(path)
        .arg(url))?;

    if let Err(error) = verify(path, digest) {
        let _ = fs::remove_file(path);
        return Err(error);
    }
    Ok(())
}

fn verify(path: &Path, digest: &str) -> Result<(), String> {
    let observed = stdout(Command::new("shasum").args(["-a", "256"]).arg(path))
        .or_else(|_| stdout(Command::new("sha256sum").arg(path)))?;
    if observed.split_whitespace().next() != Some(digest) {
        return Err(format!(
            "{}: checksum mismatch. Run cargo xtask setup.",
            path.display()
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_formatter_config_selects_pinned_toolchain_without_installing() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../dprint.json")).unwrap();
        let command = config["exec"]["commands"][0]["command"].as_str().unwrap();
        assert_eq!(
            command,
            format!(
                "env RUSTUP_AUTO_INSTALL=0 rustup run {FORMAT_TOOLCHAIN} rustfmt --emit=stdout --edition=2024 --config-path rustfmt-nightly.toml"
            )
        );
        assert_eq!(
            local_rustup().get_envs().collect::<Vec<_>>(),
            vec![("RUSTUP_AUTO_INSTALL".as_ref(), Some("0".as_ref()))]
        );

        // Stable cargo fmt keeps the same layout settings. Only the canonical formatter adds
        // nightly import grouping. A second width or density policy would make commands disagree.
        let stable = include_str!("../../rustfmt.toml");
        let nightly = include_str!("../../rustfmt-nightly.toml");
        for line in stable.lines().filter(|line| !line.is_empty()) {
            assert!(nightly.lines().any(|candidate| candidate == line));
        }
        assert!(nightly.contains("imports_granularity = \"Crate\""));
        assert!(nightly.contains("group_imports = \"StdExternalCrate\""));
    }

    #[test]
    fn unit_missing_tools_do_not_install() {
        let missing = env::temp_dir().join(format!("kuna-absent-tools-{}", std::process::id()));
        assert!(!missing.exists());
        assert!(Tools::at(&missing).check().is_err());
        assert!(!missing.exists());
    }

    #[test]
    fn unit_exec_plugin_uses_pinned_local_archives_for_each_host() {
        let manifest: serde_json::Value =
            serde_json::from_str(include_str!("../dprint-exec.json")).unwrap();
        let tools = Tools::at(Path::new(".dev-tools"));
        for (index, (host, target)) in [
            ("linux-x86_64", "x86_64-unknown-linux-gnu"),
            ("linux-aarch64", "aarch64-unknown-linux-gnu"),
            ("darwin-x86_64", "x86_64-apple-darwin"),
            ("darwin-aarch64", "aarch64-apple-darwin"),
        ]
        .into_iter()
        .enumerate()
        {
            assert_eq!(manifest[host]["checksum"], EXEC_DIGESTS[index]);
            assert_eq!(
                manifest[host]["reference"],
                format!("../{}", tools.exec_archive(target).display())
            );
        }
        assert_eq!(manifest["version"], EXEC_VERSION);
    }

    #[test]
    fn unit_pins_cover_each_host() {
        for digest in DPRINT_DIGESTS
            .into_iter()
            .chain(RUFF_DIGESTS)
            .chain(EXEC_DIGESTS)
            .chain(PLUGINS.map(|(_, digest)| digest))
        {
            assert_eq!(digest.len(), 64);
            assert!(digest.bytes().all(|byte| byte.is_ascii_hexdigit()));
        }
    }
}
