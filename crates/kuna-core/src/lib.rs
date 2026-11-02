//! Cache policy without I/O, owned by one metadata thread.
//!
//! Pools allocate at startup. Transitions don't allocate, call the OS, read a clock or draw random
//! numbers. A handle identifies one use of a record, but doesn't keep its resources alive. Adapters
//! must settle physical operations before releasing their storage charges. Cancelling a request
//! doesn't reclaim its storage.
//!
//! Construct [`Core`] with validated [`Config`] limits. Uploads follow [`Core::begin_upload`],
//! sequential [`Core::wrote`] acknowledgments, [`Core::seal`] and publication settlement. Reads use
//! [`Core::begin_read`] to pin a visible version. Close the descriptor before releasing that pin
//! with [`Core::end_read`]. Core checks identities and phases, not whether reported I/O happened.
//! Serving coordinates these obligations through `kuna-engine`, which owns its Core privately.

#![deny(unsafe_code)]

pub mod inspection;

use serde::Serialize;

/// Envelope charge retained with every admitted body, including an empty value.
pub const ENVELOPE_BYTES: u64 = 48;

/// Largest admitted body, excluding its envelope charge.
pub const OBJECT_BYTES_MAX: u64 = 64 * 1024 * 1024;

/// SHA-256 of the stored body, not the client key or proof of a correct compilation result.
pub type Digest = [u8; 32];

/// Either the fixed startup probe or a validated object key chosen by the client.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Key {
    /// Fixed startup probe, separate from client object identities.
    Probe,
    /// Validated object key chosen by the client.
    Object(ObjectKey),
}

impl Key {
    /// Parses exactly 64 lowercase hexadecimal bytes, returning `None` for every other spelling.
    /// Does not decode aliases or treat the client key as a body digest.
    pub fn object(bytes: &[u8]) -> Option<Self> {
        let bytes: [u8; 64] = bytes.try_into().ok()?;
        bytes
            .iter()
            .all(|&byte| is_lower_hex(byte))
            .then_some(Self::Object(ObjectKey(bytes)))
    }
}

/// A lowercase hexadecimal client key. Only validated object keys can reach storage.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObjectKey([u8; 64]);

impl ObjectKey {
    /// Copies the canonical filename spelling without decoding or allocation.
    pub fn bytes(self) -> [u8; 64] {
        self.0
    }
}

/// The object-key alphabet, also used for the protocol's fanout directories.
fn is_lower_hex(byte: u8) -> bool {
    byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)
}

/// Core-issued identity for one use of an entry slot. Copying it doesn't retain storage.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
pub struct EntryId {
    slot: usize,
    generation: u64,
}

impl EntryId {
    /// Returns the reusable slot for bounded scans and private-file names, not a stable identity.
    pub fn slot(self) -> usize {
        self.slot
    }

    /// Distinguishes this entry from later uses of the same slot.
    pub fn generation(self) -> u64 {
        self.generation
    }
}

/// Identifies one use of an upload slot, separate from its entry and any pinned reader.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct UploadId {
    slot: usize,
    generation: u64,
}

impl UploadId {
    /// Returns the reusable upload slot for diagnostics and stale-completion checks.
    pub fn slot(self) -> usize {
        self.slot
    }

    /// Distinguishes this upload from later uploads in the same slot.
    pub fn generation(self) -> u64 {
        self.generation
    }
}

/// Identifies one pinned read. Close its file before releasing the pin.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct ReaderId {
    slot: usize,
    generation: u64,
}

/// Per-process identity issued when a read or upload is admitted, not for every HTTP request.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
#[serde(transparent)]
pub struct RequestId(u64);

/// Key, body length and digest for storage and verification, without pool state or reader counts.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Value {
    key: Key,
    body_bytes: u64,
    digest: Digest,
}

impl Value {
    /// Returns the filename key chosen by the client, separate from the body digest.
    pub fn key(self) -> Key {
        self.key
    }

    /// Counts payload bytes only, excluding the envelope charge.
    pub fn body_bytes(self) -> u64 {
        self.body_bytes
    }

    /// Returns the expected body checksum for publication and read verification.
    pub fn digest(self) -> Digest {
        self.digest
    }
}

/// A copy of an entry's state. Revalidate it before issuing I/O after another metadata transition.
/// It cannot be serialized because public inspection must omit keys and digests.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct EntryDescription {
    id: EntryId,
    state: EntryState,
    value: Value,
    reader_count: u32,
}

impl EntryDescription {
    /// Returns the observed slot and generation, including for free slots returned by pool scans.
    pub fn id(self) -> EntryId {
        self.id
    }

    /// Returns the entry's visibility and storage-charge state when it was observed.
    pub fn state(self) -> EntryState {
        self.state
    }

    /// Returns copied storage facts. A free slot's leftover values must not be used for I/O.
    pub fn value(self) -> Value {
        self.value
    }

    /// Counts Core pins that keep this entry charged, including after replacement.
    pub fn reader_count(self) -> u32 {
        self.reader_count
    }
}

/// A generation-checked copy of an active upload's identity, entry and progress.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct UploadDescription {
    id: UploadId,
    request_id: RequestId,
    state: UploadState,
    entry: EntryId,
    written_bytes: u64,
}

impl UploadDescription {
    /// Identifies the upload for progress and settlement notifications.
    pub fn id(self) -> UploadId {
        self.id
    }

    /// Identifies the admitted request separately from its reusable upload slot.
    pub fn request_id(self) -> RequestId {
        self.request_id
    }

