//! Owned local-directory adapter. File RAII closes descriptors, but does not prove unlink or publish.
//!
//! The caller owns the namespace boundary through the filesystem result and its core transition.
//! Files use the KUNA0001 envelope. There is no fsync or power-loss persistence promise.
//! External writers to the protected directory are unsupported.

#[cfg(test)]
pub(super) mod faults;

use std::{
    ffi::CStr,
    fs::File,
    io::{self, Cursor, Seek, SeekFrom, Write},
    os::unix::fs::FileExt,
    path::Path,
};

use kuna_core::{Core, Digest, ENVELOPE_BYTES, EntryId, Failure, Key, OBJECT_BYTES_MAX, Value};
use rustix::fs::{self, AtFlags, Dir, FlockOperation, Mode, OFlags};
use sha2::{Digest as _, Sha256};

/// Fixed transfer-buffer capacity shared by serving and startup body verification.
pub(super) const TRANSFER_BYTES: usize = 64 * 1024;

const MAGIC: &[u8; 8] = b"KUNA0001";
const BODY_LENGTH_OFFSET: usize = MAGIC.len();
const DIGEST_OFFSET: usize = BODY_LENGTH_OFFSET + size_of::<u64>();
const KEY_NAME_BYTES: usize = 65;
const PRIVATE_NAME_BYTES_MAX: usize = 80;
const PRIVATE_NAME_PREFIX: &str = ".upload-";
const PROBE_NAME: &CStr = c"probe";
const MARKER: &CStr = c".kuna";
const DIRECTORY_METADATA_RECORD_COUNT: usize = 3;

const READ_FLAGS: OFlags = OFlags::RDONLY
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC)
    .union(OFlags::NONBLOCK);

/// Local storage or recovery failure, redacted so formatted errors cannot expose private paths.
#[derive(Clone, Copy, Debug)]
pub(super) enum Error {
    Io,
    Corrupt,
    DirectoryNotOwned,
    RecoveryLimit,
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
/// Reading this record does not establish that the body matches its checksum.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Envelope {
    pub(super) body_bytes: u64,
    pub(super) digest: Digest,
}

/// Encodes the storage envelope without validating body length or hashing payload bytes.
/// Publication supplies sealed value facts. Private initialization uses a zero-length placeholder.
pub(super) fn encode_envelope(body_bytes: u64, digest: Digest) -> [u8; ENVELOPE_BYTES as usize] {
    let mut bytes = [0; ENVELOPE_BYTES as usize];
    bytes[..BODY_LENGTH_OFFSET].copy_from_slice(MAGIC);
    bytes[BODY_LENGTH_OFFSET..DIGEST_OFFSET].copy_from_slice(&body_bytes.to_le_bytes());
    bytes[DIGEST_OFFSET..].copy_from_slice(&digest);
    bytes
}

/// Writes only the private placeholder envelope. The caller must already own the file and its
/// cleanup obligation because a failed write can leave an empty or partially initialized inode.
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

/// Validates the envelope and regular-file length without moving the descriptor's cursor.
/// This does not hash the body. Serving and recovery must verify its bytes independently.
pub(super) fn read_envelope(file: &File) -> Result<Envelope, Error> {
    let mut bytes = [0; ENVELOPE_BYTES as usize];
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
    let used_bytes = output.position() as usize;
    CStr::from_bytes_with_nul(&buffer[..used_bytes]).map_err(|_| Error::Io)
}

// A reserved prefix alone does not establish ownership. Only names this adapter can generate
// authorize recovery deletion. Unknown names must survive a failed startup unchanged.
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

/// Owns a protected directory descriptor and its exclusive process lock until drop.
/// Methods do not serialize callers or apply core outcomes. The metadata owner supplies that ordering.
pub(super) struct Files {
    root: File,
}

