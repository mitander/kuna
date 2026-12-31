//! Server startup arguments and the Core-pool allocation ceiling.
//!
//! Arguments are checked without side effects, before allocating pools, recovering storage or
//! opening a listener. The pool ceiling covers Core records, not total process or device memory.

use std::{fmt, path::PathBuf};

use kuna_core::{Config, Failure};

const DISK_BYTES_DEFAULT: u64 = 1024 * 1024 * 1024;
const CORE_POOL_BYTES_DEFAULT: usize = 64 * 1024 * 1024;

/// Startup operands and options, shared by help and invalid-invocation diagnostics.
pub(super) const ARGUMENTS: &str = "STORAGE_DIRECTORY (PORT | --unix-socket DATA_PATH) [DISK_BYTES_MAX | --disk-bytes-max N] [--entries-max N] [--core-pool-bytes-max N] [--operator-socket OPERATOR_PATH]";

/// Exactly one transport. Unix-socket mode never creates a TCP listener.
#[derive(Debug, Eq, PartialEq)]
pub(super) enum Endpoint {
    /// TCP port on the loopback interface.
    Loopback(u16),
    /// Absolute path for the Unix listener.
    Unix(PathBuf),
}

/// Validated startup settings. Core capacities fit the platform and the chosen pool budget.
/// Defaults are 256 entries, 16 uploads, 16 readers and a 1 GiB logical storage budget.
#[derive(Debug)]
pub(super) struct ServerConfig {
    /// Local directory to open as the owned cache store.
    pub(super) storage_directory: PathBuf,
    /// Transport selected for data requests.
    pub(super) endpoint: Endpoint,
    /// Separate Unix inspection endpoint, if enabled.
    pub(super) operator_socket: Option<PathBuf>,
    /// Validated Core limits before pool allocation.
    pub(super) core: Config,
    /// Calculated storage for Core records at these limits.
    pub(super) core_pool_bytes: usize,
    /// Startup allocation ceiling for Core records, not total process memory.
    pub(super) core_pool_bytes_max: usize,
}

impl fmt::Display for ServerConfig {
    fn fmt(&self, output: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            output,
            "entries_max={} disk_bytes_max={} core_pool_bytes={} core_pool_bytes_max={}",
            self.core.entries_max,
            self.core.disk_bytes_max,
            self.core_pool_bytes,
            self.core_pool_bytes_max,
        )
    }
}

/// Argument errors reported as static messages or the required and allowed pool sizes.
/// Diagnostics never include storage paths or unvalidated argument text.
#[derive(Debug, Eq, PartialEq)]
pub(super) enum Error {
    /// Argument list does not match the startup syntax.
    Usage,
    /// An option was supplied without its value.
    MissingValue,
    /// An option is unknown, duplicated, or conflicts with the chosen syntax.
    InvalidOption,
    /// TCP port could not be parsed or is not allowed.
    InvalidPort,
    /// Unix socket path is not accepted.
    InvalidSocketPath,
    /// The logical disk budget could not be parsed as a `u64`.
    InvalidDiskBytes,
    /// The entry limit could not be parsed as a `usize`.
    InvalidEntries,
    /// The Core pool byte limit was zero or could not be parsed as a `usize`.
    InvalidPoolBytes,
    /// Core rejected the requested configuration.
    Core(Failure),
    /// Required Core pool bytes exceed the configured ceiling.
    PoolBudgetExceeded {
        required_bytes: usize,
        max_bytes: usize,
    },
}

