//! I/O-free cache policy, owned by one metadata thread.
//!
//! Pools allocate at startup. Transitions neither allocate nor consult the OS, a clock or an RNG.
//! Handles identify record incarnations, not resources. Adapters must settle physical operations
//! before releasing their logical charge. In particular, cancellation is not reclamation.

#![deny(unsafe_code)]

pub mod inspection;

use serde::Serialize;

use crate::inspection::{CoreSnapshot, EntryView, PAGE_RECORDS, ReaderView, UploadView};

/// Envelope charge retained with every admitted body, including an empty value.
pub const ENVELOPE_BYTES: u64 = 48;

/// Largest admitted body, excluding its envelope charge.
pub const OBJECT_BYTES_MAX: u64 = 64 * 1024 * 1024;

/// SHA-256 of stored body bytes, independent of client identity and compilation correctness.
pub type Digest = [u8; 32];

/// Separates the fixed startup probe from validated, client-selected object identities.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Key {
    /// Fixed startup probe, separate from client object identities.
    Probe,
    /// Validated client-selected object identity.
    Object(ObjectKey),
}

impl Key {
    /// Parses exactly 64 lowercase hexadecimal bytes, returning `None` for every other spelling.
    /// Does not decode aliases or treat the client identity as a payload digest.
    pub fn object(bytes: &[u8]) -> Option<Self> {
        let bytes: [u8; 64] = bytes.try_into().ok()?;
        bytes
            .iter()
            .all(|&byte| lower_hex(byte))
            .then_some(Self::Object(ObjectKey(bytes)))
    }
}

/// A lowercase hexadecimal client identity. Only validated object keys can reach storage.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObjectKey([u8; 64]);

impl ObjectKey {
    /// Copies the canonical filename spelling without decoding or allocation.
    pub fn bytes(self) -> [u8; 64] {
        self.0
    }
}

/// The object-key alphabet, also used for the protocol's fanout directories.
fn lower_hex(byte: u8) -> bool {
    byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)
}

/// An entry incarnation. Only the core issues active identities. Copies do not retain storage.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
pub struct EntryId {
    slot: usize,
    generation: u64,
}

impl EntryId {
    /// Selects reusable entry storage for bounded scans and private-file naming, not stable identity.
    pub fn slot(self) -> usize {
        self.slot
    }

    /// Distinguishes this entry incarnation from later reuse of the same slot.
    pub fn generation(self) -> u64 {
        self.generation
    }
}

/// An upload incarnation, distinct from its entry and from a pinned reader.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct UploadId {
    slot: usize,
    generation: u64,
}

impl UploadId {
    /// Selects reusable upload storage for diagnostics and stale-completion checks.
    pub fn slot(self) -> usize {
        self.slot
    }

    /// Distinguishes this upload from a successor admitted into the same slot.
    pub fn generation(self) -> u64 {
        self.generation
    }
}

/// A pinned-reader incarnation. Releasing it requires closing its file first.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct ReaderId {
    slot: usize,
    generation: u64,
}

/// Per-process identity issued when a read or upload is admitted, not for every HTTP request.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq, Serialize)]
#[serde(transparent)]
pub struct RequestId(u64);

/// Immutable value facts for storage and verification, without pool state or reader counts.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Value {
    key: Key,
    body_bytes: u64,
    digest: Digest,
}

impl Value {
    /// Identifies the client-selected pathname independently of the body digest.
    pub fn key(self) -> Key {
        self.key
    }

    /// Counts payload bytes only, excluding the envelope charge.
    pub fn body_bytes(self) -> u64 {
        self.body_bytes
    }

    /// Supplies the expected body checksum for publication and read verification.
    pub fn digest(self) -> Digest {
        self.digest
    }
}

/// A copied observation, not authority to issue I/O after another metadata transition.
/// This is deliberately not serializable: public inspection must omit keys and digests.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct EntryDescription {
    id: EntryId,
    state: EntryState,
    value: Value,
    reader_count: u32,
}

impl EntryDescription {
    /// Identifies the observed incarnation, including free slots returned by pool scans.
    pub fn id(self) -> EntryId {
        self.id
    }

    /// Classifies visibility and charge ownership at the observation boundary.
    pub fn state(self) -> EntryState {
        self.state
    }

    /// Copies storage facts. Free slots can retain obsolete facts that do not authorize I/O.
    pub fn value(self) -> Value {
        self.value
    }