    /// Returns the upload phase that determines whether another write may be issued.
    pub fn state(self) -> UploadState {
        self.state
    }

    /// Identifies the private entry whose full reservation backs this upload.
    pub fn entry(self) -> EntryId {
        self.entry
    }

    /// Counts applied sequential body bytes, including successful prefixes before a write failure.
    /// Pending physical progress is excluded until its completion is applied.
    pub fn written_bytes(self) -> u64 {
        self.written_bytes
    }
}

/// A copy of a reader's pin and entry identities. It doesn't keep a file or entry alive.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ReaderDescription {
    id: ReaderId,
    entry: EntryId,
    request_id: RequestId,
}

impl ReaderDescription {
    /// Identifies the pin to release after closing its descriptor.
    pub fn id(self) -> ReaderId {
        self.id
    }

    /// Identifies the admitted read independently of its reusable reader slot.
    pub fn request_id(self) -> RequestId {
        self.request_id
    }

    /// Identifies the pinned entry, even after another value replaces its pathname.
    pub fn entry(self) -> EntryId {
        self.entry
    }
}

/// Visibility lifecycle. Private entries retain reservations. Live, retired and garbage entries
/// retain stored-byte charges until their readers or physical cleanup permit release.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum EntryState {
    /// Reusable metadata without a storage charge.
    #[default]
    Free,
    /// Unpublished value backed by a full reservation.
    Private,
    /// Visible complete value.
    Live,
    /// Unlinked complete value still pinned by a reader.
    Retired,
    /// Private storage charged until physical cleanup succeeds.
    Garbage,
}

/// Upload progress determines which physical outcome the adapter may apply next.
/// Publishing cannot be cancelled before its namespace outcome is known.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum UploadState {
    /// Reusable upload record with no operation owner.
    #[default]
    Free,
    /// Accepting sequential body acknowledgments.
    Receiving,
    /// Exact body length and digest recorded, not yet publishing.
    Ready,
    /// Namespace outcome must settle before cancellation or new namespace work.
    Publishing,
}

/// Diagnostic-safe rejection of configuration, admission or a transition.
/// `Busy` means an upload owns the key. `Capacity` means too few logical bytes, not a full pool.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub enum Failure {
    /// Startup capacities or byte budget are invalid.
    InvalidConfig,
    /// Startup pool allocation failed.
    Allocation,
    /// Another private upload owns this key.
    Busy,
    /// Full logical byte charge cannot fit.
    Capacity,
    /// No entry slot can be reused.
    MetadataFull,
    /// No upload slot can be reused.
    UploadsFull,
    /// No reader slot can be reused.
    ReadersFull,
    /// Declared body exceeds the object limit.
    Oversize,
    /// The identity no longer refers to a record this operation can use.
    Stale,
    /// Acknowledged bytes do not match the declared length.
    Length,
    /// Transition does not apply in the current phase.
    State,
    /// The process has run out of request identities.
    Exhausted,
}

impl std::fmt::Display for Failure {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(output, "{self:?}")
    }
}

impl std::error::Error for Failure {}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct Entry {
    generation: u64,
    state: EntryState,
    key: Key,
    body_bytes: u64,
    digest: Digest,
    reader_count: u32,
}

impl Entry {
    fn describe(self, slot: usize) -> EntryDescription {
        EntryDescription {
            id: EntryId { slot, generation: self.generation },
            state: self.state,
            value: Value {
                key: self.key,
                body_bytes: self.body_bytes,
                digest: self.digest,
            },
            reader_count: self.reader_count,
        }
    }
}