/// Parses startup arguments without I/O or pool allocation. Requires a directory and either a
/// loopback port or `--unix-socket ABSOLUTE_PATH`, with optional byte and entry limits.
/// Accepts the legacy third positional byte limit, but not alongside the named byte option.
/// `--operator-socket` requires Unix data mode and a distinct absolute socket path.
/// Repeated options and limits exceeding the Core-pool budget are errors.
pub(super) fn parse(arguments: &[String]) -> Result<ServerConfig, Error> {
    if arguments.len() < 2 {
        return Err(Error::Usage);
    }
    let (endpoint, options_start) = if arguments[1] == "--unix-socket" {
        let path = PathBuf::from(arguments.get(2).ok_or(Error::MissingValue)?);
        if !path.is_absolute() || path.file_name().is_none() {
            return Err(Error::InvalidSocketPath);
        }
        (Endpoint::Unix(path), 3)
    } else {
        let port = arguments[1]
            .parse::<u16>()
            .map_err(|_| Error::InvalidPort)?;
        (Endpoint::Loopback(port), 2)
    };

    let mut remaining = arguments[options_start..].iter().peekable();
    let mut disk_bytes_max = None;
    if remaining
        .peek()
        .is_some_and(|value| !value.starts_with("--"))
    {
        disk_bytes_max = Some(
            remaining
                .next()
                .ok_or(Error::Usage)?
                .parse::<u64>()
                .map_err(|_| Error::InvalidDiskBytes)?,
        );
    }

    let mut entries_max = None;
    let mut core_pool_bytes_max = None;
    let mut operator_socket = None;
    while let Some(flag) = remaining.next() {
        let value = remaining.next().ok_or(Error::MissingValue)?;
        match flag.as_str() {
            "--disk-bytes-max" if disk_bytes_max.is_none() => {
                disk_bytes_max = Some(value.parse::<u64>().map_err(|_| Error::InvalidDiskBytes)?);
            }
            "--entries-max" if entries_max.is_none() => {
                entries_max = Some(value.parse::<usize>().map_err(|_| Error::InvalidEntries)?);
            }
            "--core-pool-bytes-max" if core_pool_bytes_max.is_none() => {
                core_pool_bytes_max = Some(
                    value
                        .parse::<usize>()
                        .map_err(|_| Error::InvalidPoolBytes)?,
                );
            }
            "--operator-socket" if operator_socket.is_none() => {
                let path = PathBuf::from(value);
                if !path.is_absolute() || path.file_name().is_none() {
                    return Err(Error::InvalidSocketPath);
                }
                operator_socket = Some(path);
            }
            _ => return Err(Error::InvalidOption),
        }
    }

    if let Some(path) = &operator_socket
        && !matches!(&endpoint, Endpoint::Unix(data) if data != path)
    {
        return Err(Error::InvalidOption);
    }

    let mut core = Config::standard(disk_bytes_max.unwrap_or(DISK_BYTES_DEFAULT));
    if let Some(entries_max) = entries_max {
        core.entries_max = entries_max;
    }
    let core_pool_bytes = core.pool_bytes().map_err(Error::Core)?;
    let core_pool_bytes_max = core_pool_bytes_max.unwrap_or(CORE_POOL_BYTES_DEFAULT);
    if core_pool_bytes_max == 0 {
        return Err(Error::InvalidPoolBytes);
    }
    if core_pool_bytes > core_pool_bytes_max {
        return Err(Error::PoolBudgetExceeded {
            required_bytes: core_pool_bytes,
            max_bytes: core_pool_bytes_max,
        });
    }

    Ok(ServerConfig {
        storage_directory: PathBuf::from(&arguments[0]),
        endpoint,
        operator_socket,
        core,
        core_pool_bytes,
        core_pool_bytes_max,
    })
}