    /// Counts core pins keeping this incarnation charged after replacement.
    pub fn reader_count(self) -> u32 {
        self.reader_count
    }
}

/// A generation-checked copy of one active upload's relationship and progress.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct UploadDescription {
    id: UploadId,
    state: UploadState,
    entry: EntryId,
    written_bytes: u64,
}

impl UploadDescription {
    /// Identifies the upload incarnation for progress and settlement notifications.
    pub fn id(self) -> UploadId {
        self.id
    }

    /// Identifies the private entry whose full reservation backs this upload.
    pub fn entry(self) -> EntryId {
        self.entry
    }

    /// Counts acknowledged sequential body bytes, excluding pending or failed writes.
    pub fn written_bytes(self) -> u64 {
        self.written_bytes
    }
}

/// A copied pin relationship. It does not itself keep a file or entry alive.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ReaderDescription {
    id: ReaderId,
    entry: EntryId,
}

impl ReaderDescription {
    /// Identifies the pin to release after closing its descriptor.
    pub fn id(self) -> ReaderId {
        self.id
    }

    /// Identifies the retained entry incarnation, even after its pathname has been replaced.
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

/// Rejected configuration, admission or transition, using static diagnostic classifications.
/// Busy means a same-key upload conflict. Capacity means logical bytes, distinct from pool exhaustion.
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
    /// No reusable entry incarnation is available.
    MetadataFull,
    /// No reusable upload incarnation is available.
    UploadsFull,
    /// No reusable reader incarnation is available.
    ReadersFull,
    /// Declared body exceeds the object limit.
    Oversize,
    /// Identity no longer names an applicable record.
    Stale,
    /// Acknowledged bytes do not match the declared length.
    Length,
    /// Transition does not apply in the current phase.
    State,
    /// Per-process request identity sequence cannot advance.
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
            id: EntryId {
                slot,
                generation: self.generation,
            },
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
            id: UploadId {
                slot,
                generation: self.generation,
            },
            state: self.state,
            entry: self.entry,
            written_bytes: self.written_bytes,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct Read {
    generation: u64,
    active: bool,
    request_id: RequestId,
    entry: EntryId,
}

impl Read {
    fn describe(self, slot: usize) -> ReaderDescription {
        ReaderDescription {
            id: ReaderId {
                slot,
                generation: self.generation,
            },
            entry: self.entry,
        }
    }
}

/// Startup pool capacities and logical byte budget, validated by [`Config::pool_bytes`] and [`Core::new`].
/// Pool capacities must be nonzero, fit u32 and have representable allocation layouts.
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
    /// Selects default pool capacities and the supplied byte budget, without validating that budget.
    pub fn standard(disk_bytes_max: u64) -> Self {
        Self {
            disk_bytes_max,
            entries_max: 256,
            uploads_max: 16,
            readers_max: 16,
        }
    }

    /// Validates bounds and calculates the nominal payload bytes of all three startup pools.
    /// Performs no allocation or I/O. Excludes allocator overhead, transport buffers, stacks and
    /// filesystem cache. Applications can compare this value with a startup budget before allocating.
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
        let readers_bytes = array_bytes::<Read>(self.readers_max)?;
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

/// Owns authoritative pool records, transition order and logical storage charges.
/// Adapters own physical resources and must apply their outcomes through the matching transitions.
#[derive(Debug, Eq, PartialEq)]
#[cfg_attr(test, derive(Clone))]
pub struct Core {
    entries: Box<[Entry]>,
    uploads: Box<[Upload]>,
    reads: Box<[Read]>,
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
            entries: pool(config.entries_max)?,
            uploads: pool(config.uploads_max)?,
            reads: pool(config.readers_max)?,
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

    /// Startup bounds, not current occupancy. Recovery must bound enumeration independently.
    pub fn config(&self) -> Config {
        Config {
            disk_bytes_max: self.disk_bytes_max,
            entries_max: self.entries.len(),
            uploads_max: self.uploads.len(),
            readers_max: self.reads.len(),
        }
    }

    /// At most `entries_max` copied observations, including free slots. No pool borrow escapes.
    pub fn entries(&self) -> impl ExactSizeIterator<Item = EntryDescription> + '_ {
        self.entries
            .iter()
            .enumerate()
            .map(|(slot, entry)| entry.describe(slot))
    }

