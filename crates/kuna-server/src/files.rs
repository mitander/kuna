//! Owned local storage. Dropping a file closes it but neither unlinks nor publishes it.
//!
//! The caller must keep conflicting namespace operations apart until both the filesystem result
//! and its Core transition are applied. Files use the KUNA0001 envelope. There is no fsync policy
//! or promise to retain data after power loss. External writers to this directory are unsupported.

#[cfg(test)]
pub(super) mod faults;

use std::{
    ffi::CStr,
    fs::File,
    io::{self, Cursor, Seek, SeekFrom, Write},
    os::unix::fs::{FileExt, MetadataExt},
    path::Path,
};

use kuna_core::{Digest, ENVELOPE_BYTES, EntryId, Failure, Key, OBJECT_BYTES_MAX, Value};
use kuna_engine::{Engine, OpenResult, ReadFailure};
use rustix::fs::{self, AtFlags, Dir, FlockOperation, Mode, OFlags};
use rustix::io::Errno;
use sha2::{Digest as _, Sha256};

/// Fixed transfer-buffer capacity shared by serving and startup body verification.
pub(super) const TRANSFER_BYTES: usize = kuna_engine::TRANSFER_BYTES;

const MAGIC: &[u8; 8] = b"KUNA0001";
const BODY_LENGTH_OFFSET: usize = MAGIC.len();
const DIGEST_OFFSET: usize = BODY_LENGTH_OFFSET + size_of::<u64>();

#[expect(
    clippy::cast_possible_truncation,
    reason = "The constant assertion checks representability before casting"
)]
const ENVELOPE_BUFFER_BYTES: usize = {
    assert!(ENVELOPE_BYTES <= usize::MAX as u64);
    ENVELOPE_BYTES as usize
};

const KEY_NAME_BYTES: usize = 65;
const PRIVATE_NAME_BYTES_MAX: usize = 80;
const PRIVATE_NAME_PREFIX: &str = ".upload-";
const PROBE_NAME: &CStr = c"probe";

const MARKER: &CStr = c".kuna";

// Recovery counts the two dot records and the ownership marker against its scan limit.
const DIRECTORY_METADATA_RECORD_COUNT: usize = 3;

const READ_FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC)
    .union(OFlags::NONBLOCK);

/// A storage or recovery failure. Formatted errors leave out private paths.
#[derive(Clone, Copy, Debug)]
pub(super) enum Error {
    /// A filesystem operation failed.
    Io,
    /// The file does not match the expected envelope or contents.
    Corrupt,
    /// The directory does not satisfy the owned-store checks.
    DirectoryNotOwned,
    /// Recovery exceeded the directory record scan limit.
    RecoveryLimit,
    /// Core rejected a metadata operation.
    Core(Failure),
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Core(failure) => write!(output, "{failure}"),
            _ => write!(output, "{self:?}"),
        }
    }
}

impl std::error::Error for Error {}

impl From<io::Error> for Error {
    fn from(_: io::Error) -> Self {
        Self::Io
    }
}

impl From<rustix::io::Errno> for Error {
    fn from(_: rustix::io::Errno) -> Self {
        Self::Io
    }
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        Self::Core(failure)
    }
}

/// Declared body length and checksum from a structurally valid KUNA0001 file.
/// The body still needs to be checked against the checksum.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Envelope {
    /// Declared payload length, not including the envelope.
    pub(super) body_bytes: u64,
    /// Digest stored in the envelope, not independently verified.
    pub(super) digest: Digest,
}

/// Encodes an envelope without validating length or hashing the body. Publication supplies the
/// sealed length and digest. New private files use a placeholder body length of zero.
pub(super) fn encode_envelope(body_bytes: u64, digest: Digest) -> [u8; ENVELOPE_BUFFER_BYTES] {
    let mut bytes = [0; ENVELOPE_BUFFER_BYTES];
    bytes[..BODY_LENGTH_OFFSET].copy_from_slice(MAGIC);
    bytes[BODY_LENGTH_OFFSET..DIGEST_OFFSET].copy_from_slice(&body_bytes.to_le_bytes());
    bytes[DIGEST_OFFSET..].copy_from_slice(&digest);
    bytes
}

/// Writes the private file's placeholder envelope. The caller must already own the file and be
/// responsible for cleanup. A failed write can leave an empty or partly initialized file.
pub(super) fn write_initial_envelope(file: &mut File) -> Result<(), Error> {
    let bytes = encode_envelope(0, [0; 32]);

    #[cfg(test)]
    if let Some(prefix_bytes) = faults::take_initial_envelope_prefix() {
        file.write_all(&bytes[..prefix_bytes])?;
        return Err(Error::Io);
    }

    file.write_all(&bytes)?;
    Ok(())
}