impl fmt::Display for Error {
    fn fmt(&self, output: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Usage => write!(output, "expected {ARGUMENTS}"),
            Self::MissingValue => output.write_str("missing server option value"),
            Self::InvalidOption => output.write_str("unknown or repeated server option"),
            Self::InvalidPort => output.write_str("PORT must be an unsigned 16-bit integer"),
            Self::InvalidSocketPath => output.write_str("Unix socket path must be absolute"),
            Self::InvalidDiskBytes => {
                output.write_str("disk bytes must be an unsigned 64-bit integer")
            }
            Self::InvalidEntries => {
                output.write_str("entries must be a platform-sized unsigned integer")
            }
            Self::InvalidPoolBytes => {
                output.write_str("Core pool byte budget must be a positive platform-sized integer")
            }
            Self::Core(failure) => write!(output, "invalid Core configuration: {failure}"),
            Self::PoolBudgetExceeded { required_bytes, max_bytes } => write!(
                output,
                "Core pools require {required_bytes} bytes, exceeding --core-pool-bytes-max {max_bytes}"
            ),
        }
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests {
    use super::*;

    fn arguments(values: &[&str]) -> Vec<String> {
        values.iter().map(|value| (*value).to_owned()).collect()
    }

    #[test]
    fn unit_startup_limits_preserve_defaults_legacy_and_named_forms() {
        let default = parse(&arguments(&["cache", "0"])).unwrap();
        assert_eq!(default.storage_directory, PathBuf::from("cache"));
        assert_eq!(default.endpoint, Endpoint::Loopback(0));
        assert_eq!(
            (
                default.core.entries_max,
                default.core.uploads_max,
                default.core.readers_max,
                default.core.disk_bytes_max
            ),
            (256, 16, 16, 1_073_741_824)
        );
        assert_eq!(default.core_pool_bytes_max, 67_108_864);

        for values in [
            vec!["cache", "8080", "4096", "--entries-max", "32"],
            vec!["cache", "8080", "--entries-max", "32", "--disk-bytes-max", "4096"],
            vec!["cache", "8080", "--disk-bytes-max", "4096", "--entries-max", "32"],
        ] {
            let startup = parse(&arguments(&values)).unwrap();
            assert_eq!(
                (
                    startup.core.entries_max,
                    startup.core.disk_bytes_max,
                    startup.endpoint
                ),
                (32, 4096, Endpoint::Loopback(8080))
            );
        }
        let minimum = parse(&arguments(&["cache", "1", "48", "--entries-max", "1"])).unwrap();
        assert_eq!(
            (minimum.core.entries_max, minimum.core.disk_bytes_max),
            (1, 48)
        );
    }

    #[test]
    fn unit_unix_startup_selects_one_absolute_endpoint_without_tcp_fallback() {
        let startup = parse(&arguments(&[
            "cache",
            "--unix-socket",
            "/run/kuna/http.sock",
            "--disk-bytes-max",
            "4096",
        ]))
        .unwrap();
        assert_eq!(
            startup.endpoint,
            Endpoint::Unix(PathBuf::from("/run/kuna/http.sock"))
        );
        assert_eq!(startup.core.disk_bytes_max, 4096);
        for values in [
            vec!["cache", "--unix-socket"],
            vec!["cache", "--unix-socket", "relative.sock"],
            vec!["cache", "--unix-socket", "/"],
            vec!["cache", "8080", "--unix-socket", "/run/kuna/http.sock"],
            vec!["cache", "--unix-socket", "/run/kuna/http.sock", "8080", "9090"],
        ] {
            assert!(parse(&arguments(&values)).is_err(), "{values:?}");
        }
    }

    #[test]
    fn unit_operator_requires_distinct_absolute_unix_endpoint_without_tcp_fallback() {
        let startup = parse(&arguments(&[
            "cache",
            "--unix-socket",
            "/run/kuna/data.sock",
            "--operator-socket",
            "/run/kuna/operator.sock",
        ]))
        .unwrap();
        assert_eq!(
            startup.operator_socket,
            Some(PathBuf::from("/run/kuna/operator.sock"))
        );
        for values in [
            vec!["cache", "8080", "--operator-socket", "/run/kuna/operator.sock"],
            vec![
                "cache",
                "--unix-socket",
                "/run/kuna/data.sock",
                "--operator-socket",
                "relative.sock",
            ],
            vec![
                "cache",
                "--unix-socket",
                "/run/kuna/data.sock",
                "--operator-socket",
                "/run/kuna/data.sock",
            ],
            vec!["cache", "--unix-socket", "/run/kuna/data.sock", "--operator-socket", "/"],
            vec![
                "cache",
                "--unix-socket",
                "/run/kuna/data.sock",
                "--operator-socket",
                "/run/kuna/operator.sock",
                "--operator-socket",
                "/run/kuna/another.sock",
            ],
        ] {
            assert!(parse(&arguments(&values)).is_err(), "{values:?}");
        }
    }

    #[test]
    fn unit_startup_rejects_invalid_ambiguous_and_excessive_limits_before_allocation() {
        for values in [
            vec![],
            vec!["cache"],
            vec!["cache", "65536"],
            vec!["cache", "8080", "--entries-max"],
            vec!["cache", "8080", "--unknown", "1"],
            vec!["cache", "8080", "4096", "--disk-bytes-max", "8192"],
            vec!["cache", "8080", "--core-pool-bytes-max", "1", "--core-pool-bytes-max", "2"],
            vec!["cache", "8080", "--entries-max", "-1"],
            vec!["cache", "8080", "--disk-bytes-max", "18446744073709551616"],
        ] {
            assert!(parse(&arguments(&values)).is_err(), "accepted {values:?}");
        }

        for (options, expected, diagnostic) in [
            (
                vec!["--entries-max", "0"],
                Error::Core(Failure::InvalidConfig),
                "InvalidConfig",
            ),
            (
                vec!["--entries-max", "4294967296"],
                Error::Core(Failure::InvalidConfig),
                "InvalidConfig",
            ),
            (
                vec!["--disk-bytes-max", "47"],
                Error::Core(Failure::InvalidConfig),
                "InvalidConfig",
            ),
            (
                vec!["--core-pool-bytes-max", "0"],
                Error::InvalidPoolBytes,
                "positive",
            ),
            (
                vec!["--entries-max", "4", "--entries-max", "8"],
                Error::InvalidOption,
                "repeated",
            ),
        ] {
            let mut values = arguments(&["cache", "8080"]);
            values.extend(arguments(&options));
            let error = parse(&values).unwrap_err();
            assert_eq!(error, expected, "{options:?}");
            assert!(
                error.to_string().contains(diagnostic),
                "{options:?}: {error}"
            );
        }

        for (option, value, ceiling) in
            [("--entries-max", "4294967295", 67_108_864), ("--core-pool-bytes-max", "1", 1)]
        {
            let error = parse(&arguments(&["cache", "8080", option, value])).unwrap_err();
            assert!(
                matches!(error, Error::PoolBudgetExceeded { required_bytes, max_bytes }
                if max_bytes == ceiling && required_bytes > max_bytes),
                "{option} {value}: {error}"
            );
            assert!(
                error.to_string().contains("Core pools require"),
                "{option} {value}: {error}"
            );
        }

        let startup = parse(&arguments(&["cache", "8080", "--entries-max", "512"])).unwrap();
        let exact_bytes = startup.core_pool_bytes.to_string();
        let mut values = arguments(&[
            "cache",
            "8080",
            "--entries-max",
            "512",
            "--core-pool-bytes-max",
            &exact_bytes,
        ]);
        assert_eq!(
            parse(&values).unwrap().core_pool_bytes_max,
            startup.core_pool_bytes
        );

        *values.last_mut().unwrap() = (startup.core_pool_bytes - 1).to_string();
        assert_eq!(
            parse(&values).unwrap_err(),
            Error::PoolBudgetExceeded {
                required_bytes: startup.core_pool_bytes,
                max_bytes: startup.core_pool_bytes - 1
            }
        );
    }
}
