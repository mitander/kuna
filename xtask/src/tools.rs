//! Checksum-pinned contributor tools. Checks use local installs and never download them.

use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};

use super::{capture_stdout, run};

const FORMAT_TOOLCHAIN: &str = "nightly-2026-07-03";
const DPRINT_VERSION: &str = "0.60.1";
const RUFF_VERSION: &str = "0.16.6";
const EXEC_VERSION: &str = "0.8.0";
const PYRIGHT_VERSION: &str = "1.1.411";
const PYRIGHT_SHA256: &str = "bd5c488fc20fa237a944279bf32cae2f986cf10d5d5d9e8705819859daeb2f4a";

struct HostTools {
    architecture: &'static str,
    operating_system: &'static str,
    target: &'static str,
    dprint_sha256: &'static str,
    ruff_sha256: &'static str,
    exec_sha256: &'static str,
}

const HOST_TOOLS: [HostTools; 4] = [
    HostTools {
        architecture: "x86_64",
        operating_system: "linux",
        target: "x86_64-unknown-linux-gnu",
        dprint_sha256: "5612c587a34dfbbda37162d46755f9e8c6a4efba7950920b2a308ea84ce0886a",
        ruff_sha256: "0696335ef16615d8c7445ad438750eb0f55b3da6f153df21265a7c6d5750254f",
        exec_sha256: "63d1b8ce91de1a8c28f0452bd99e31afed2d9e97f82263cc48f50e76b4cf24ef",
    },
    HostTools {
        architecture: "aarch64",
        operating_system: "linux",
        target: "aarch64-unknown-linux-gnu",
        dprint_sha256: "03fd8908f9b418bdc4701347ff0527a59d1c08db2bc09a9f5d8101eb711e7fe2",
        ruff_sha256: "3c1b99f65b8bf2df64ff099ee072e11b4652813e2c164ec875a26fc9e99be88f",
        exec_sha256: "5466142ea72e1ba4485468a4d79542444bf1b4b1c7084c45de7464ef4b2a56bc",
    },
    HostTools {
        architecture: "x86_64",
        operating_system: "macos",
        target: "x86_64-apple-darwin",
        dprint_sha256: "551fd5b0ce32a83682f6aaa425317db54402451a0ab66b46c0e11e17900f7db8",
        ruff_sha256: "87cce7e591603efa979be9044ac00835638a5d9052947070b6e2e7c0cdb21940",
        exec_sha256: "b690ac15fdeaa870f6927553e426daaa4b09223be39d95b2b67d6f6f098e2201",
    },
    HostTools {
        architecture: "aarch64",
        operating_system: "macos",
        target: "aarch64-apple-darwin",
        dprint_sha256: "b495103be1c01ba097449d73af3d76bbcef3deb291b87e9b7db6e8d12d497ef6",
        ruff_sha256: "77513748c833b435b82453ba20e07db808ef6c5121945ede80a6cf21bee468a4",
        exec_sha256: "f05acbb0f0fa4cdab2b9df752c6df4db98fff28b56e8c9abe4757554c9607b94",
    },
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

/// Paths to this checkout's tools. The paths alone don't mean the tools are installed or verified.
pub(super) struct Tools {
    root: PathBuf,
    pub(super) ruff: PathBuf,
}

impl Tools {
    /// Returns this checkout's `.dev-tools` paths without I/O or installing anything.
    pub(super) fn local() -> Self {
        Self::at(&Path::new(env!("CARGO_MANIFEST_DIR")).join("../.dev-tools"))
    }

    fn at(root: &Path) -> Self {
        Self {
            root: root.to_owned(),
            ruff: root.join("bin/ruff"),
        }
    }

    /// Checks installed tool versions and plugin checksums without installing anything.
    /// Missing tools and version or checksum mismatches report how to run setup.
    pub(super) fn check(&self) -> Result<(), String> {
        for (path, expected) in [
            (
                self.root.join("bin/dprint"),
                format!("dprint {DPRINT_VERSION}"),
            ),
            (self.ruff.clone(), format!("ruff {RUFF_VERSION}")),
        ] {
            let observed = capture_stdout(Command::new(path).arg("--version"))
                .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
            if observed != expected {
                return Err(format!(
                    "expected {expected}, found {observed}. Run cargo xtask setup."
                ));
            }
        }
        check_node()?;
        let observed = capture_stdout(self.pyright_command().arg("--version"))
            .map_err(|error| format!("{error}\nInstall Node.js and run cargo xtask setup."))?;
        if observed != format!("pyright {PYRIGHT_VERSION}") {
            return Err(format!(
                "expected pyright {PYRIGHT_VERSION}, found {observed}. Run cargo xtask setup."
            ));
        }
        verify_checksum(&self.root.join("pyright.tgz"), PYRIGHT_SHA256)?;

        for (name, digest) in PLUGINS {
            verify_checksum(&self.root.join("plugins").join(name), digest)?;
        }
        let host = host_tools(env::consts::ARCH, env::consts::OS)?;
        verify_checksum(&self.exec_archive(host.target), host.exec_sha256)?;
        capture_stdout(rustup_without_auto_install().args([
            "which",
            "--toolchain",
            FORMAT_TOOLCHAIN,
            "rustfmt",
        ]))
        .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
        Ok(())
    }

    fn pyright_command(&self) -> Command {
        let mut command = Command::new("node");
        command.arg(self.root.join("pyright/index.js"));
        command
    }

    /// Checks all maintained Python with the repository's strict configuration.
    /// Requires the local tools to have passed `check`. Does not install tools or open sockets.
    pub(super) fn check_python_types(&self) -> Result<(), String> {
        run(self
            .pyright_command()
            .args(["--project", "pyrightconfig.json", "--warnings"]))
    }

    fn exec_archive(&self, target: &str) -> PathBuf {
        self.root
            .join("plugins")
            .join(format!("exec-{EXEC_VERSION}-{target}.zip"))
    }

    /// Runs a dprint operation with this checkout's config, plugins and cache.
    /// Check tool readiness first. The operation must be chosen by xtask, not untrusted input.
    pub(super) fn dprint(&self, operation: &str) -> Result<(), String> {
        run(&mut self.dprint_command(operation))
    }

    /// Builds the local dprint invocation without executing it or checking tool readiness.
    pub(super) fn dprint_command(&self, operation: &str) -> Command {
        let mut command = Command::new(self.root.join("bin/dprint"));
        command
            .args([operation, "--config", "dprint.json"])
            .env("DPRINT_CACHE_DIR", self.root.join("cache"));
        command
    }
}

fn check_node() -> Result<(), String> {
    let version = capture_stdout(Command::new("node").arg("--version")).map_err(|error| {
        format!("{error}\nInstall Node.js 22+ before running contributor checks.")
    })?;
    let major = version
        .strip_prefix('v')
        .and_then(|value| value.split('.').next())
        .and_then(|value| value.parse::<u32>().ok());
    if major.is_none_or(|major| major < 22) {
        return Err(format!("Node.js 22+ required, found {version}."));
    }
    Ok(())
}

fn rustup_without_auto_install() -> Command {
    let mut command = Command::new("rustup");

    // Rustup 1.29 defaults to installing missing toolchains, even during `which`.
    command.env("RUSTUP_AUTO_INSTALL", "0");
    command
}

fn host_tools(architecture: &str, operating_system: &str) -> Result<&'static HostTools, String> {
    HOST_TOOLS
        .iter()
        .find(|host| host.architecture == architecture && host.operating_system == operating_system)
        .ok_or_else(|| format!("no pinned tools for {architecture}-{operating_system}"))
}