/// Writes one private-body prefix on a job-owned descriptor. Returns the actual successful count.
/// The executor retries interruption and carries partial progress, failure and the descriptor back.
pub(super) fn write_private(file: &mut File, bytes: &[u8]) -> io::Result<usize> {
    #[cfg(test)]
    let bytes = if let Some(remaining) = faults::private_write_remaining() {
        if remaining == 0 {
            return Err(io::ErrorKind::StorageFull.into());
        }
        &bytes[..remaining.min(bytes.len())]
    } else {
        bytes
    };

    let written_bytes = file.write(bytes)?;
    #[cfg(test)]
    faults::private_write_completed(written_bytes);
    Ok(written_bytes)
}

/// Validates the envelope and regular-file length without moving the descriptor's cursor.
/// An incomplete envelope is corruption, not an I/O failure. This does not hash the body;
/// serving and recovery must verify its bytes independently.
pub(super) fn read_envelope(file: &File) -> Result<Envelope, Error> {
    #[cfg(test)]
    if faults::should_fail_envelope_read() {
        return Err(Error::Io);
    }

    let mut bytes = [0; ENVELOPE_BUFFER_BYTES];
    file.read_exact_at(&mut bytes, 0).map_err(|error| {
        if error.kind() == io::ErrorKind::UnexpectedEof {
            Error::Corrupt
        } else {
            Error::Io
        }
    })?;

    if &bytes[..BODY_LENGTH_OFFSET] != MAGIC {
        return Err(Error::Corrupt);
    }

    let mut length_bytes = [0; size_of::<u64>()];
    length_bytes.copy_from_slice(&bytes[BODY_LENGTH_OFFSET..DIGEST_OFFSET]);
    let body_bytes = u64::from_le_bytes(length_bytes);
    let metadata = file.metadata()?;
    if body_bytes > OBJECT_BYTES_MAX {
        return Err(Error::Corrupt);
    }
    let is_regular_file = metadata.is_file();
    let has_exact_length = metadata.len() == body_bytes + ENVELOPE_BYTES;
    if !is_regular_file || !has_exact_length {
        return Err(Error::Corrupt);
    }

    let mut digest = [0; 32];
    digest.copy_from_slice(&bytes[DIGEST_OFFSET..]);
    Ok(Envelope { body_bytes, digest })
}

/// Keeps the protected directory open and exclusively locked until dropped.
/// These methods don't serialize callers or apply Core transitions. The metadata owner does that.
pub(super) struct Files {
    root: File,
}

impl Files {
    /// Opens an existing directory without following a symlink at the final path component.
    /// Holds an exclusive lock until dropped. Creates a marker only after successfully enumerating
    /// the directory and finding it empty.
    pub(super) fn open(path: &Path) -> Result<Self, Error> {
        Self::open_checked(path, false)
    }

    /// Opens protected-mode storage. The directory must belong to the effective user and deny
    /// all group/other permissions. Checks the opened descriptor before locking or writing a marker.
    /// Ancestors and ACLs must also be provisioned so untrusted users cannot replace or access it.
    pub(super) fn open_private(path: &Path) -> Result<Self, Error> {
        Self::open_checked(path, true)
    }

    /// Creates a private file for an admitted entry and returns ownership of the open file.
    /// On failure, the caller still owns the reservation and cleanup, even if no file was created.
    /// Record file ownership before the first envelope write, which can fail.
    pub(super) fn create(&self, entry: EntryId) -> Result<File, Error> {
        let mut name = [0; PRIVATE_NAME_BYTES_MAX];
        let file = fs::openat(
            &self.root,
            private_name(entry.slot(), entry.generation(), &mut name)?,
            OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::RUSR | Mode::WUSR,
        )?;
        Ok(File::from(file))
    }

    /// Removes the private name. An already absent file also counts as success.
    /// On error, keep the Core charge and slot for retry. Success does not call `reaped`.
    /// Settle outstanding I/O and close all private descriptors before calling `reaped`.
    pub(super) fn remove_private(&self, entry: EntryId) -> Result<(), Error> {
        #[cfg(test)]
        if faults::should_fail_private_unlink() {
            return Err(Error::Io);
        }

        let mut name = [0; PRIVATE_NAME_BYTES_MAX];
        match fs::unlinkat(
            &self.root,
            private_name(entry.slot(), entry.generation(), &mut name)?,
            AtFlags::empty(),
        ) {
            Ok(()) | Err(rustix::io::Errno::NOENT) => Ok(()),
            Err(error) => Err(error.into()),
        }
    }

