//! Deterministic admission, visibility and charge transitions on Core's fixed pools.
//!
//! Uploads, reader pins, retirement and cleanup share one accounting owner. Reported physical
//! outcomes must already be known before these transitions can release their obligations.

use crate::{
    Core, Digest, ENVELOPE_BYTES, Entry, EntryId, EntryState, Failure, Key, OBJECT_BYTES_MAX,
    Reader, ReaderId, RequestId, Upload, UploadDescription, UploadId, UploadState,
};

impl Core {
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