    /// One slot observation for bounded maintenance scans. A free slot is not an active identity.
    pub fn entry_at(&self, slot: usize) -> Option<EntryDescription> {
        self.entries.get(slot).map(|entry| entry.describe(slot))
    }

    /// Revalidate an entry incarnation before using its immutable value facts.
    pub fn entry(&self, id: EntryId) -> Option<EntryDescription> {
        self.entry_at(id.slot)
            .filter(|entry| entry.id == id && entry.state != EntryState::Free)
    }

    /// At most `uploads_max` observations. Free records never appear as operation owners.
    pub fn uploads(&self) -> impl Iterator<Item = UploadDescription> + '_ {
        self.uploads
            .iter()
            .enumerate()
            .filter(|(_, upload)| upload.state != UploadState::Free)
            .map(|(slot, upload)| upload.describe(slot))
    }

    /// At most `readers_max` active pin observations, independent of their reusable pool slots.
    pub fn readers(&self) -> impl Iterator<Item = ReaderDescription> + '_ {
        self.reads
            .iter()
            .enumerate()
            .filter(|(_, reader)| reader.active)
            .map(|(slot, reader)| reader.describe(slot))
    }

    /// Revalidate a pinned reader before observing the entry it retains.
    pub fn reader(&self, id: ReaderId) -> Option<ReaderDescription> {
        self.reads
            .get(id.slot)
            .filter(|reader| reader.active && reader.generation == id.generation)
            .map(|reader| reader.describe(id.slot))
    }

    /// Observes the visible incarnation. It does not pin the value or authorize a later file open.
    pub fn lookup(&self, key: Key) -> Option<EntryId> {
        self.entries.iter().enumerate().find_map(|(slot, entry)| {
            (entry.state == EntryState::Live && entry.key == key).then_some(EntryId {
                slot,
                generation: entry.generation,
            })
        })
    }

    /// Reserves an upload, a private entry and the full body-plus-envelope charge together.
    /// Failure changes only diagnostic position/counters, never ownership or byte accounting.
    /// The adapter must cancel an admitted upload if private-file setup fails.
    pub fn begin_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Failure> {
        self.advance();
        if body_bytes > OBJECT_BYTES_MAX {
            return Err(self.reject(Failure::Oversize));
        }
        if self
            .entries
            .iter()
            .any(|entry| entry.state == EntryState::Private && entry.key == key)
        {
            return Err(self.reject(Failure::Busy));
        }

        let charge_bytes = body_bytes + ENVELOPE_BYTES;
        if charge_bytes > self.disk_bytes_max - self.reserved_bytes - self.stored_bytes {
            return Err(self.reject(Failure::Capacity));
        }

        let Some(entry_slot) = self
            .entries
            .iter()
            .position(|entry| entry.state == EntryState::Free && entry.generation != u64::MAX)
        else {
            return Err(self.reject(Failure::MetadataFull));
        };
        let Some(upload_slot) = self
            .uploads
            .iter()
            .position(|upload| upload.state == UploadState::Free && upload.generation != u64::MAX)
        else {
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

    /// Returns a copy. It must not authorize work after a later owner transition without revalidation.
    pub fn upload(&self, handle: UploadId) -> Option<UploadDescription> {
        self.uploads
            .get(handle.slot)
            .filter(|upload| {
                upload.state != UploadState::Free && upload.generation == handle.generation
            })
            .map(|upload| upload.describe(handle.slot))
    }

    /// The offset identifies one sequential completion. Stale and duplicate notifications do not
    /// advance a new upload. A caller still owns settlement of the obsolete physical operation.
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
        if count_bytes > self.entries[upload.entry.slot].body_bytes - upload.written_bytes {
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

    /// Once publishing starts, disconnection cannot cancel it. The adapter delivers the rename
    /// result, then applies `published` or `publication_failed` before another namespace operation.
    pub fn start_publish(&mut self, handle: UploadId) -> Result<(), Failure> {
        self.advance();
        let upload = self.upload(handle).ok_or(Failure::Stale)?;
        if upload.state != UploadState::Ready {
            return Err(Failure::State);
        }

        self.uploads[handle.slot].state = UploadState::Publishing;
        Ok(())
    }

    /// Apply a successful rename while still holding the adapter's namespace boundary.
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

    /// Only call after all I/O has settled, descriptors have closed, and unlink succeeded or
    /// confirmed absence. RAII alone cannot establish any of those filesystem outcomes.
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
            .reads
            .iter()
            .position(|reader| !reader.active && reader.generation != u64::MAX)
        else {
            return Err(self.reject(Failure::ReadersFull));
        };
        let request_id = self.next_request_id()?;

        let reader = &mut self.reads[reader_slot];
        *reader = Read {
            generation: reader.generation + 1,
            active: true,
            request_id,
            entry: entry_id,
        };
        self.entries[entry_id.slot].reader_count += 1;
        Ok(Some(ReaderId {
            slot: reader_slot,
            generation: reader.generation,
        }))
    }

    /// Close the pinned descriptor first. A replaced value remains charged through its last read.
    pub fn end_read(&mut self, handle: ReaderId) -> Result<(), Failure> {
        self.advance();
        let reader = self.reads.get(handle.slot).ok_or(Failure::Stale)?;
        if !reader.active || reader.generation != handle.generation {
            return Err(Failure::Stale);
        }

        let entry_slot = reader.entry.slot;
        let entry = &mut self.entries[entry_slot];
        assert_eq!(
            entry.generation, reader.entry.generation,
            "active reader retains its entry incarnation"
        );

        entry.reader_count -= 1;
        self.reads[handle.slot].active = false;
        if entry.state == EntryState::Retired && entry.reader_count == 0 {
            self.release_entry(entry_slot);
        }
        Ok(())
    }

    /// Rotates through at most `scan_max` pool slots and selects one unpinned live value.
    /// Serialize selection, unlink and `evicted`. Failed unlink must retain the value and charge.
    pub fn eviction_candidate(&mut self, scan_max: usize) -> Option<EntryId> {
        self.advance();
        for _ in 0..scan_max.min(self.entries.len()) {
            let slot = self.eviction_cursor;
            self.eviction_cursor = (slot + 1) % self.entries.len();
            let entry = self.entries[slot];
            if entry.state == EntryState::Live && entry.reader_count == 0 {
                return Some(EntryId {
                    slot,
                    generation: entry.generation,
                });
            }
        }
        None
    }

    /// Applies successful unlink of an unpinned live value before another namespace operation.
    /// A failed unlink must not call this transition or release the value's charge.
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

    /// A redacted, nonmutating page. Examines at most 16 entries and 16 of each transfer kind.
    /// It is not a whole-store snapshot or a restorable checkpoint.
    pub fn inspect(&self, start_slot: usize) -> CoreSnapshot {
        let mut snapshot = CoreSnapshot {
            schema_version: 1,
            event_position: self.event_position,
            reserved_bytes: self.reserved_bytes,
            stored_bytes: self.stored_bytes,
            disk_bytes_max: self.disk_bytes_max,
            admission_rejection_count: self.admission_rejection_count,
            stale_count: self.stale_count,
            last_admission_failure: self.last_admission_failure,
            uploads: [None; PAGE_RECORDS],
            readers: [None; PAGE_RECORDS],
            entries: [None; PAGE_RECORDS],
            next_slot: None,
            transfers_truncated: self.uploads.len() > PAGE_RECORDS
                || self.reads.len() > PAGE_RECORDS,
        };

        for (slot, upload) in self.uploads.iter().take(PAGE_RECORDS).enumerate() {
            if upload.state != UploadState::Free {
                snapshot.uploads[slot] = Some(UploadView {
                    generation: upload.generation,
                    state: upload.state,
                    request_id: upload.request_id,
                    entry: upload.entry,
                    written_bytes: upload.written_bytes,
                });
            }
        }

        for (slot, reader) in self.reads.iter().take(PAGE_RECORDS).enumerate() {
            if reader.active {
                snapshot.readers[slot] = Some(ReaderView {
                    generation: reader.generation,
                    active: true,
                    request_id: reader.request_id,
                    entry: reader.entry,
                });
            }
        }

        let page_start_slot = start_slot.min(self.entries.len());
        let page_end_slot = page_start_slot
            .saturating_add(PAGE_RECORDS)
            .min(self.entries.len());
        for slot in page_start_slot..page_end_slot {
            let entry = self.entries[slot];
            snapshot.entries[slot - page_start_slot] = Some(EntryView {
                slot,
                generation: entry.generation,
                state: entry.state,
                body_bytes: entry.body_bytes,
                reader_count: entry.reader_count,
            });
        }

        if page_end_slot < self.entries.len() {
            snapshot.next_slot = Some(page_end_slot);
        }
        snapshot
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

fn pool<T: Default + Clone>(capacity: usize) -> Result<Box<[T]>, Failure> {
    let mut records = Vec::new();
    records
        .try_reserve_exact(capacity)
        .map_err(|_| Failure::Allocation)?;
    records.resize(capacity, T::default());
    Ok(records.into_boxed_slice())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(index: u8) -> Key {
        Key::object(&[b'0' + index; 64]).unwrap()
    }

    fn complete(state: &mut Core, key: Key) {
        let upload = state.begin_upload(key, 1).unwrap();
        assert!(state.wrote(upload, 0, 1).unwrap());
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
                (state.entries.len(), state.uploads.len(), state.reads.len()),
                (entries_max, uploads_max, readers_max)
            );
            let payload_bytes = std::mem::size_of_val(&*state.entries)
                + std::mem::size_of_val(&*state.uploads)
                + std::mem::size_of_val(&*state.reads);
            assert_eq!(config.pool_bytes().unwrap(), payload_bytes);
        }

        for config in [
            Config::standard(47),
            Config {
                entries_max: 0,
                ..Config::standard(48)
            },
            Config {
                uploads_max: 0,
                ..Config::standard(48)
            },
            Config {
                readers_max: 0,
                ..Config::standard(48)
            },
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
    fn unit_object_keys_validate_storage_spelling() {
        for byte in b"0123456789abcdef" {
            let bytes = [*byte; 64];
            let Key::Object(key) = Key::object(&bytes).unwrap() else {
                panic!("object parsing must not produce the probe");
            };
            assert_eq!(key.bytes(), bytes);
        }

        for bytes in [
            b"".as_slice(),
            &[b'a'; 63],
            &[b'a'; 65],
            &[b'A'; 64],
            &[b'/'; 64],
            &[0; 64],
        ] {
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
        assert_eq!(
            upload,
            UploadId {
                slot: 0,
                generation: 2
            }
        );
        assert_eq!(
            entry,
            EntryId {
                slot: 0,
                generation: 2
            }
        );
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
        assert_eq!(
            reader,
            ReaderId {
                slot: 0,
                generation: 2
            }
        );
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
        complete(&mut state, key(0));

        let authoritative = state.clone();
        state.inspect(0);
        state.inspect(usize::MAX);
        assert_eq!(state, authoritative);

        let reader = state.begin_read(key(0)).unwrap().unwrap();
        state.end_read(reader).unwrap();
        state.reads.fill(Read {
            generation: u64::MAX,
            ..Read::default()
        });
        assert_eq!(state.begin_read(key(0)), Err(Failure::ReadersFull));

        let victim = state.eviction_candidate(256).unwrap();
        state.evicted(victim).unwrap();
        state.entries.fill(Entry {
            generation: u64::MAX,
            ..Entry::default()
        });
        assert_eq!(state.begin_upload(key(1), 1), Err(Failure::MetadataFull));
    }

    #[test]
    fn unit_byte_identity_and_transition_boundaries() {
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

        let mut state = Core::new(Config::standard(u64::MAX)).unwrap();
        state.request_sequence = u64::MAX;
        assert_eq!(state.begin_upload(key(0), 1), Err(Failure::Exhausted));
        assert!(
            state
                .entries
                .iter()
                .all(|entry| entry.state == EntryState::Free)
        );

        state.request_sequence = u64::MAX - 1;
        complete(&mut state, key(0));
        assert_eq!(state.begin_read(key(0)), Err(Failure::Exhausted));

        state.event_position = u64::MAX;
        state.admission_rejection_count = u64::MAX;
        state.stale_count = u64::MAX;
        assert!(
            !state
                .wrote(
                    UploadId {
                        slot: usize::MAX,
                        generation: 0
                    },
                    0,
                    1
                )
                .unwrap()
        );
        assert_eq!(state.begin_upload(key(1), 1), Err(Failure::Exhausted));
        assert_eq!(state.inspect(0).event_position, u64::MAX);
        assert_eq!(state.inspect(0).stale_count, u64::MAX);
        assert_eq!(state.inspect(0).admission_rejection_count, u64::MAX);

        for config in [
            Config::standard(47),
            Config {
                entries_max: 0,
                ..Config::standard(48)
            },
        ] {
            assert_eq!(Core::new(config).unwrap_err(), Failure::InvalidConfig);
        }
    }
}
