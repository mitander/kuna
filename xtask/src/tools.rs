//! Checksum-pinned contributor tools. Checks use local installs and never download them.

use std::{
    env, fs, io,
    path::{Path, PathBuf},
    process::Command,
};

use sha2::{Digest, Sha256};

use super::{capture_stdout, run, terminal};

const DPRINT_VERSION: &str = "0.60.1";
const RUFF_VERSION: &str = "0.16.6";
const PYRIGHT_VERSION: &str = "1.1.411";
const PYRIGHT_SHA256: &str = "bd5c488fc20fa237a944279bf32cae2f986cf10d5d5d9e8705819859daeb2f4a";
const LLVM_COV_VERSION: &str = "0.9.1";
// 27.1 ignores function filters for struct-field deletions. Keep this scope exact without a fork.
const MUTANTS_VERSION: &str = "25.3.1";
const COVERAGE_VERSION: &str = "7.16.0";

struct HostTools {
    architecture: &'static str,
    operating_system: &'static str,
    target: &'static str,
    dprint_sha256: &'static str,
    llvm_cov_sha256: &'static str,
}

const HOST_TOOLS: [HostTools; 4] = [
    HostTools {
        architecture: "x86_64",
        operating_system: "linux",
        target: "x86_64-unknown-linux-gnu",
        dprint_sha256: "5612c587a34dfbbda37162d46755f9e8c6a4efba7950920b2a308ea84ce0886a",
        llvm_cov_sha256: "b3f68e625481fed9b16444174f3fa5ebcdbde4a1878803a35eabe2dcefcdc41a",
    },
    HostTools {
        architecture: "aarch64",
        operating_system: "linux",
        target: "aarch64-unknown-linux-gnu",
        dprint_sha256: "03fd8908f9b418bdc4701347ff0527a59d1c08db2bc09a9f5d8101eb711e7fe2",
        llvm_cov_sha256: "abf5f13c1520f8756d2192bfaaeadb0208f5b7eaa8cadc15bf847befa42b7360",
    },
    HostTools {
        architecture: "x86_64",
        operating_system: "macos",
        target: "x86_64-apple-darwin",
        dprint_sha256: "551fd5b0ce32a83682f6aaa425317db54402451a0ab66b46c0e11e17900f7db8",
        llvm_cov_sha256: "ddf949b82a63017441ea76aa068bdd7e2dde8055f47cd3ef736fdbbd633bc33e",
    },
    HostTools {
        architecture: "aarch64",
        operating_system: "macos",
        target: "aarch64-apple-darwin",
        dprint_sha256: "b495103be1c01ba097449d73af3d76bbcef3deb291b87e9b7db6e8d12d497ef6",
        llvm_cov_sha256: "7e821a6c90c0884f79f759f5d9be50799ade67bb82515186d922f26032ef43b8",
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
    /// Pinned Ruff executable used for Python checks and formatting.
    pub(super) ruff: PathBuf,
    python: PathBuf,
}

impl Tools {
    /// Returns this checkout's `.dev-tools` paths without I/O or installing anything.
    pub(super) fn local() -> Self {
        Self::at(&Path::new(env!("CARGO_MANIFEST_DIR")).join("../.dev-tools"))
    }

    fn at(root: &Path) -> Self {
        Self {
            root: root.to_owned(),
            ruff: root.join("python/bin/ruff"),
            python: root.join("python/bin/python"),
        }
    }

    /// Require the setup version in the checkout, never a Ruff from PATH.
    pub(super) fn check_ruff(&self) -> Result<(), String> {
        check_version(&self.ruff, &format!("ruff {RUFF_VERSION}"))
    }

    /// Check every formatter before writing any file. Neither mode needs Node or Pyright.
    pub(super) fn check_formatters(&self) -> Result<(), String> {
        check_version(
            &self.root.join("bin/dprint"),
            &format!("dprint {DPRINT_VERSION}"),
        )?;

        let plugins = self.root.join("plugins");
        for (name, digest) in PLUGINS {
            verify_checksum(&plugins.join(name), digest)?;
        }
        self.check_ruff()?;
        capture_stdout(rustup_without_auto_install().args(["which", "rustfmt"]))
            .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
        Ok(())
    }

    /// Check Node and the local Pyright package without requiring the formatters.
    pub(super) fn check_pyright(&self) -> Result<(), String> {
        check_node()?;
        let observed = capture_stdout(self.pyright_command().arg("--version"))
            .map_err(|error| format!("{error}\nInstall Node.js and run cargo xtask setup."))?;
        if observed != format!("pyright {PYRIGHT_VERSION}") {
            return Err(format!(
                "expected pyright {PYRIGHT_VERSION}, found {observed}. Run cargo xtask setup."
            ));
        }
        verify_checksum(&self.root.join("pyright.tgz"), PYRIGHT_SHA256)
    }

    /// Require the pinned runner and prevent the caller's pytest options from changing the suite.
    pub(super) fn test_python(&self) -> Result<Command, String> {
        let versions = capture_stdout(Command::new(&self.python).args([
            "-IBc",
            "from importlib.metadata import version; print(version('pytest'), version('pytest-socket'))",
        ]))
        .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
        if versions != "9.2.0 0.8.1" {
            return Err(format!(
                "unexpected pytest and pytest-socket versions: {versions}. Run cargo xtask setup."
            ));
        }
        let mut python = Command::new(&self.python);
        python
            .env_remove("PYTHONPATH")
            .env_remove("PYTEST_ADDOPTS")
            .env_remove("PYTEST_PLUGINS")
            .env("PYTHONDONTWRITEBYTECODE", "1");
        Ok(python)
    }

    /// Checks coverage tools and the active compiler's LLVM tools without downloading anything.
    /// Ordinary checks have no instrumentation dependency.
    pub(super) fn check_coverage(&self) -> Result<(), String> {
        coverage_supported()?;
        let version = capture_stdout(
            Command::new(self.root.join("bin/cargo-llvm-cov")).args(["llvm-cov", "--version"]),
        )
        .map_err(|error| format!("{error}\nRun cargo xtask setup coverage."))?;
        if version != format!("cargo-llvm-cov {LLVM_COV_VERSION}") {
            return Err(format!(
                "unexpected coverage tool: {version}. Run cargo xtask setup coverage."
            ));
        }
        let host = host_tools(env::consts::ARCH, env::consts::OS)?;
        verify_checksum(
            &self.root.join("cargo-llvm-cov.tar.gz"),
            host.llvm_cov_sha256,
        )
        .map_err(|error| format!("{error}\nRun cargo xtask setup coverage."))?;
        let version = capture_stdout(
            Command::new(&self.python)
                .args(["-IBc", "import coverage; print(coverage.__version__)"]),
        )
        .map_err(|error| format!("{error}\nRun cargo xtask setup coverage."))?;
        if version != COVERAGE_VERSION {
            return Err(format!(
                "unexpected coverage.py: {version}. Run cargo xtask setup coverage."
            ));
        }

        let target_libdir =
            capture_stdout(Command::new("rustc").args(["--print", "target-libdir"]))?;
        let llvm_bin = Path::new(&target_libdir)
            .parent()
            .ok_or("rustc reported no target library parent")?
            .join("bin");
        for tool in ["llvm-cov", "llvm-profdata"] {
            capture_stdout(Command::new(llvm_bin.join(tool)).arg("--version"))
                .map_err(|error| format!("{error}\nRun cargo xtask setup coverage."))?;
        }
        Ok(())
    }

    /// Returns the pinned mutation tool, or setup instructions. Does not install anything.
    pub(super) fn mutants(&self) -> Result<PathBuf, String> {
        let path = self.root.join("bin/cargo-mutants");
        let version = capture_stdout(Command::new(&path).args(["mutants", "--version"]))
            .map_err(|error| format!("{error}\nRun cargo xtask setup mutants."))?;
        if version != format!("cargo-mutants {MUTANTS_VERSION}") {
            return Err(format!(
                "unexpected mutation tool: {version}. Run cargo xtask setup mutants."
            ));
        }
        Ok(path)
    }

    fn pyright_command(&self) -> Command {
        let mut command = Command::new("node");
        command.arg(self.root.join("pyright/index.js"));
        command
    }

    /// Checks all maintained Python with the repository's strict configuration.
    /// Requires a successful Pyright preflight. Does not install tools or open sockets.
    pub(super) fn check_python_types(&self) -> Result<(), String> {
        run(
            "Pyright",
            self.pyright_command()
                .args(["--project", "pyrightconfig.json", "--warnings"]),
        )
    }

    /// Runs a dprint operation with this checkout's config, plugins and cache.
    /// Check tool readiness first. The operation must be chosen by xtask, not untrusted input.
    pub(super) fn dprint(&self, operation: &str) -> Result<(), String> {
        run("dprint", &mut self.dprint_command(operation))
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
        run(
            component,
            Command::new("rustup").args(["component", "add", component]),
        )?;
    }

    let pyright_archive = tools.root.join("pyright.tgz");
    download_verified(
        &format!("https://registry.npmjs.org/pyright/-/pyright-{PYRIGHT_VERSION}.tgz"),
        &pyright_archive,
        PYRIGHT_SHA256,
    )?;
    fs::create_dir_all(tools.root.join("pyright")).map_err(|error| error.to_string())?;
    run(
        "extract Pyright",
        Command::new("tar")
            .arg("-xzf")
            .arg(&pyright_archive)
            .arg("-C")
            .arg(tools.root.join("pyright"))
            .arg("--strip-components=1"),
    )?;

    let dprint_archive = tools.root.join("dprint.zip");
    download_verified(
        &format!(
            "https://github.com/dprint/dprint/releases/download/{DPRINT_VERSION}/dprint-{target}.zip"
        ),
        &dprint_archive,
        host.dprint_sha256,
    )?;
    run(
        "extract dprint",
        Command::new("unzip")
            .args(["-o", "-q"])
            .arg(&dprint_archive)
            .arg("dprint")
            .arg("-d")
            .arg(tools.root.join("bin")),
    )?;
    fs::remove_file(dprint_archive).map_err(|error| error.to_string())?;

    setup_python(&tools, "tests/requirements-dev.txt")?;

    for (name, digest) in PLUGINS {
        download_verified(
            &format!("https://plugins.dprint.dev/{name}"),
            &tools.root.join("plugins").join(name),
            digest,
        )?;
    }

    tools.check_formatters()?;
    tools.check_pyright()?;
    tools.dprint("output-file-paths")
}

fn setup_python(tools: &Tools, requirements: &str) -> Result<(), String> {
    // Re-running venv can leave bin/python pointing at the old interpreter.
    if tools.python.is_symlink() || tools.python.exists() {
        run(
            "Python interpreter",
            Command::new("python3")
                .args([
                    "-IBc",
                    "import os, sys; sys.exit(not os.path.samefile(sys.executable, sys.argv[1]))",
                ])
                .arg(&tools.python),
        )
        .map_err(|error| {
            format!("{error}\nTo switch python3, move .dev-tools/python aside and rerun setup.")
        })?;
    }
    run(
        "Python environment",
        Command::new("python3")
            .args(["-Im", "venv"])
            .arg(tools.root.join("python")),
    )?;
    run(
        "Python test tools",
        Command::new(&tools.python).args([
            "-Im",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--only-binary=:all:",
            "--require-hashes",
            "--force-reinstall",
            "-r",
            requirements,
        ]),
    )
}

/// Installs optional Linux coverage tools without preparing ordinary formatter or lint tools.
/// Downloads checksum-pinned archives and adds LLVM tools to the checkout's compiler.
pub(super) fn setup_coverage() -> Result<(), String> {
    coverage_supported()?;
    let host = host_tools(env::consts::ARCH, env::consts::OS)?;
    let target = host.target;
    let tools = Tools::local();

    fs::create_dir_all(tools.root.join("bin")).map_err(|error| error.to_string())?;
    run(
        "llvm-tools-preview",
        Command::new("rustup").args(["component", "add", "llvm-tools-preview"]),
    )?;

    let llvm_cov_archive = tools.root.join("cargo-llvm-cov.tar.gz");
    download_verified(
        &format!(
            "https://github.com/taiki-e/cargo-llvm-cov/releases/download/v{LLVM_COV_VERSION}/cargo-llvm-cov-{target}.tar.gz"
        ),
        &llvm_cov_archive,
        host.llvm_cov_sha256,
    )?;
    run(
        "extract cargo-llvm-cov",
        Command::new("tar")
            .arg("-xzf")
            .arg(&llvm_cov_archive)
            .arg("-C")
            .arg(tools.root.join("bin"))
            .arg("cargo-llvm-cov"),
    )?;

    setup_python(&tools, "tests/requirements-coverage.txt")?;

    tools.check_coverage()
}

/// Builds the optional mutation tool with its published lockfile and the checkout's compiler.
/// Keeping this separate avoids compiling a manual-only tool in every ordinary CI setup.
/// Cargo verifies registry checksums. No shell or global executable installation is changed.
pub(super) fn setup_mutants() -> Result<(), String> {
    let tools = Tools::local();
    run(
        "install cargo-mutants",
        Command::new("cargo")
            .args(["install", "--locked", "--version", MUTANTS_VERSION, "--root"])
            .arg(&tools.root)
            .arg("cargo-mutants"),
    )?;

    tools.mutants().map(|_| ())
}

fn check_version(path: &Path, expected: &str) -> Result<(), String> {
    let observed = capture_stdout(Command::new(path).arg("--version"))
        .map_err(|error| format!("{error}\nRun cargo xtask setup."))?;
    if observed != expected {
        return Err(format!(
            "expected {expected}, found {observed}. Run cargo xtask setup."
        ));
    }
    Ok(())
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

fn coverage_supported() -> Result<(), String> {
    if env::consts::OS != "linux" {
        return Err("coverage currently requires Linux".into());
    }
    Ok(())
}

fn download_verified(url: &str, path: &Path, digest: &str) -> Result<(), String> {
    if path.is_file() && verify_checksum(path, digest).is_ok() {
        return Ok(());
    }

    run(
        &format!("download {}", terminal::path(path)),
        Command::new("curl")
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
            .arg(url),
    )?;

    if let Err(error) = verify_checksum(path, digest) {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "Cleanup is best effort and must not replace the checksum failure"
        )]
        let _ = fs::remove_file(path);
        return Err(error);
    }
    Ok(())
}