    /// Writes the final envelope, then atomically replaces the name. Supply this entry's private
    /// file and sealed value while holding the namespace boundary.
    /// Apply `Ok(true)` before another same-key namespace operation. Only `Ok(false)` permits
    /// garbage cleanup. An error leaves the destination unknown and requires process recovery.
    pub(super) fn try_publish(
        &self,
        file: &mut File,
        entry: EntryId,
        value: Value,
    ) -> Result<bool, Errno> {
        if Self::write_final_envelope(file, value).is_err() {
            return Ok(false);
        }
        let mut private = [0; PRIVATE_NAME_BYTES_MAX];
        let mut name = [0; KEY_NAME_BYTES];
        let Ok(source) = private_name(entry.slot(), entry.generation(), &mut private) else {
            return Ok(false);
        };
        let Ok(destination) = key_name(value.key(), &mut name) else {
            return Ok(false);
        };

        let rename = |name: &CStr| fs::renameat(&self.root, source, &self.root, name);
        #[cfg(test)]
        let result = faults::rename(destination, rename);
        #[cfg(not(test))]
        let result = rename(destination);

        // POSIX excludes EIO from the unaffected-destination guarantee. Don't infer a refusal
        // from an unrecognized filesystem-specific error either.
        match result {
            Ok(()) => Ok(true),
            Err(
                Errno::ACCESS
                | Errno::BUSY
                | Errno::EXIST
                | Errno::INVAL
                | Errno::ISDIR
                | Errno::LOOP
                | Errno::MLINK
                | Errno::NAMETOOLONG
                | Errno::NOENT
                | Errno::NOSPC
                | Errno::NOTDIR
                | Errno::NOTEMPTY
                | Errno::PERM
                | Errno::ROFS
                | Errno::XDEV
                | Errno::BADF
                | Errno::DQUOT,
            ) => Ok(false),
            Err(error) => Err(error),
        }
    }

    fn write_final_envelope(file: &mut File, value: Value) -> Result<(), Error> {
        file.seek(SeekFrom::Start(0))?;
        let envelope = encode_envelope(value.body_bytes(), value.digest());
        #[cfg(test)]
        if let Some(prefix_bytes) = faults::take_final_envelope_prefix() {
            file.write_all(&envelope[..prefix_bytes])?;
            return Err(Error::Io);
        }
        file.write_all(&envelope)?;
        Ok(())
    }

    /// Opens a regular value file without following symlinks. During serving, the caller holds a
    /// core pin and the namespace boundary until this result is applied, including failed opens.
    /// Startup recovery instead owns the directory exclusively, before metadata has been rebuilt.
    pub(super) fn open_read(&self, key: Key) -> Result<File, Error> {
        let mut name = [0; KEY_NAME_BYTES];
        let file = File::from(fs::openat(
            &self.root,
            key_name(key, &mut name)?,
            READ_FLAGS,
            Mode::empty(),
        )?);
        if !file.metadata()?.is_file() {
            return Err(Error::Corrupt);
        }
        Ok(file)
    }

    /// Opens a pinned value and validates its envelope against immutable metadata. Distinguishes
    /// unreadable envelopes from invalid bytes. Returns any opened descriptor even on envelope
    /// failure so the coordinator preserves error-response pins.
    pub(super) fn open_value(&self, value: Value) -> OpenResult<File> {
        let file = match self.open_read(value.key()) {
            Ok(file) => file,
            Err(_) => {
                return OpenResult::Failed { file: None, failure: ReadFailure::Io };
            }
        };

        let envelope = match read_envelope(&file) {
            Ok(envelope) => envelope,
            Err(error) => {
                let failure = match error {
                    Error::Corrupt => ReadFailure::Corrupt,
                    _ => ReadFailure::Io,
                };
                return OpenResult::Failed { file: Some(file), failure };
            }
        };
        if envelope.body_bytes != value.body_bytes() || envelope.digest != value.digest() {
            return OpenResult::Failed {
                file: Some(file),
                failure: ReadFailure::MetadataMismatch,
            };
        }
        OpenResult::Opened(file)
    }

    /// Unlinks a named value without changing metadata. Failure retains the charge.
    /// During service, Engine holds the key's fence until it applies a known unlink result,
    /// including failure.
    /// Startup recovery may discard recognized corrupt or excess files before metadata admission.
    pub(super) fn evict(&self, key: Key) -> Result<(), Error> {
        let mut name = [0; KEY_NAME_BYTES];
        fs::unlinkat(&self.root, key_name(key, &mut name)?, AtFlags::empty())?;
        Ok(())
    }

