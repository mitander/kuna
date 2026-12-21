//! Core tracks which files are visible and how much space uploads and stored files occupy.
//! These transitions update fixed pools without performing I/O. Callers must know the physical
//! outcome before reporting it. For example, cancelling an upload leaves its full charge in place
//! until cleanup succeeds.

use crate::{
    Core, Digest, ENVELOPE_BYTES, Entry, EntryDescription, EntryId, EntryState, Failure, Key,
    OBJECT_BYTES_MAX, Reader, ReaderId, RequestId, Upload, UploadDescription, UploadId,
    UploadState,
};

impl Core {
    /// Reserves an upload, a private entry and the full body-plus-envelope charge together.
    /// Failure changes only diagnostic position/counters, never ownership or byte accounting.
    /// The adapter must cancel an admitted upload if private-file setup fails.
    pub fn begin_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Failure> {
        self.advance();
        if let Err(failure) = self.check_upload_size_and_conflict(key, body_bytes) {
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

    /// Checks admission conditions eviction cannot fix. Use before deferring a reservation or
    /// after [`Self::begin_upload`] rejects for byte or entry pressure, before reclamation. This
    /// neither reserves resources nor guarantees admission. The coordinator must exclude competing
    /// admissions during reclamation until the full reservation is claimed or the attempt ends.
    pub fn check_reclamation(&self, key: Key, body_bytes: u64) -> Result<(), Failure> {
        self.check_upload_size_and_conflict(key, body_bytes)?;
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
        if let Some(old) = self.named_entry(entry.key) {
            self.retire(old);
        }
        self.entries[upload.entry.slot].state = EntryState::Live;
        self.append_publication(upload.entry.slot);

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

        self.release_stored_entry(handle.slot);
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
            self.release_stored_entry(entry_slot);
        }
        Ok(())
    }

    /// Hides the observed incarnation without settling its name, pins or charge. A result for
    /// an already replaced version cannot change the replacement.
    pub fn confirmed_corrupt(&mut self, handle: EntryId) {
        self.advance();
        if let Some(entry) = self.entries.get_mut(handle.slot)
            && entry.generation == handle.generation
            && entry.state == EntryState::Live
        {
            entry.state = EntryState::Corrupt;
        }
    }

    /// Starts the sole eviction traversal at the oldest live or named corrupt entry.
    /// The coordinator must keep other traversals from resetting it mid-admission.
    pub fn start_eviction_scan(&mut self) {
        self.eviction_next = self.oldest;
    }

    /// Reports whether another named entry remains to be examined in this traversal.
    pub fn eviction_scan_has_more(&self) -> bool {
        self.eviction_next.is_some()
    }

    /// Advances by one named entry, including pinned or corrupt values, without wrapping.
    /// The caller must select only unpinned, unfenced entries and immediately claim the namespace.
    /// Retiring the next entry between turns advances this traversal before its slot can be reused.
    pub fn next_eviction_entry(&mut self) -> Option<EntryDescription> {
        let slot = self.eviction_next?;
        self.advance();
        let entry = self.entries[slot];
        self.eviction_next = entry.newer;
        Some(entry.describe(slot))
    }

    /// Applies successful unlink of an unpinned live or corrupt value before another same-key
    /// namespace operation. A failed unlink must not call this transition or release the charge.
    pub fn evicted(&mut self, handle: EntryId) -> Result<(), Failure> {
        self.advance();
        let entry = self.entries.get(handle.slot).ok_or(Failure::Stale)?;
        if entry.generation != handle.generation
            || !matches!(entry.state, EntryState::Live | EntryState::Corrupt)
        {
            return Err(Failure::Stale);
        }
        if entry.reader_count != 0 {
            return Err(Failure::State);
        }

        self.retire(handle);
        Ok(())
    }

    fn check_upload_size_and_conflict(&self, key: Key, body_bytes: u64) -> Result<(), Failure> {
        if body_bytes > OBJECT_BYTES_MAX {
            return Err(Failure::Oversize);
        }

        // Admission pairs each private entry with an upload until publication or discard.
        for upload in self.uploads() {
            let entry = self
                .entry(upload.entry)
                .expect("active upload retains its entry incarnation");
            assert_eq!(entry.state, EntryState::Private);
            if entry.value.key == key {
                return Err(Failure::Busy);
            }
        }
        Ok(())
    }

    fn available_upload(&self) -> Option<usize> {
        self.uploads
            .iter()
            .position(|upload| upload.state == UploadState::Free && upload.generation != u64::MAX)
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

    fn append_publication(&mut self, slot: usize) {
        self.entries[slot].older = self.newest;
        if let Some(newest) = self.newest {
            self.entries[newest].newer = Some(slot);
        } else {
            self.oldest = Some(slot);
        }
        self.newest = Some(slot);
    }

    /// Retires a validated live or corrupt entry after its pathname has been unlinked or replaced.
    fn retire(&mut self, handle: EntryId) {
        let slot = handle.slot;
        let older = self.entries[slot].older.take();
        let newer = self.entries[slot].newer.take();
        if let Some(older) = older {
            self.entries[older].newer = newer;
        } else {
            self.oldest = newer;
        }
        if let Some(newer) = newer {
            self.entries[newer].older = older;
        } else {
            self.newest = older;
        }
        if self.eviction_next == Some(slot) {
            self.eviction_next = newer;
        }

        self.entries[slot].state = EntryState::Retired;
        if self.entries[slot].reader_count == 0 {
            self.release_stored_entry(slot);
        }
    }

    /// The slot must hold an unlinked retired entry with no pins, or a garbage entry whose
    /// physical cleanup is settled.
    fn release_stored_entry(&mut self, slot: usize) {
        self.stored_bytes -= self.entries[slot].body_bytes + ENVELOPE_BYTES;
        self.entries[slot].state = EntryState::Free;
    }
}