fn verify_checksum(path: &Path, digest: &str) -> Result<(), String> {
    let observed = fs::File::open(path).and_then(checksum).map_err(|error| {
        format!(
            "read {}: {error}. Run cargo xtask setup.",
            terminal::path(path)
        )
    })?;
    if observed != digest {
        return Err(format!(
            "{}: checksum mismatch. Run cargo xtask setup.",
            terminal::path(path)
        ));
    }
    Ok(())
}

fn checksum(mut reader: impl io::Read) -> io::Result<String> {
    let mut hasher = Sha256::new();
    io::copy(&mut reader, &mut hasher)?;
    Ok(format!("{:x}", hasher.finalize()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_tool_checksum_matches_the_sha256_test_vector() {
        assert_eq!(
            checksum(b"abc".as_slice()).unwrap(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn unit_tool_checksum_distinguishes_mismatch_from_read_failure() {
        let empty = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
        let mismatch = verify_checksum(Path::new("Cargo.toml"), empty).unwrap_err();
        assert_eq!(
            mismatch,
            "Cargo.toml: checksum mismatch. Run cargo xtask setup."
        );

        let error = verify_checksum(Path::new("."), empty).unwrap_err();
        assert!(error.starts_with("read .: "), "{error}");
    }

    #[test]
    fn unit_formatter_config_only_loads_document_plugins() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../dprint.json")).unwrap();
        assert!(config.get("exec").is_none());
        assert_eq!(
            config["plugins"],
            serde_json::json!([
                "./.dev-tools/plugins/markdown-0.22.0.wasm",
                "./.dev-tools/plugins/json-0.21.0.wasm",
                "./.dev-tools/plugins/toml-0.9.0.wasm",
            ])
        );
    }

    #[test]
    fn unit_formatter_config_covers_structured_json_fixtures() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../dprint.json")).unwrap();
        let includes = config["includes"].as_array().unwrap();
        for pattern in
            ["crates/kuna-server/src/fixtures/*.json", "crates/kuna-server/src/snapshots/*.json"]
        {
            assert!(includes.contains(&serde_json::json!(pattern)), "{pattern}");
        }
    }

    #[test]
    fn unit_python_check_uses_local_checker_and_strict_scope() {
        let config: serde_json::Value =
            serde_json::from_str(include_str!("../../pyrightconfig.json")).unwrap();
        assert_eq!(config["include"], serde_json::json!(["tests", "config"]));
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
    fn unit_rustup_probe_disables_auto_install() {
        assert_eq!(
            rustup_without_auto_install().get_envs().collect::<Vec<_>>(),
            vec![("RUSTUP_AUTO_INSTALL".as_ref(), Some("0".as_ref()))]
        );
    }

    #[test]
    fn unit_missing_tools_do_not_install() {
        let missing = env::temp_dir().join(format!("kuna-absent-tools-{}", std::process::id()));
        assert!(!missing.exists());
        let tools = Tools::at(&missing);
        for (error, path) in [
            (tools.check_formatters().unwrap_err(), "/bin/dprint:"),
            (tools.check_ruff().unwrap_err(), "/python/bin/ruff:"),
            (tools.test_python().unwrap_err(), "/python/bin/python:"),
        ] {
            assert_eq!(error.matches(path).count(), 1, "{error}");
            assert!(error.contains("cargo xtask setup"), "{error}");
        }
        assert!(tools.check_coverage().is_err());
        assert!(tools.mutants().is_err());
        assert!(!missing.exists());
    }

    #[test]
    fn unit_pins_cover_each_host() {
        let host_digests = HOST_TOOLS
            .iter()
            .flat_map(|host| [host.dprint_sha256, host.llvm_cov_sha256]);
        for digest in host_digests
            .chain(PLUGINS.map(|(_, digest)| digest))
            .chain([PYRIGHT_SHA256])
        {
            assert_eq!(digest.len(), 64);
            assert!(digest.bytes().all(|byte| byte.is_ascii_hexdigit()));
        }
    }
}