    /// Rebuilds metadata within the directory-record limit, starting with a fresh Engine.
    /// May discard private files and recognized corrupt or excess values. Unknown names,
    /// enumeration errors and I/O failures stop startup. Failure can leave partial metadata and
    /// completed cleanup. Discard that Engine before retrying. Never serve from a partial result.
    pub(super) fn recover(&self, engine: &mut Engine) -> Result<(), Error> {
        let config = engine.config();
        let records_max =
            config.entries_max * 2 + config.uploads_max + DIRECTORY_METADATA_RECORD_COUNT;
        let mut record_count = 0;
        let mut buffer = [0; TRANSFER_BYTES];

        for record in directory_records(&self.root)? {
            let record = record?;
            record_count += 1;
            if record_count > records_max {
                return Err(Error::RecoveryLimit);
            }

            let name = record.file_name();
            let name_bytes = name.to_bytes();
            if matches!(name_bytes, b"." | b"..") || name == MARKER {
                continue;
            }
            if private_name_parts(name_bytes).is_some() {
                fs::unlinkat(&self.root, name, AtFlags::empty())?;
                continue;
            }

            let key = if name == PROBE_NAME {
                Key::Probe
            } else {
                Key::object(name_bytes).ok_or(Error::DirectoryNotOwned)?
            };

            // Any open failure stops recovery, including Corrupt for a non-regular file.
            // Only verification can authorize eviction on the grounds of corruption.
            let file = self.open_read(key)?;
            let envelope = match verify_stored_value(&file, &mut buffer) {
                Ok(envelope) => envelope,
                Err(Error::Corrupt) => {
                    self.evict(key)?;
                    continue;
                }
                Err(error) => return Err(error),
            };

            match engine.recover_value(key, envelope.body_bytes, envelope.digest) {
                Ok(()) => {}
                Err(Failure::Capacity | Failure::MetadataFull) => {
                    self.evict(key)?;
                    continue;
                }
                Err(failure) => return Err(failure.into()),
            }
        }
        Ok(())
    }

    fn open_checked(path: &Path, require_private: bool) -> Result<Self, Error> {
        let root = File::from(fs::open(
            path,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )?);
        if require_private {
            let metadata = root.metadata()?;
            if metadata.uid() != rustix::process::geteuid().as_raw() || metadata.mode() & 0o077 != 0
            {
                return Err(Error::DirectoryNotOwned);
            }
        }
        fs::flock(&root, FlockOperation::NonBlockingLockExclusive)?;

        match fs::openat(&root, MARKER, READ_FLAGS, Mode::empty()) {
            Ok(marker) => {
                if !File::from(marker).metadata()?.is_file() {
                    return Err(Error::DirectoryNotOwned);
                }
            }
            Err(rustix::io::Errno::NOENT) => {
                for entry in directory_records(&root)? {
                    let entry = entry?;
                    if !matches!(entry.file_name().to_bytes(), b"." | b"..") {
                        return Err(Error::DirectoryNotOwned);
                    }
                }

                let marker = fs::openat(
                    &root,
                    MARKER,
                    OFlags::WRONLY
                        | OFlags::CREATE
                        | OFlags::EXCL
                        | OFlags::NOFOLLOW
                        | OFlags::CLOEXEC,
                    Mode::RUSR | Mode::WUSR,
                )?;
                drop(marker);
            }
            Err(error) => return Err(error.into()),
        }
        Ok(Self { root })
    }
}

fn key_name(key: Key, buffer: &mut [u8; KEY_NAME_BYTES]) -> Result<&CStr, Error> {
    match key {
        Key::Probe => Ok(PROBE_NAME),
        Key::Object(key) => {
            let key_bytes = key.bytes();
            buffer[..key_bytes.len()].copy_from_slice(&key_bytes);
            buffer[key_bytes.len()] = 0;
            CStr::from_bytes_with_nul(buffer).map_err(|_| Error::DirectoryNotOwned)
        }
    }
}

fn private_name(
    slot: usize,
    generation: u64,
    buffer: &mut [u8; PRIVATE_NAME_BYTES_MAX],
) -> Result<&CStr, Error> {
    let mut output = Cursor::new(&mut buffer[..]);
    write!(output, "{PRIVATE_NAME_PREFIX}{slot}-{generation}\0")?;
    let used_bytes = usize::try_from(output.position())
        .expect("successful private-name encoding stays within the supplied slice");
    CStr::from_bytes_with_nul(&buffer[..used_bytes]).map_err(|_| Error::Io)
}

