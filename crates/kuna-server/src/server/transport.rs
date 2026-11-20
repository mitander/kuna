//! Local listener selection and owned byte-stream descriptors for the shared HTTP driver.
//!
//! Unix mode requires a service-owned runtime directory with no group write or other access.
//! Provision trusted ancestors and ACLs separately. Existing endpoints are never unlinked, including
//! after a crash. The operator must establish that the old process is retired before removing one.

use std::{
    fs, io,
    net::{Ipv4Addr, TcpListener, TcpStream},
    os::{
        fd::{AsFd, BorrowedFd, OwnedFd},
        unix::{
            fs::{MetadataExt, PermissionsExt},
            net::{UnixListener, UnixStream},
        },
    },
};

use crate::configuration::Endpoint;

/// One listener, never a simultaneous unauthenticated TCP fallback in Unix mode.
pub(super) enum Listener {
    /// Loopback listener for data connections.
    Tcp(TcpListener),
    /// Unix listener for data or operator connections.
    Unix(UnixListener),
}

impl Listener {
    /// Binds the selected endpoint without replacing any existing filesystem entry.
    /// Unix socket group ownership follows the provisioned runtime directory and must match it.
    /// Returns no sensitive paths in diagnostics. Group access is reserved for the trusted proxy.
    ///
    /// # Errors
    ///
    /// A failure after Unix bind can leave the newly created socket path behind. The module's
    /// retirement-before-removal rule still applies; Kuna does not unlink the path on error.
    pub(super) fn bind(endpoint: &Endpoint) -> io::Result<Self> {
        let listener = match endpoint {
            Endpoint::Loopback(port) => Self::Tcp(TcpListener::bind((Ipv4Addr::LOCALHOST, *port))?),
            Endpoint::Unix(path) => {
                let parent = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
                let metadata = fs::symlink_metadata(parent)?;
                if !metadata.is_dir()
                    || metadata.uid() != rustix::process::geteuid().as_raw()
                    || metadata.mode() & 0o027 != 0
                {
                    return Err(io::ErrorKind::PermissionDenied.into());
                }

                let listener = UnixListener::bind(path)?;
                let socket = fs::symlink_metadata(path)?;
                if socket.gid() != metadata.gid() {
                    // Never guess which account/group should be granted proxy access. A shared
                    // group needs matching process credentials or a setgid runtime directory.
                    return Err(io::ErrorKind::PermissionDenied.into());
                }
                fs::set_permissions(path, fs::Permissions::from_mode(0o660))?;
                Self::Unix(listener)
            }
        };
        match &listener {
            Self::Tcp(listener) => listener.set_nonblocking(true)?,
            Self::Unix(listener) => listener.set_nonblocking(true)?,
        }
        Ok(listener)
    }

    /// Accepts one nonblocking stream without retaining its peer address.
    pub(super) fn accept(&self) -> io::Result<Socket> {
        match self {
            Self::Tcp(listener) => {
                let (stream, _) = listener.accept()?;
                stream.set_nonblocking(true)?;
                Ok(stream.into())
            }
            Self::Unix(listener) => {
                let (stream, _) = listener.accept()?;
                stream.set_nonblocking(true)?;
                Ok(stream.into())
            }
        }
    }

    /// Startup transport label. Unix paths remain private.
    pub(super) fn label(&self) -> io::Result<String> {
        match self {
            Self::Tcp(listener) => Ok(listener.local_addr()?.to_string()),
            Self::Unix(_) => Ok("unix".to_owned()),
        }
    }
}

impl AsFd for Listener {
    fn as_fd(&self) -> BorrowedFd<'_> {
        match self {
            Self::Tcp(listener) => listener.as_fd(),
            Self::Unix(listener) => listener.as_fd(),
        }
    }
}

/// An owned stream descriptor. HTTP phases do not depend on TCP versus Unix addressing.
pub(super) struct Socket(OwnedFd);

impl Socket {
    /// Reads a prefix. The descriptor must already be nonblocking.
    pub(super) fn read(&self, buffer: &mut [u8]) -> io::Result<usize> {
        rustix::io::read(&self.0, buffer).map_err(Into::into)
    }

    /// Writes a prefix without renewing the request deadline.
    pub(super) fn write(&self, buffer: &[u8]) -> io::Result<usize> {
        rustix::io::write(&self.0, buffer).map_err(Into::into)
    }

    /// Observes EOF without consuming a pending body byte or settling any physical work.
    pub(super) fn peek(&self, buffer: &mut [u8]) -> io::Result<usize> {
        rustix::net::recv(&self.0, buffer, rustix::net::RecvFlags::PEEK)
            .map(|(read_bytes, _)| read_bytes)
            .map_err(Into::into)
    }
}

impl AsFd for Socket {
    fn as_fd(&self) -> BorrowedFd<'_> {
        self.0.as_fd()
    }
}

impl From<TcpStream> for Socket {
    fn from(stream: TcpStream) -> Self {
        Self(stream.into())
    }
}

impl From<UnixStream> for Socket {
    fn from(stream: UnixStream) -> Self {
        Self(stream.into())
    }
}
