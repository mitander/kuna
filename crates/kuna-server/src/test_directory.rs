//! Disposable roots for native tests. Drop the directory after its users retire.

use std::{
    fs, io,
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
};

use tempfile::{Builder, TempDir};

/// The fixture path and, only in the creating process, its cleanup guard.
pub(crate) struct TestDirectory(pub(crate) PathBuf, Option<TempDir>);

impl TestDirectory {
    /// Creates a private directory with a short name for Unix socket paths.
    pub(crate) fn new() -> Self {
        Self::create_in(&std::env::temp_dir(), 6).unwrap()
    }

    fn create_in(parent: &Path, random_bytes: usize) -> io::Result<Self> {
        let root = Builder::new()
            .prefix("kuna-")
            .rand_bytes(random_bytes)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(parent)?;
        Ok(Self(root.path().to_owned(), Some(root)))
    }

    /// Uses an existing child-process store without taking cleanup away from the parent.
    pub(crate) fn parent_owned(path: PathBuf) -> Self {
        Self(path, None)
    }
}

impl Drop for TestDirectory {
    fn drop(&mut self) {
        // During unwinding leave best-effort cleanup to TempDir instead of risking a second panic.
        if !std::thread::panicking()
            && let Some(root) = self.1.take()
        {
            root.close().unwrap();
        }
    }
}

#[test]
#[ignore = "real filesystem: cargo xtask native"]
fn native_directory_collision_preserves_existing_files() {
    let scratch = TestDirectory::new();
    assert_eq!(
        fs::metadata(&scratch.0).unwrap().permissions().mode() & 0o777,
        0o700
    );
    let existing = scratch.0.join("kuna-");
    fs::create_dir(&existing).unwrap();
    let sentinel = existing.join("sentinel");
    fs::write(&sentinel, b"original").unwrap();

    // No random suffix: force the same candidate inside our own root.
    let collision = TestDirectory::create_in(&scratch.0, 0);
    assert!(matches!(collision, Err(error) if error.kind() == io::ErrorKind::AlreadyExists));
    assert_eq!(fs::read(sentinel).unwrap(), b"original");
}