impl Default for Entry {
    fn default() -> Self {
        Self {
            generation: 0,
            state: EntryState::Free,
            key: Key::Probe,
            body_bytes: 0,
            digest: [0; 32],
            reader_count: 0,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct Upload {
    generation: u64,
    state: UploadState,
    request_id: RequestId,
    entry: EntryId,
    written_bytes: u64,
}

impl Upload {
    fn describe(self, slot: usize) -> UploadDescription {
        UploadDescription {
            id: UploadId { slot, generation: self.generation },
            request_id: self.request_id,
            state: self.state,
            entry: self.entry,
            written_bytes: self.written_bytes,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct Reader {
    generation: u64,
    is_active: bool,
    request_id: RequestId,
    entry: EntryId,
}

impl Reader {
    fn describe(self, slot: usize) -> ReaderDescription {
        ReaderDescription {
            id: ReaderId { slot, generation: self.generation },
            entry: self.entry,
            request_id: self.request_id,
        }
    }
}

/// Pool capacities and logical byte budget, checked by [`Config::pool_bytes`] and [`Core::new`].
/// Capacities must be nonzero, fit u32 and have representable allocation layouts.
/// The byte budget must fit at least one envelope.
#[derive(Clone, Copy, Debug, Serialize)]
pub struct Config {
    /// Logical body-plus-envelope budget, including garbage and pinned retired values.
    pub disk_bytes_max: u64,
    /// Startup entry pool capacity, independent of logical bytes.
    pub entries_max: usize,
    /// Startup concurrent upload capacity.
    pub uploads_max: usize,
    /// Startup concurrent pin capacity.
    pub readers_max: usize,
}

impl Config {
    /// Uses default pool capacities with the supplied, unvalidated byte budget.
    pub fn standard(disk_bytes_max: u64) -> Self {
        Self {
            disk_bytes_max,
            entries_max: 256,
            uploads_max: 16,
            readers_max: 16,
        }
    }

    /// Reports whether the full body-plus-envelope charge fits the total logical byte budget.
    /// Ignores current ownership, pool availability and the separate object-size limit.
    /// A false result means eviction cannot make this upload fit. Does not change diagnostics.
    pub fn upload_fits_empty_store(self, body_bytes: u64) -> bool {
        body_bytes
            .checked_add(ENVELOPE_BYTES)
            .is_some_and(|charge_bytes| charge_bytes <= self.disk_bytes_max)
    }

    /// Validates bounds and calculates the space needed for records in all three startup pools.
    /// Does no allocation or I/O. The total excludes allocator overhead, transport buffers, stacks
    /// and filesystem cache. Compare it with the startup budget before allocating.
    pub fn pool_bytes(self) -> Result<usize, Failure> {
        let capacities = [self.entries_max, self.uploads_max, self.readers_max];
        if self.disk_bytes_max < ENVELOPE_BYTES
            || capacities
                .iter()
                .any(|&capacity| capacity == 0 || capacity > u32::MAX as usize)
        {
            return Err(Failure::InvalidConfig);
        }

        let entries_bytes = array_bytes::<Entry>(self.entries_max)?;
        let uploads_bytes = array_bytes::<Upload>(self.uploads_max)?;
        let readers_bytes = array_bytes::<Reader>(self.readers_max)?;
        entries_bytes
            .checked_add(uploads_bytes)
            .and_then(|bytes| bytes.checked_add(readers_bytes))
            .ok_or(Failure::InvalidConfig)
    }
}

fn array_bytes<T>(capacity: usize) -> Result<usize, Failure> {
    std::alloc::Layout::array::<T>(capacity)
        .map(|layout| layout.size())
        .map_err(|_| Failure::InvalidConfig)
}

/// Owns pool records, transition order and logical storage charges.
/// Adapters own files and other physical resources. They must apply each I/O result through the
/// matching transition.
#[derive(Debug, Eq, PartialEq)]
#[cfg_attr(test, derive(Clone))]
pub struct Core {
    entries: Box<[Entry]>,
    uploads: Box<[Upload]>,
    readers: Box<[Reader]>,
    disk_bytes_max: u64,
    event_position: u64,
    request_sequence: u64,
    eviction_cursor: usize,
    reserved_bytes: u64,
    stored_bytes: u64,
    admission_rejection_count: u64,
    stale_count: u64,
    last_admission_failure: Option<Failure>,
}

impl Core {
    /// Allocates fixed pools once. Invalid bounds and allocation failure leave no live core.
    pub fn new(config: Config) -> Result<Self, Failure> {
        config.pool_bytes()?;

        Ok(Self {
            entries: allocate_pool(config.entries_max)?,
            uploads: allocate_pool(config.uploads_max)?,
            readers: allocate_pool(config.readers_max)?,
            disk_bytes_max: config.disk_bytes_max,
            event_position: 0,
            request_sequence: 0,
            eviction_cursor: 0,
            reserved_bytes: 0,
            stored_bytes: 0,
            admission_rejection_count: 0,
            stale_count: 0,
            last_admission_failure: None,
        })
    }

    /// Returns startup limits, not current use. Recovery must also limit directory enumeration.
    pub fn config(&self) -> Config {
        Config {
            disk_bytes_max: self.disk_bytes_max,
            entries_max: self.entries.len(),
            uploads_max: self.uploads.len(),
            readers_max: self.readers.len(),
        }
    }

    /// Copies up to `entries_max` entries, including free slots, without exposing pool records.
    pub fn entries(&self) -> impl ExactSizeIterator<Item = EntryDescription> + '_ {
        self.entries
            .iter()
            .enumerate()
            .map(|(slot, entry)| entry.describe(slot))
    }

    /// Returns one slot's state for bounded maintenance scans. A free slot has no active identity.
    pub fn entry_at(&self, slot: usize) -> Option<EntryDescription> {
        self.entries.get(slot).map(|entry| entry.describe(slot))
    }

    /// Revalidates the entry identity before returning its storage facts.
    pub fn entry(&self, id: EntryId) -> Option<EntryDescription> {
        self.entry_at(id.slot)
            .filter(|entry| entry.id == id && entry.state != EntryState::Free)
    }

    /// Returns at most `uploads_max` active upload descriptions, excluding free records.
    pub fn uploads(&self) -> impl Iterator<Item = UploadDescription> + '_ {
        self.uploads
            .iter()
            .enumerate()
            .filter(|(_, upload)| upload.state != UploadState::Free)
            .map(|(slot, upload)| upload.describe(slot))
    }

    /// Returns at most `readers_max` active pin descriptions. Each includes its reader identity.
    pub fn readers(&self) -> impl Iterator<Item = ReaderDescription> + '_ {
        self.readers
            .iter()
            .enumerate()
            .filter(|(_, reader)| reader.is_active)
            .map(|(slot, reader)| reader.describe(slot))
    }

    /// Revalidates the reader identity before returning its pinned entry.
    pub fn reader(&self, id: ReaderId) -> Option<ReaderDescription> {
        self.readers
            .get(id.slot)
            .filter(|reader| reader.is_active && reader.generation == id.generation)
            .map(|reader| reader.describe(id.slot))
    }

    /// Looks up a visible identity without pinning the value or making a later file open safe.
    pub fn lookup(&self, key: Key) -> Option<EntryId> {
        self.entries.iter().enumerate().find_map(|(slot, entry)| {
            (entry.state == EntryState::Live && entry.key == key)
                .then_some(EntryId { slot, generation: entry.generation })
        })
    }

    /// Reserves an upload, a private entry and the full body-plus-envelope charge together.
    /// Failure changes only diagnostic position/counters, never ownership or byte accounting.
    /// The adapter must cancel an admitted upload if private-file setup fails.
    pub fn begin_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Failure> {
        self.advance();
        if let Err(failure) = self.check_upload_key(key, body_bytes) {
            return Err(self.reject(failure));
        }

        let charge_bytes = body_bytes + ENVELOPE_BYTES;
        if !self.upload_fits_available_bytes(body_bytes) {
            return Err(self.reject(Failure::Capacity));
        }

        let Some(entry_slot) = self
            .entries
            .iter()
            .position(|entry| entry.state == EntryState::Free && entry.generation != u64::MAX)
        else {
            return Err(self.reject(Failure::MetadataFull));
        };
        let Some(upload_slot) = self.available_upload() else {
            return Err(self.reject(Failure::UploadsFull));
        };
        let request_id = self.next_request_id()?;

        let entry = &mut self.entries[entry_slot];
        *entry = Entry {
            generation: entry.generation + 1,
            state: EntryState::Private,
            key,
            body_bytes,
            ..Entry::default()
        };

        let upload = &mut self.uploads[upload_slot];
        *upload = Upload {
            generation: upload.generation + 1,
            state: UploadState::Receiving,
            request_id,
            entry: EntryId {
                slot: entry_slot,
                generation: entry.generation,
            },
            written_bytes: 0,
        };

        self.reserved_bytes += charge_bytes;
        Ok(UploadId {
            slot: upload_slot,
            generation: upload.generation,
        })
    }

    /// Checks whether the complete body and envelope fit the currently uncharged byte budget.
    /// This constant-work observation does not check identity, entry/upload slots or the object
    /// limit, and reserves nothing. Admission must still go through begin_upload.
    pub fn upload_fits_available_bytes(&self, body_bytes: u64) -> bool {
        body_bytes
            .checked_add(ENVELOPE_BYTES)
            .is_some_and(|charge| {
                charge <= self.disk_bytes_max - self.reserved_bytes - self.stored_bytes
            })
    }

    /// Checks the resources that eviction cannot supply before an admission starts reclaiming.
    /// This does not reserve anything or require free entry/byte capacity. The coordinator must
    /// exclude competing admissions until begin_upload claims the complete reservation. Failure
    /// leaves metadata and diagnostics unchanged.
    pub fn check_reclamation(&self, key: Key, body_bytes: u64) -> Result<(), Failure> {
        self.check_upload_key(key, body_bytes)?;
        if !self.config().upload_fits_empty_store(body_bytes) {
            return Err(Failure::Capacity);
        }
        if self.available_upload().is_none() {
            return Err(Failure::UploadsFull);
        }
        if self.request_sequence == u64::MAX {
            return Err(Failure::Exhausted);
        }
        Ok(())
    }

    fn check_upload_key(&self, key: Key, body_bytes: u64) -> Result<(), Failure> {
        if body_bytes > OBJECT_BYTES_MAX {
            return Err(Failure::Oversize);
        }
        if self
            .entries
            .iter()
            .any(|entry| entry.state == EntryState::Private && entry.key == key)
        {
            return Err(Failure::Busy);
        }
        Ok(())
    }

    fn available_upload(&self) -> Option<usize> {
        self.uploads
            .iter()
            .position(|upload| upload.state == UploadState::Free && upload.generation != u64::MAX)
    }

    /// Copies the active upload's description. Revalidate it after another owner transition.
    pub fn upload(&self, handle: UploadId) -> Option<UploadDescription> {
        self.uploads
            .get(handle.slot)
            .filter(|upload| {
                upload.state != UploadState::Free && upload.generation == handle.generation
            })
            .map(|upload| upload.describe(handle.slot))
    }

    /// Records a successful write prefix at the expected body offset, even if a later write failed.
    /// Returns `Ok(true)` when applied, `Ok(false)` for an obsolete upload or mismatched offset,
    /// and an error for a wrong phase or excessive count. The caller must still settle obsolete
    /// physical work. A zero count at the expected offset is accepted but makes no progress.
    pub fn wrote(
        &mut self,
        handle: UploadId,
        offset_bytes: u64,
        count_bytes: u64,
    ) -> Result<bool, Failure> {
        self.advance();
        let Some(upload) = self.upload(handle) else {
            self.stale_count = self.stale_count.saturating_add(1);
            return Ok(false);
        };

        if upload.state != UploadState::Receiving {
            return Err(Failure::State);
        }
        if offset_bytes != upload.written_bytes {
            return Ok(false);
        }
        let remaining_bytes = self.entries[upload.entry.slot].body_bytes - upload.written_bytes;
        if count_bytes > remaining_bytes {
            return Err(Failure::Length);
        }

        self.uploads[handle.slot].written_bytes += count_bytes;
        Ok(true)
    }

    /// Records the digest only after exactly the declared bytes have been acknowledged.
    /// The adapter supplies the digest of those bytes. Sealing does not publish a pathname.
    pub fn seal(&mut self, handle: UploadId, digest: Digest) -> Result<(), Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state != UploadState::Receiving {
            return Err(Failure::State);
        }

        let entry = &mut self.entries[upload.entry.slot];
        if upload.written_bytes != entry.body_bytes {
            return Err(Failure::Length);
        }

        entry.digest = digest;
        self.uploads[handle.slot].state = UploadState::Ready;
        Ok(())
    }

    /// Moves a sealed, Ready upload into noncancellable Publishing before issuing the rename.
    /// The adapter holds its namespace boundary until it applies [`Self::published`] or an observed
    /// [`Self::publication_failed`], even after disconnection. Rejects stale or non-Ready uploads.
    pub fn start_publish(&mut self, handle: UploadId) -> Result<(), Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state != UploadState::Ready {
            return Err(Failure::State);
        }

        self.uploads[handle.slot].state = UploadState::Publishing;
        Ok(())
    }

    /// Makes a Publishing upload visible after successful rename, while the adapter still holds its
    /// namespace boundary. Releases the upload record and converts its reservation to stored bytes.
    /// Any replaced version stays charged until its last pin ends. Rejects stale or non-Publishing
    /// uploads without changing ownership.
    pub fn published(&mut self, handle: UploadId) -> Result<(), Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state != UploadState::Publishing {
            return Err(Failure::State);
        }

        let entry = self.entries[upload.entry.slot];
        if let Some(old) = self.lookup(entry.key) {
            self.retire(old);
        }
        self.entries[upload.entry.slot].state = EntryState::Live;

        let charge_bytes = entry.body_bytes + ENVELOPE_BYTES;
        self.reserved_bytes -= charge_bytes;
        self.stored_bytes += charge_bytes;
        self.uploads[handle.slot].state = UploadState::Free;
        Ok(())
    }