/// Downloads and installs Rust components and checksum-pinned contributor tools.
/// A failure can leave tools already installed. Does not fetch Cargo dependencies, change shell
/// configuration or change the default toolchain. Only the explicit setup command calls this.
pub(super) fn setup() -> Result<(), String> {
    check_node()?;
    let host = host_tools(env::consts::ARCH, env::consts::OS)?;
    let target = host.target;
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

    let pyright_archive = tools.root.join("pyright.tgz");
    download_verified(
        &format!("https://registry.npmjs.org/pyright/-/pyright-{PYRIGHT_VERSION}.tgz"),
        &pyright_archive,
        PYRIGHT_SHA256,
    )?;
    fs::create_dir_all(tools.root.join("pyright")).map_err(|error| error.to_string())?;
    run(Command::new("tar")
        .arg("-xzf")
        .arg(&pyright_archive)
        .arg("-C")
        .arg(tools.root.join("pyright"))
        .arg("--strip-components=1"))?;

    let dprint_archive = tools.root.join("dprint.zip");
    download_verified(
        &format!(
            "https://github.com/dprint/dprint/releases/download/{DPRINT_VERSION}/dprint-{target}.zip"
        ),
        &dprint_archive,
        host.dprint_sha256,
    )?;
    run(Command::new("unzip")
        .args(["-o", "-q"])
        .arg(&dprint_archive)
        .arg("dprint")
        .arg("-d")
        .arg(tools.root.join("bin")))?;
    fs::remove_file(dprint_archive).map_err(|error| error.to_string())?;

    let ruff_archive = tools.root.join("ruff.tar.gz");
    download_verified(
        &format!(
            "https://github.com/astral-sh/ruff/releases/download/{RUFF_VERSION}/ruff-{target}.tar.gz"
        ),
        &ruff_archive,
        host.ruff_sha256,
    )?;
    run(Command::new("tar")
        .arg("-xzf")
        .arg(&ruff_archive)
        .arg("-C")
        .arg(tools.root.join("bin"))
        .args(["--strip-components=1", &format!("ruff-{target}/ruff")]))?;
    fs::remove_file(ruff_archive).map_err(|error| error.to_string())?;

    for (name, digest) in PLUGINS {
        download_verified(
            &format!("https://plugins.dprint.dev/{name}"),
            &tools.root.join("plugins").join(name),
            digest,
        )?;
    }
    download_verified(
        &format!(
            "https://plugins.dprint.dev/dprint/dprint-plugin-exec/{EXEC_VERSION}/asset/dprint-plugin-exec-{target}.zip"
        ),
        &tools.exec_archive(target),
        host.exec_sha256,
    )?;
    tools.check()?;

    tools.dprint("output-file-paths")
}