impl Files {
    /// Opens only an existing directory, without following its final symlink. Holds an exclusive
    /// lock until drop. A new marker may be created only after a successful empty enumeration.
    pub(super) fn open(path: &Path) -> Result<Self, Error> {
        let root = File::from(fs::open(
            path,
            OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::empty(),
        )?);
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

    /// Creates the private pathname for a currently admitted entry and returns its owned descriptor.
    /// The caller retains the reservation and cleanup obligation on failure, even if no pathname
    /// was created. Record descriptor ownership before the first envelope write can fail.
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

    /// Treats successful unlink or confirmed absence as completed physical cleanup.
    /// On error, the caller must retain the core charge and slot for retry. Success does not apply
    /// `reaped`: first settle outstanding I/O and close all private descriptors.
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

    /// Writes the final envelope, then atomically replaces the name. The caller must supply the
    /// private file and sealed value for this entry, while holding the namespace boundary.
    /// A failed result must settle as garbage. Successful return must be applied to metadata before
    /// another namespace operation. These immutable inputs do not retain an entry or authorize reuse.
    pub(super) fn publish(
        &self,
        file: &mut File,
        entry: EntryId,
        value: Value,
    ) -> Result<(), Error> {
        file.seek(SeekFrom::Start(0))?;
        file.write_all(&encode_envelope(value.body_bytes(), value.digest()))?;

        let mut private = [0; PRIVATE_NAME_BYTES_MAX];
        let mut name = [0; KEY_NAME_BYTES];
        fs::renameat(
            &self.root,
            private_name(entry.slot(), entry.generation(), &mut private)?,
            &self.root,
            key_name(value.key(), &mut name)?,
        )?;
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

    /// Unlinks a named value without changing metadata. During serving, hold the namespace boundary
    /// through selection, unlink and successful `evicted` application. Failed unlink retains the charge.
    /// Startup recovery can discard recognized corrupt or excess files before metadata admission.
    pub(super) fn evict(&self, key: Key) -> Result<(), Error> {
        let mut name = [0; KEY_NAME_BYTES];
        fs::unlinkat(&self.root, key_name(key, &mut name)?, AtFlags::empty())?;
        Ok(())
    }

    /// Bounded restart. Enumeration and I/O errors stop startup, not masquerade as an empty store.
    /// Private files and recognized corrupt/excess values may be discarded. Unknown names stop it.
    /// Start with fresh metadata. Failure can leave partial metadata and completed cleanup, so discard
    /// that core before retrying recovery. Startup must not begin serving on a partial result.
    pub(super) fn recover(&self, core: &mut Core) -> Result<(), Error> {
        let config = core.config();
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

            let file = self.open_read(key)?;
            let envelope = match verify_stored_value(&file, &mut buffer) {
                Ok(envelope) => envelope,
                Err(Error::Corrupt) => {
                    self.evict(key)?;
                    continue;
                }
                Err(error) => return Err(error),
            };

            let upload = match core.begin_upload(key, envelope.body_bytes) {
                Ok(upload) => upload,
                Err(Failure::Capacity | Failure::MetadataFull) => {
                    self.evict(key)?;
                    continue;
                }
                Err(failure) => return Err(failure.into()),
            };
            core.wrote(upload, 0, envelope.body_bytes)?;
            core.seal(upload, envelope.digest)?;
            core.start_publish(upload)?;
            core.published(upload)?;
        }
        Ok(())
    }
}

// Startup verification reads the complete bounded body. Corruption permits eviction, but an I/O
// failure or unexpected EOF must still stop recovery rather than masquerade as a cache miss.
fn verify_stored_value(file: &File, buffer: &mut [u8; TRANSFER_BYTES]) -> Result<Envelope, Error> {
    let envelope = read_envelope(file)?;
    let mut hasher = Sha256::new();
    let mut read_bytes = 0;

    while read_bytes < envelope.body_bytes {
        let remaining_bytes = envelope.body_bytes - read_bytes;
        let wanted_bytes = TRANSFER_BYTES.min(remaining_bytes as usize);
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
/// Short reads and EOF are ordinary results. The caller decides whether they satisfy its body bound.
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