    /// Cancels an upload before publication, releasing its record but retaining the full charge.
    /// The returned garbage entry owns cleanup. Outstanding private I/O must still settle before
    /// unlink and `reaped`. Disconnection cannot cancel a publication already in progress.
    pub fn cancel_upload(&mut self, handle: UploadId) -> Result<EntryId, Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state == UploadState::Publishing {
            return Err(Failure::State);
        }

        Ok(self.discard_upload(upload))
    }

    /// Applies an observed publication failure while the adapter still owns the namespace boundary.
    /// The final name was not replaced. The returned garbage entry retains the full storage charge
    /// until physical cleanup succeeds. An unknown or outstanding result is not a failure.
    pub fn publication_failed(&mut self, handle: UploadId) -> Result<EntryId, Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state != UploadState::Publishing {
            return Err(Failure::State);
        }

        Ok(self.discard_upload(upload))
    }

    /// Releases a garbage entry's charge. Call only after all I/O has settled, all descriptors are
    /// closed, and unlink has succeeded or confirmed absence. Dropping a file alone is not enough.
    pub fn reaped(&mut self, handle: EntryId) -> Result<(), Failure> {
        self.advance();
        let entry = self.entries.get(handle.slot).ok_or(Failure::Stale)?;
        if entry.generation != handle.generation || entry.state != EntryState::Garbage {
            return Err(Failure::Stale);
        }

        self.release_entry(handle.slot);
        Ok(())
    }

    /// Pins the visible value, returning `None` for a miss. Failed admission creates no pin.
    /// Open the selected file before another metadata transition can replace its pathname.
    pub fn begin_read(&mut self, key: Key) -> Result<Option<ReaderId>, Failure> {
        self.advance();
        let Some(entry_id) = self.lookup(key) else {
            return Ok(None);
        };

        let Some(reader_slot) = self
            .readers
            .iter()
            .position(|reader| !reader.is_active && reader.generation != u64::MAX)
        else {
            return Err(self.reject(Failure::ReadersFull));
        };
        let request_id = self.next_request_id()?;

        let reader = &mut self.readers[reader_slot];
        *reader = Reader {
            generation: reader.generation + 1,
            is_active: true,
            request_id,
            entry: entry_id,
        };
        self.entries[entry_id.slot].reader_count += 1;
        Ok(Some(ReaderId {
            slot: reader_slot,
            generation: reader.generation,
        }))
    }

    /// Releases one active pin after the caller closes its descriptor. The last pin on a replaced
    /// version also releases that version's charge. Stale identities return [`Failure::Stale`]
    /// without releasing another reader's pin.
    pub fn end_read(&mut self, handle: ReaderId) -> Result<(), Failure> {
        self.advance();
        let reader = self.readers.get(handle.slot).ok_or(Failure::Stale)?;
        if !reader.is_active || reader.generation != handle.generation {
            return Err(Failure::Stale);
        }

        let entry_slot = reader.entry.slot;
        let entry = &mut self.entries[entry_slot];
        assert_eq!(
            entry.generation, reader.entry.generation,
            "active reader retains its entry incarnation"
        );

        entry.reader_count -= 1;
        self.readers[handle.slot].is_active = false;
        if entry.state == EntryState::Retired && entry.reader_count == 0 {
            self.release_entry(entry_slot);
        }
        Ok(())
    }

    /// Rotates through at most `scan_max` pool slots and selects one unpinned live value.
    /// The caller must exclude keys with pending namespace work and serialize selection, unlink
    /// and `evicted` for each key. Failed unlink must retain the value and charge.
    pub fn eviction_candidate(&mut self, scan_max: usize) -> Option<EntryId> {
        self.advance();
        for _ in 0..scan_max.min(self.entries.len()) {
            let slot = self.eviction_cursor;
            self.eviction_cursor = (slot + 1) % self.entries.len();
            let entry = self.entries[slot];
            if entry.state == EntryState::Live && entry.reader_count == 0 {
                return Some(EntryId { slot, generation: entry.generation });
            }
        }
        None
    }

    /// Applies successful unlink of an unpinned live value before another same-key namespace
    /// operation. A failed unlink must not call this transition or release the value's charge.
    pub fn evicted(&mut self, handle: EntryId) -> Result<(), Failure> {
        self.advance();
        let entry = self.entries.get(handle.slot).ok_or(Failure::Stale)?;
        if entry.generation != handle.generation || entry.state != EntryState::Live {
            return Err(Failure::Stale);
        }
        if entry.reader_count != 0 {
            return Err(Failure::State);
        }

        self.retire(handle);
        Ok(())
    }

    fn next_request_id(&mut self) -> Result<RequestId, Failure> {
        if self.request_sequence == u64::MAX {
            return Err(self.reject(Failure::Exhausted));
        }
        self.request_sequence += 1;
        Ok(RequestId(self.request_sequence))
    }

    fn reject(&mut self, failure: Failure) -> Failure {
        self.admission_rejection_count = self.admission_rejection_count.saturating_add(1);
        self.last_admission_failure = Some(failure);
        failure
    }

    fn advance(&mut self) {
        self.event_position = self.event_position.saturating_add(1);
    }

    fn discard_upload(&mut self, upload: UploadDescription) -> EntryId {
        let entry = &mut self.entries[upload.entry.slot];
        entry.state = EntryState::Garbage;
        let charge_bytes = entry.body_bytes + ENVELOPE_BYTES;
        self.reserved_bytes -= charge_bytes;
        self.stored_bytes += charge_bytes;
        self.uploads[upload.id.slot].state = UploadState::Free;
        upload.entry
    }

    fn retire(&mut self, handle: EntryId) {
        self.entries[handle.slot].state = EntryState::Retired;
        if self.entries[handle.slot].reader_count == 0 {
            self.release_entry(handle.slot);
        }
    }

    fn release_entry(&mut self, slot: usize) {
        self.stored_bytes -= self.entries[slot].body_bytes + ENVELOPE_BYTES;
        self.entries[slot].state = EntryState::Free;
    }
}