// The prefix alone doesn't establish that this adapter owns a file. Recovery may delete only
// names this adapter can generate. Unknown names must survive a failed startup unchanged.
fn private_name_parts(name: &[u8]) -> Option<(u32, u64)> {
    let suffix = std::str::from_utf8(name.strip_prefix(PRIVATE_NAME_PREFIX.as_bytes())?).ok()?;
    let (slot, generation) = suffix.split_once('-')?;
    for number in [slot, generation] {
        if number.is_empty()
            || !number.bytes().all(|byte| byte.is_ascii_digit())
            || (number.len() > 1 && number.starts_with('0'))
        {
            return None;
        }
    }

    let slot = slot.parse::<u32>().ok()?;
    let generation = generation.parse::<u64>().ok()?;
    if generation == 0 {
        return None;
    }
    Some((slot, generation))
}

// After envelope and length validation, premature body EOF is an I/O failure. It stops
// recovery rather than turning the value into a miss.
fn verify_stored_value(file: &File, buffer: &mut [u8; TRANSFER_BYTES]) -> Result<Envelope, Error> {
    let envelope = read_envelope(file)?;
    let mut hasher = Sha256::new();
    let mut read_bytes = 0;

    while read_bytes < envelope.body_bytes {
        let remaining_bytes = envelope.body_bytes - read_bytes;
        let wanted_bytes = usize::try_from(remaining_bytes.min(TRANSFER_BYTES as u64))
            .expect("read length is bounded by the usize transfer-buffer capacity");
        let count_bytes = read_at(
            file,
            &mut buffer[..wanted_bytes],
            ENVELOPE_BYTES + read_bytes,
        )?;
        if count_bytes == 0 {
            return Err(Error::Io);
        }
        hasher.update(&buffer[..count_bytes]);
        read_bytes += count_bytes as u64;
    }

    let digest: Digest = hasher.finalize().into();
    if digest != envelope.digest {
        return Err(Error::Corrupt);
    }
    Ok(envelope)
}

fn directory_records(
    root: &File,
) -> Result<impl Iterator<Item = rustix::io::Result<fs::DirEntry>>, Error> {
    let mut records = Dir::read_from(root)?;
    Ok(std::iter::from_fn(move || {
        #[cfg(test)]
        if faults::should_fail_enumeration() {
            return Some(Err(rustix::io::Errno::IO));
        }

        records.next()
    }))
}

/// Performs one positional read, retrying interruption without moving the descriptor's cursor.
/// Short reads and EOF are normal results. The caller checks whether enough body bytes were read.
pub(super) fn read_at(file: &File, buffer: &mut [u8], offset_bytes: u64) -> io::Result<usize> {
    loop {
        match file.read_at(buffer, offset_bytes) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            result => return result,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_envelope_preserves_literal_storage_format() {
        let mut expected = [7; 48];
        expected[..8].copy_from_slice(b"KUNA0001");
        expected[8..16].copy_from_slice(&[0x08, 0x07, 0x06, 0x05, 0x04, 0x03, 0x02, 0x01]);
        assert_eq!(encode_envelope(0x0102030405060708, [7; 32]), expected);
    }

    #[test]
    fn unit_private_names_round_trip_canonical_bounds_and_reject_aliases() {
        let mut name = [0; 80];
        for slot in [0, 1, u32::MAX] {
            for generation in [1, 2, u64::MAX] {
                let encoded = private_name(slot as usize, generation, &mut name).unwrap();
                assert_eq!(
                    private_name_parts(encoded.to_bytes()),
                    Some((slot, generation))
                );
            }
        }
        assert_eq!(
            private_name(u32::MAX as usize, u64::MAX, &mut name)
                .unwrap()
                .to_bytes(),
            b".upload-4294967295-18446744073709551615"
        );
        assert_eq!(private_name_parts(b".upload-0-1"), Some((0, 1)));
        assert_eq!(
            private_name_parts(b".upload-4294967295-18446744073709551615"),
            Some((u32::MAX, u64::MAX))
        );

        for unknown in [
            ".upload-notes",
            ".upload-",
            ".upload-1-0",
            ".upload-01-1",
            ".upload-1-01",
            ".upload--1-1",
            ".upload-1-1-extra",
            ".upload-4294967296-1",
            ".upload-1-18446744073709551616",
        ] {
            assert_eq!(private_name_parts(unknown.as_bytes()), None, "{unknown}");
        }

        let mut key = [0; 65];
        assert_eq!(key_name(Key::Probe, &mut key).unwrap(), c"probe");
    }
}
