//! Bounded, redacted Core observations, independent of connection capture and transport encoding.
//!
//! Pages observe one applied transition boundary. They neither authorize mutation nor restore state.
//! Records are copied values, never references to authoritative pools.

use serde::Serialize;

use crate::{EntryId, EntryState, Failure, RequestId, UploadState};

/// Maximum entry, upload or reader records of each kind on one inspection page.
pub const PAGE_RECORDS: usize = 16;

/// Redacted entry-slot observation, including free slots whose obsolete length is not a charge.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct EntryView {
    /// Reusable pool position, not a stable identity.
    pub slot: usize,
    /// Incarnation at the observation boundary.
    pub generation: u64,
    /// Visibility and charge classification.
    pub state: EntryState,
    /// Declared payload length, excluding the envelope.
    pub body_bytes: u64,
    /// Pins retaining this incarnation.
    pub reader_count: u32,
}

/// Active upload observation placed at its original pool position in the page's transfer array.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct UploadView {
    /// Upload incarnation at this pool position.
    pub generation: u64,
    /// Acknowledged upload phase, not an outstanding I/O outcome.
    pub state: UploadState,
    /// Admission identity, distinct from the pool incarnation.
    pub request_id: RequestId,
    /// Private entry retaining the upload's reservation.
    pub entry: EntryId,
    /// Acknowledged sequential body bytes, excluding pending or failed writes.
    pub written_bytes: u64,
}

/// Active core pin, not proof of an open descriptor or completed response transmission.
/// The redundant `active` field remains true for schema compatibility.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct ReaderView {
    /// Reader incarnation at this pool position.
    pub generation: u64,
    /// Always true for a present reader observation.
    pub active: bool,
    /// Admission identity, distinct from the pool incarnation.
    pub request_id: RequestId,
    /// Entry kept charged by this pin, including after replacement.
    pub entry: EntryId,
}

/// One bounded, redacted core page. Transfer arrays preserve pool slots, including vacant records.
/// Compare entry pages only at the same event position. `transfers_truncated` reports pool capacity
/// beyond the page bound, not the number of omitted active transfers.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct CoreSnapshot {
    /// Version of the redacted Core schema.
    pub schema_version: u32,
    /// Saturating in-process transition position, not a durable order.
    pub event_position: u64,
    /// Full body-plus-envelope reservations for private uploads.
    pub reserved_bytes: u64,
    /// Live, retired and garbage body-plus-envelope charges.
    pub stored_bytes: u64,
    /// Validated logical byte budget, not physical device space.
    pub disk_bytes_max: u64,
    /// Saturating rejected admission attempts, including retries.
    pub admission_rejection_count: u64,
    /// Saturating rejected stale write notifications.
    pub stale_count: u64,
    /// Last rejected admission's static classification.
    pub last_admission_failure: Option<Failure>,
    /// Active uploads in the first bounded pool positions.
    pub uploads: [Option<UploadView>; PAGE_RECORDS],
    /// Active readers in the first bounded pool positions.
    pub readers: [Option<ReaderView>; PAGE_RECORDS],
    /// Entry slots starting at the requested page position, including free slots.
    pub entries: [Option<EntryView>; PAGE_RECORDS],
    /// Start position of the next entry page, if any.
    pub next_slot: Option<usize>,
    /// Whether either transfer pool exceeds the observation bound.
    pub transfers_truncated: bool,
}

#[cfg(test)]
mod tests {
    use crate::{Config, Core, Key};

    #[test]
    fn unit_pages_bound_entries_and_transfers_without_mutation() {
        let mut state = Core::new(Config {
            disk_bytes_max: 4096,
            entries_max: 34,
            uploads_max: 17,
            readers_max: 17,
        })
        .unwrap();

        for index in 0..17 {
            let mut key_bytes = [b'0'; 64];
            key_bytes[..2].copy_from_slice(format!("{index:02x}").as_bytes());
            let key = Key::object(&key_bytes).unwrap();

            let upload = state.begin_upload(key, 1).unwrap();
            state.wrote(upload, 0, 1).unwrap();
            state.seal(upload, [index; 32]).unwrap();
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