fn download_verified(url: &str, path: &Path, digest: &str) -> Result<(), String> {
    if path.is_file() && verify_checksum(path, digest).is_ok() {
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

    if let Err(error) = verify_checksum(path, digest) {
        let _ = fs::remove_file(path);
        return Err(error);
    }
    Ok(())
}

fn verify_checksum(path: &Path, digest: &str) -> Result<(), String> {
    let observed = capture_stdout(Command::new("shasum").args(["-a", "256"]).arg(path))
        .or_else(|_| capture_stdout(Command::new("sha256sum").arg(path)))?;
    if observed.split_whitespace().next() != Some(digest) {
        return Err(format!(
            "{}: checksum mismatch. Run cargo xtask setup.",
            path.display()
        ));
    }
    Ok(())
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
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
            rustup_without_auto_install().get_envs().collect::<Vec<_>>(),
            vec![("RUSTUP_AUTO_INSTALL".as_ref(), Some("0".as_ref()))]
        );

        // Stable cargo fmt shares the code layout. Canonical formatting also uses nightly import
        // grouping and comment wrapping.
        let stable = include_str!("../../rustfmt.toml");
        let nightly = include_str!("../../rustfmt-nightly.toml");
        for line in stable.lines().filter(|line| !line.is_empty()) {
            assert!(nightly.lines().any(|candidate| candidate == line));
        }
        assert!(nightly.contains("imports_granularity = \"Crate\""));
        assert!(nightly.contains("group_imports = \"StdExternalCrate\""));
        assert!(nightly.contains("wrap_comments = true"));
        assert!(nightly.contains("comment_width = 100"));
    }

    #[test]
    fn unit_python_formatter_repairs_only_import_order_before_formatting() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../dprint.json")).unwrap();
        let commands: Vec<_> = config["exec"]["commands"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|command| command["exts"] == serde_json::json!(["py"]))
            .map(|command| command["command"].as_str().unwrap())
            .collect();
        assert_eq!(
            commands,
            [
                "\"${configDir}/.dev-tools/bin/ruff\" check --fix --force-exclude --select=I001 --exit-zero --no-cache --stdin-filename {{{file_path}}} -",
                "\"${configDir}/.dev-tools/bin/ruff\" format --force-exclude --stdin-filename {{{file_path}}} -",
            ]
        );
    }

    #[test]
    fn unit_python_check_uses_local_checker_and_strict_scope() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../pyrightconfig.json")).unwrap();
        assert_eq!(config["include"], serde_json::json!(["tests"]));
        assert_eq!(config["extraPaths"], serde_json::json!(["tests"]));
        assert_eq!(config["typeCheckingMode"], "strict");
        assert_eq!(config["pythonVersion"], "3.10");
        assert_eq!(config["pythonPlatform"], "All");

        let tools = Tools::at(Path::new(".dev-tools"));
        let command = tools.pyright_command();
        assert_eq!(command.get_program(), "node");
        assert_eq!(
            command.get_args().collect::<Vec<_>>(),
            vec![Path::new(".dev-tools/pyright/index.js").as_os_str()]
        );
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
        for (architecture, operating_system, manifest_host, target) in [
            (
                "x86_64",
                "linux",
                "linux-x86_64",
                "x86_64-unknown-linux-gnu",
            ),
            (
                "aarch64",
                "linux",
                "linux-aarch64",
                "aarch64-unknown-linux-gnu",
            ),
            ("x86_64", "macos", "darwin-x86_64", "x86_64-apple-darwin"),
            ("aarch64", "macos", "darwin-aarch64", "aarch64-apple-darwin"),
        ] {
            let host = host_tools(architecture, operating_system).unwrap();
            assert_eq!(host.target, target);
            assert_eq!(manifest[manifest_host]["checksum"], host.exec_sha256);
            assert_eq!(
                manifest[manifest_host]["reference"],
                format!("../{}", tools.exec_archive(target).display())
            );
        }
        assert_eq!(manifest["version"], EXEC_VERSION);
        for (architecture, operating_system) in [("riscv64", "linux"), ("x86_64", "windows")] {
            assert!(host_tools(architecture, operating_system).is_err());
        }
    }

    #[test]
    fn unit_pins_cover_each_host() {
        let host_digests = HOST_TOOLS
            .iter()
            .flat_map(|host| [host.dprint_sha256, host.ruff_sha256, host.exec_sha256]);
        for digest in host_digests
            .chain(PLUGINS.map(|(_, digest)| digest))
            .chain([PYRIGHT_SHA256])
        {
            assert_eq!(digest.len(), 64);
            assert!(digest.bytes().all(|byte| byte.is_ascii_hexdigit()));
        }
    }
}
