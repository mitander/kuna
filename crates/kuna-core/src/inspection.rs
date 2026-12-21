//! Bounded Core inspection pages, separate from connection capture and transport encoding.
//!
//! Each page is a separate capture of current Core metadata with sensitive data omitted. Records
//! are copies, not references to Core's pools. A page cannot authorize changes or restore state.

use serde::Serialize;

use crate::{Core, EntryId, EntryState, Failure, RequestId, UploadState};

/// Maximum entry, upload or reader records of each kind on one inspection page.
pub const PAGE_RECORDS: usize = 16;

/// Redacted entry-slot state. Leftover length in a free slot is uncharged.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct EntryView {
    /// Reusable pool position, not a stable identity.
    pub slot: usize,
    /// Generation when the slot was observed.
    pub generation: u64,
    /// Visibility and charge classification.
    pub state: EntryState,
    /// Declared payload length, excluding the envelope.
    pub body_bytes: u64,
    /// Pins keeping this entry charged.
    pub reader_count: u32,
}

/// Active upload state, kept at its pool position in the page's transfer array.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct UploadView {
    /// Upload generation at this pool position.
    pub generation: u64,
    /// Acknowledged upload phase, not an outstanding I/O outcome.
    pub state: UploadState,
    /// Request identity issued at admission, separate from the pool slot and generation.
    pub request_id: RequestId,
    /// Private entry retaining the upload's reservation.
    pub entry: EntryId,
    /// Applied sequential body bytes, including prefixes before failure but excluding pending I/O.
    pub written_bytes: u64,
}

/// An active Core pin. It doesn't prove that a file is open or that a response finished sending.
/// The `active` field stays true for schema compatibility.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct ReaderView {
    /// Reader generation at this pool position.
    pub generation: u64,
    /// Always true for a present reader observation.
    pub active: bool,
    /// Request identity issued at admission, separate from the pool slot and generation.
    pub request_id: RequestId,
    /// Entry kept charged by this pin, including after replacement.
    pub entry: EntryId,
}

/// A bounded, redacted Core page. Transfer arrays preserve pool positions, including empty slots.
/// Discard a combined view if event positions differ. Matching positions are evidence of an
/// unchanged view only for pages from the same Core instance before the counter saturates.
/// `transfers_truncated` flags a pool beyond the page limit, not a count of omitted active transfers.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct CoreSnapshot {
    /// Version of the redacted Core schema.
    pub schema_version: u32,
    /// In-process event counter. Rejected attempts can advance it without changing ownership.
    /// It saturates and does not survive a restart.
    pub event_position: u64,
    /// Full body-plus-envelope reservations for private uploads.
    pub reserved_bytes: u64,
    /// Body-plus-envelope charges for live, named corrupt, retired and garbage entries.
    pub stored_bytes: u64,
    /// Validated logical byte budget, not physical device space.
    pub disk_bytes_max: u64,
    /// Rejected admission attempts, including retries. The counter saturates.
    pub admission_rejection_count: u64,
    /// Rejected stale write notifications. The counter saturates.
    pub stale_count: u64,
    /// Static reason for the last admission rejection.
    pub last_admission_failure: Option<Failure>,
    /// Active uploads in the first `PAGE_RECORDS` pool slots.
    pub uploads: [Option<UploadView>; PAGE_RECORDS],
    /// Active readers in the first `PAGE_RECORDS` pool slots.
    pub readers: [Option<ReaderView>; PAGE_RECORDS],
    /// Entry slots starting at the requested page position, including free slots.
    pub entries: [Option<EntryView>; PAGE_RECORDS],
    /// Start position of the next entry page, if any.
    pub next_slot: Option<usize>,
    /// Whether either transfer pool exceeds the observation bound.
    pub transfers_truncated: bool,
}

impl Core {
    /// Captures up to [`PAGE_RECORDS`] per kind without changing Core or exposing sensitive data.
    /// This bounded page neither describes the whole store nor supports restoring it.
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
                || self.readers.len() > PAGE_RECORDS,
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

        for (slot, reader) in self.readers.iter().take(PAGE_RECORDS).enumerate() {
            if reader.is_active {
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
}

#[cfg(test)]
mod tests {
    use crate::{Config, Core, Key};

    #[test]
    fn unit_pages_bound_entries_and_transfers_without_mutation() {
        const TRANSFER_COUNT: usize = 17;
        let mut state = Core::new(Config {
            disk_bytes_max: 4096,
            entries_max: 2 * TRANSFER_COUNT,
            uploads_max: TRANSFER_COUNT,
            readers_max: TRANSFER_COUNT,
        })
        .unwrap();

        for index in 0..TRANSFER_COUNT {
            let mut key_bytes = [b'0'; 64];
            key_bytes[..2].copy_from_slice(format!("{index:02x}").as_bytes());
            let key = Key::object(&key_bytes).unwrap();

            let upload = state.begin_upload(key, 1).unwrap();
            state.wrote(upload, 0, 1).unwrap();
            state
                .seal(upload, [u8::try_from(index).unwrap(); 32])
                .unwrap();
            state.start_publish(upload).unwrap();
            state.published(upload).unwrap();
            state.begin_read(key).unwrap().unwrap();
            state.begin_upload(key, 1).unwrap();
        }

        let authoritative = state.clone();
        for (start, count, next) in [
            (0, 16, Some(16)),
            (16, 16, Some(32)),
            (32, 2, None),
            (34, 0, None),
            (usize::MAX, 0, None),
        ] {
            let page = state.inspect(start);
            assert_eq!(page.event_position, 119);
            assert_eq!((page.reserved_bytes, page.stored_bytes), (833, 833));
            assert_eq!(page.entries.iter().flatten().count(), count);
            assert_eq!(page.next_slot, next);
            if count != 0 {
                assert_eq!(page.entries[0].unwrap().slot, start);
            }
            assert_eq!(page.uploads.iter().flatten().count(), 16);
            assert_eq!(page.readers.iter().flatten().count(), 16);
            assert!(page.transfers_truncated);
        }
        assert_eq!(state, authoritative);
    }
}