fn allocate_pool<T: Default + Clone>(capacity: usize) -> Result<Box<[T]>, Failure> {
    let mut records = Vec::new();
    records
        .try_reserve_exact(capacity)
        .map_err(|_| Failure::Allocation)?;
    records.resize(capacity, T::default());
    Ok(records.into_boxed_slice())
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    fn key(index: u8) -> Key {
        Key::object(&[b'0' + index; 64]).unwrap()
    }

    fn assert_ownership_unchanged(state: &Core, before: &Core) {
        assert_eq!(state.entries, before.entries);
        assert_eq!(state.uploads, before.uploads);
        assert_eq!(state.readers, before.readers);
        assert_eq!(state.reserved_bytes, before.reserved_bytes);
        assert_eq!(state.stored_bytes, before.stored_bytes);
    }

    fn publish_one_byte(state: &mut Core, key: Key) {
        let body_bytes = 1;
        let upload = state.begin_upload(key, body_bytes).unwrap();
        assert!(state.wrote(upload, 0, body_bytes).unwrap());
        state.seal(upload, [1; 32]).unwrap();
        state.start_publish(upload).unwrap();
        state.published(upload).unwrap();
    }

    #[test]
    fn unit_pool_budget_matches_allocated_payloads_and_rejects_invalid_layouts() {
        for (entries_max, uploads_max, readers_max) in [(1, 1, 1), (2, 4, 8), (256, 16, 16)] {
            let config = Config {
                entries_max,
                uploads_max,
                readers_max,
                disk_bytes_max: 1024,
            };
            let state = Core::new(config).unwrap();
            assert_eq!(
                (
                    state.entries.len(),
                    state.uploads.len(),
                    state.readers.len()
                ),
                (entries_max, uploads_max, readers_max)
            );
            let payload_bytes = std::mem::size_of_val(&*state.entries)
                + std::mem::size_of_val(&*state.uploads)
                + std::mem::size_of_val(&*state.readers);
            assert_eq!(config.pool_bytes().unwrap(), payload_bytes);
        }

        for config in [
            Config::standard(47),
            Config { entries_max: 0, ..Config::standard(48) },
            Config { uploads_max: 0, ..Config::standard(48) },
            Config { readers_max: 0, ..Config::standard(48) },
            Config {
                entries_max: usize::MAX,
                ..Config::standard(48)
            },
            Config {
                uploads_max: usize::MAX,
                ..Config::standard(48)
            },
            Config {
                readers_max: usize::MAX,
                ..Config::standard(48)
            },
        ] {
            assert_eq!(config.pool_bytes(), Err(Failure::InvalidConfig));
            assert_eq!(Core::new(config).unwrap_err(), Failure::InvalidConfig);
        }
        assert_eq!(
            array_bytes::<Entry>(usize::MAX),
            Err(Failure::InvalidConfig)
        );
    }

    #[test]
    fn unit_reclamation_checks_nonreclaimable_resources_without_claiming_them() {
        let mut state = Core::new(Config {
            entries_max: 2,
            uploads_max: 1,
            readers_max: 1,
            disk_bytes_max: 104,
        })
        .unwrap();
        publish_one_byte(&mut state, key(0));
        publish_one_byte(&mut state, key(1));
        let before = state.clone();
        assert_eq!(state.check_reclamation(key(2), 56), Ok(()));
        assert!(!state.upload_fits_available_bytes(56));
        assert!(!state.upload_fits_available_bytes(u64::MAX));
        assert_eq!(state, before);
        assert_eq!(state.check_reclamation(key(2), 57), Err(Failure::Capacity));
        assert_eq!(
            state.check_reclamation(key(2), 67_108_865),
            Err(Failure::Oversize)
        );
        assert_eq!(state, before);

        state.uploads[0].generation = u64::MAX;
        let before = state.clone();
        assert_eq!(
            state.check_reclamation(key(2), 1),
            Err(Failure::UploadsFull)
        );
        assert_eq!(state, before);
        state.uploads[0].generation = 0;
        state.request_sequence = u64::MAX;
        let before = state.clone();
        assert_eq!(state.check_reclamation(key(2), 1), Err(Failure::Exhausted));
        assert_eq!(state, before);

        let mut state = Core::new(Config::standard(1024)).unwrap();
        state.begin_upload(key(0), 1).unwrap();
        let before = state.clone();
        assert_eq!(state.check_reclamation(key(0), 1), Err(Failure::Busy));
        assert_eq!(state, before);
    }

    #[test]
    fn unit_upload_empty_store_charge_boundaries() {
        // Literal budgets specify the expected envelope independently of production arithmetic.
        for (budget_bytes, body_bytes, fits) in [
            (47, 0, false),
            (48, 0, true),
            (48, 1, false),
            (104, 56, true),
            (104, 57, false),
            (67_108_912, 67_108_864, true),
            (67_108_912, 67_108_865, false),
            (u64::MAX, u64::MAX - 48, true),
            (u64::MAX, u64::MAX - 47, false),
            (u64::MAX, u64::MAX, false),
        ] {
            assert_eq!(
                Config::standard(budget_bytes).upload_fits_empty_store(body_bytes),
                fits,
                "budget {budget_bytes}, body {body_bytes}"
            );
        }
        // Budget feasibility does not replace Core's separate object-size classification.
        let mut state = Core::new(Config::standard(u64::MAX)).unwrap();
        assert!(state.config().upload_fits_empty_store(67_108_865));
        assert_eq!(
            state.begin_upload(key(0), 67_108_865),
            Err(Failure::Oversize)
        );
    }

    #[test]
    fn unit_object_keys_validate_storage_spelling() {
        for byte in b"0123456789abcdef" {
            let bytes = [*byte; 64];
            let Key::Object(key) = Key::object(&bytes).unwrap() else {
                panic!("object parsing must not produce the probe");
            };
            assert_eq!(key.bytes(), bytes);
        }

        for bytes in [b"".as_slice(), &[b'a'; 63], &[b'a'; 65], &[b'A'; 64], &[b'/'; 64], &[0; 64]]
        {
            assert!(Key::object(bytes).is_none());
        }
    }

    #[test]
    fn unit_cancellation_and_publication_failure_require_distinct_facts() {
        let mut state = Core::new(Config::standard(1024)).unwrap();
        let receiving = state.begin_upload(key(0), 3).unwrap();
        assert_eq!(state.publication_failed(receiving), Err(Failure::State));
        let first_garbage = state.cancel_upload(receiving).unwrap();
        assert_eq!((state.reserved_bytes, state.stored_bytes), (0, 51));

        let publishing = state.begin_upload(key(1), 5).unwrap();
        state.wrote(publishing, 0, 5).unwrap();
        state.seal(publishing, [9; 32]).unwrap();
        state.start_publish(publishing).unwrap();
        assert_eq!(state.cancel_upload(publishing), Err(Failure::State));
        assert_eq!((state.reserved_bytes, state.stored_bytes), (53, 51));

        let second_garbage = state.publication_failed(publishing).unwrap();
        assert_eq!((state.reserved_bytes, state.stored_bytes), (0, 104));
        assert!(state.lookup(key(1)).is_none());
        assert_eq!(state.publication_failed(publishing), Err(Failure::Stale));

        state.reaped(first_garbage).unwrap();
        state.reaped(second_garbage).unwrap();
        assert_eq!(state.stored_bytes, 0);
    }

    #[test]
    fn unit_distinct_identities_revalidate_each_reused_pool() {
        use std::any::TypeId;

        let identities = [
            TypeId::of::<EntryId>(),
            TypeId::of::<UploadId>(),
            TypeId::of::<ReaderId>(),
            TypeId::of::<RequestId>(),
        ];
        for (index, identity) in identities.iter().enumerate() {
            assert!(
                !identities[index + 1..].contains(identity),
                "identity types must not be aliases"
            );
        }

        let mut state = Core::new(Config {
            disk_bytes_max: 49,
            entries_max: 1,
            uploads_max: 1,
            readers_max: 1,
        })
        .unwrap();
        let old_upload = state.begin_upload(key(0), 1).unwrap();
        let old_entry = state.upload(old_upload).unwrap().entry();
        assert_eq!(state.cancel_upload(old_upload).unwrap(), old_entry);
        state.reaped(old_entry).unwrap();

        let upload = state.begin_upload(key(1), 1).unwrap();
        let entry = state.upload(upload).unwrap().entry();
        assert_eq!(upload, UploadId { slot: 0, generation: 2 });
        assert_eq!(entry, EntryId { slot: 0, generation: 2 });
        assert!(state.upload(old_upload).is_none());
        assert!(state.entry(old_entry).is_none());
        assert_eq!(state.reaped(old_entry), Err(Failure::Stale));
        assert!(!state.wrote(old_upload, 0, 1).unwrap());
        assert_eq!(state.upload(upload).unwrap().written_bytes(), 0);

        state.wrote(upload, 0, 1).unwrap();
        state.seal(upload, [9; 32]).unwrap();
        state.start_publish(upload).unwrap();
        state.published(upload).unwrap();

        let old_reader = state.begin_read(key(1)).unwrap().unwrap();
        state.end_read(old_reader).unwrap();
        let reader = state.begin_read(key(1)).unwrap().unwrap();
        assert_eq!(reader, ReaderId { slot: 0, generation: 2 });
        assert!(state.reader(old_reader).is_none());
        assert_eq!(state.end_read(old_reader), Err(Failure::Stale));
        assert_eq!(state.reader(reader).unwrap().entry(), entry);
        assert_eq!(state.entry(entry).unwrap().reader_count(), 1);
        assert_eq!(
            state.entry(entry).unwrap().value(),
            Value {
                key: key(1),
                body_bytes: 1,
                digest: [9; 32],
            }
        );
    }

    #[test]
    fn unit_admission_bounds_and_generation_retirement() {
        for capacity in [1, 2, 4] {
            let mut state = Core::new(Config {
                disk_bytes_max: 4096,
                entries_max: capacity,
                uploads_max: capacity,
                readers_max: 1,
            })
            .unwrap();
            let first = state.begin_upload(key(0), 1).unwrap();
            assert_eq!(state.begin_upload(key(0), 1), Err(Failure::Busy));
            assert_eq!(
                state.begin_upload(key(9), OBJECT_BYTES_MAX + 1),
                Err(Failure::Oversize)
            );
            for index in 1..capacity {
                state.begin_upload(key(index as u8), 1).unwrap();
            }
            assert_eq!(state.begin_upload(key(9), 1), Err(Failure::MetadataFull));
            let garbage = state.cancel_upload(first).unwrap();
            assert_eq!(state.begin_upload(key(9), 1), Err(Failure::MetadataFull));
            state.reaped(garbage).unwrap();
            state.uploads[first.slot].generation = u64::MAX;
            assert_eq!(state.begin_upload(key(9), 1), Err(Failure::UploadsFull));
            assert_eq!(state.reserved_bytes, 49 * (capacity as u64 - 1));
            assert_eq!(state.stored_bytes, 0);
        }

        let mut state = Core::new(Config::standard(98)).unwrap();
        publish_one_byte(&mut state, key(0));

        let reader = state.begin_read(key(0)).unwrap().unwrap();
        state.end_read(reader).unwrap();
        state.readers.fill(Reader {
            generation: u64::MAX,
            ..Reader::default()
        });
        assert_eq!(state.begin_read(key(0)), Err(Failure::ReadersFull));

        let victim = state.eviction_candidate(256).unwrap();
        state.evicted(victim).unwrap();
        state
            .entries
            .fill(Entry { generation: u64::MAX, ..Entry::default() });
        assert_eq!(state.begin_upload(key(1), 1), Err(Failure::MetadataFull));
    }

    #[test]
    fn unit_upload_length_and_phase_boundaries() {
        for body_bytes in [0, 1, 50, OBJECT_BYTES_MAX] {
            let mut state = Core::new(Config::standard(body_bytes + 48)).unwrap();
            let upload = state.begin_upload(key(0), body_bytes).unwrap();
            assert_eq!(state.begin_upload(key(1), 0), Err(Failure::Capacity));
            if body_bytes != 0 {
                assert_eq!(state.seal(upload, [0; 32]), Err(Failure::Length));
            }
            assert_eq!(state.wrote(upload, 0, body_bytes + 1), Err(Failure::Length));
            assert_eq!(state.start_publish(upload), Err(Failure::State));
            assert!(state.wrote(upload, 0, body_bytes).unwrap());
            state.seal(upload, [1; 32]).unwrap();
            state.start_publish(upload).unwrap();
            assert_eq!(state.cancel_upload(upload), Err(Failure::State));
            state.published(upload).unwrap();
            assert_eq!(state.published(upload), Err(Failure::Stale));
            assert!(!state.wrote(upload, 0, 1).unwrap());
            assert_eq!(state.inspect(0).stored_bytes, body_bytes + 48);
        }
    }

    #[test]
    fn unit_request_identity_exhaustion_preserves_unclaimed_pools() {
        let mut state = Core::new(Config::standard(u64::MAX)).unwrap();
        state.request_sequence = u64::MAX;
        let before_upload = state.clone();
        assert_eq!(state.begin_upload(key(0), 1), Err(Failure::Exhausted));
        assert_ownership_unchanged(&state, &before_upload);

        state.request_sequence = u64::MAX - 1;
        publish_one_byte(&mut state, key(0));
        let before_read = state.clone();
        assert_eq!(state.begin_read(key(0)), Err(Failure::Exhausted));
        assert_ownership_unchanged(&state, &before_read);
    }

    #[test]
    fn unit_diagnostic_counters_saturate() {
        let mut state = Core::new(Config::standard(u64::MAX)).unwrap();
        state.request_sequence = u64::MAX;
        state.event_position = u64::MAX;
        state.admission_rejection_count = u64::MAX;
        state.stale_count = u64::MAX;
        assert!(
            !state
                .wrote(UploadId { slot: usize::MAX, generation: 0 }, 0, 1)
                .unwrap()
        );
        assert_eq!(state.begin_upload(key(1), 1), Err(Failure::Exhausted));
        assert_eq!(state.inspect(0).event_position, u64::MAX);
        assert_eq!(state.inspect(0).stale_count, u64::MAX);
        assert_eq!(state.inspect(0).admission_rejection_count, u64::MAX);
    }
}
