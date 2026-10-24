//! Server startup arguments and the Core-pool allocation ceiling.
//!
//! Arguments are checked without side effects, before allocating pools, recovering storage or
//! opening a listener. The pool ceiling covers Core records, not total process or device memory.

use std::{fmt, path::PathBuf};

use kuna_core::{Config, Failure};

const DISK_BYTES_DEFAULT: u64 = 1024 * 1024 * 1024;
const CORE_POOL_BYTES_DEFAULT: usize = 64 * 1024 * 1024;
const USAGE: &str = "expected STORAGE_DIRECTORY PORT [DISK_BYTES_MAX] [--disk-bytes-max N] [--entries-max N] [--core-pool-bytes-max N]";

/// Validated startup settings. Core capacities fit the platform and the chosen pool budget.
/// Defaults are 256 entries, 16 uploads, 16 readers and a 1 GiB logical storage budget.
#[derive(Debug)]
pub(super) struct ServerConfig {
    pub(super) storage_directory: PathBuf,
    pub(super) port: u16,
    pub(super) core: Config,
    pub(super) core_pool_bytes: usize,
    pub(super) core_pool_bytes_max: usize,
}

/// Argument errors reported as static messages or the required and allowed pool sizes.
/// Diagnostics never include storage paths or unvalidated argument text.
#[derive(Debug, Eq, PartialEq)]
pub(super) enum Error {
    Usage,
    MissingValue,
    InvalidOption,
    InvalidPort,
    InvalidDiskBytes,
    InvalidEntries,
    InvalidPoolBytes,
    Core(Failure),
    PoolBudgetExceeded {
        required_bytes: usize,
        max_bytes: usize,
    },
}

impl fmt::Display for Error {
    fn fmt(&self, output: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Usage => output.write_str(USAGE),
            Self::MissingValue => output.write_str("missing server option value"),
            Self::InvalidOption => output.write_str("unknown or repeated server option"),
            Self::InvalidPort => output.write_str("PORT must be an unsigned 16-bit integer"),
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
            Self::PoolBudgetExceeded {
                required_bytes,
                max_bytes,
            } => write!(
                output,
                "Core pools require {required_bytes} bytes, exceeding --core-pool-bytes-max {max_bytes}"
            ),
        }
    }
}

impl std::error::Error for Error {}

/// Parses required directory/port and optional decimal byte/entry limits, without I/O or pool allocation.
/// The legacy third positional byte limit remains accepted. Supplying it together with the named
/// byte option, repeating an option, or exceeding the Core-pool budget is an error.
pub(super) fn parse(arguments: &[String]) -> Result<ServerConfig, Error> {
    if arguments.len() < 2 {
        return Err(Error::Usage);
    }
    let port = arguments[1]
        .parse::<u16>()
        .map_err(|_| Error::InvalidPort)?;
    let mut remaining = arguments[2..].iter().peekable();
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
            _ => return Err(Error::InvalidOption),
        }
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
        port,
        core,
        core_pool_bytes,
        core_pool_bytes_max,
    })
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    fn arguments(values: &[&str]) -> Vec<String> {
        values.iter().map(|value| (*value).to_owned()).collect()
    }

    #[test]
    fn unit_startup_limits_preserve_defaults_legacy_and_named_forms() {
        let default = parse(&arguments(&["cache", "0"])).unwrap();
        assert_eq!(default.storage_directory, PathBuf::from("cache"));
        assert_eq!(default.port, 0);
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
            vec![
                "cache",
                "8080",
                "--entries-max",
                "32",
                "--disk-bytes-max",
                "4096",
            ],
            vec![
                "cache",
                "8080",
                "--disk-bytes-max",
                "4096",
                "--entries-max",
                "32",
            ],
        ] {
            let startup = parse(&arguments(&values)).unwrap();
            assert_eq!(
                (
                    startup.core.entries_max,
                    startup.core.disk_bytes_max,
                    startup.port
                ),
                (32, 4096, 8080)
            );
        }
        let minimum = parse(&arguments(&["cache", "1", "48", "--entries-max", "1"])).unwrap();
        assert_eq!(
            (minimum.core.entries_max, minimum.core.disk_bytes_max),
            (1, 48)
        );
    }

    #[test]
    fn unit_startup_rejects_invalid_ambiguous_and_excessive_limits_before_allocation() {
        for values in [
            vec![],
            vec!["cache"],
            vec!["cache", "65536"],
            vec!["cache", "8080", "--entries-max"],
            vec!["cache", "8080", "--unknown", "1"],
            vec!["cache", "8080", "--entries-max", "1", "--entries-max", "2"],
            vec!["cache", "8080", "4096", "--disk-bytes-max", "8192"],
            vec![
                "cache",
                "8080",
                "--core-pool-bytes-max",
                "1",
                "--core-pool-bytes-max",
                "2",
            ],
            vec!["cache", "8080", "--entries-max", "0"],
            vec!["cache", "8080", "--entries-max", "-1"],
            vec!["cache", "8080", "--entries-max", "4294967296"],
            vec!["cache", "8080", "--disk-bytes-max", "47"],
            vec!["cache", "8080", "--disk-bytes-max", "18446744073709551616"],
            vec!["cache", "8080", "--core-pool-bytes-max", "0"],
            vec!["cache", "8080", "--core-pool-bytes-max", "1"],
            vec!["cache", "8080", "--entries-max", "4294967295"],
        ] {
            assert!(parse(&arguments(&values)).is_err(), "accepted {values:?}");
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
