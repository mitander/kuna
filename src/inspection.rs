//! Transport-independent, versioned observations. These records contain no paths, keys or payloads.
//!
//! The metadata owner gathers one coherent capture without intervening transitions. A later page
//! is a separate observation. Adapters transport these records through the bounded diagnostic
//! encoder. Neither a capture nor a copied identity authorizes mutation or restores process state.
//! Fields are crate-internal construction inputs, never references to authoritative pool records.

use serde::Serialize;

use crate::core::{EntryId, EntryState, Failure, ReaderId, RequestId, UploadId, UploadState};

/// Maximum entry, upload or reader records of each kind on one inspection page.
pub(super) const PAGE_RECORDS: usize = 16;

/// Fixed connection slots shared by the synchronous adapter and its observation array.
pub(super) const CONNECTION_COUNT: usize = 16;

/// Largest serialized HTTP capture, excluding response headers.
pub(super) const CAPTURE_BYTES_MAX: usize = 16 * 1024;

/// Redacted entry-slot observation, including free slots whose obsolete length is not a charge.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub(super) struct EntryView {
    pub(super) slot: usize,
    pub(super) generation: u64,
    pub(super) state: EntryState,
    pub(super) body_bytes: u64,
    pub(super) reader_count: u32,
}

/// Active upload observation placed at its original pool position in the page's transfer array.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub(super) struct UploadView {
    pub(super) generation: u64,
    pub(super) state: UploadState,
    pub(super) request_id: RequestId,
    pub(super) entry: EntryId,
    pub(super) written_bytes: u64,
}

/// Active core pin, not proof of an open descriptor or completed response transmission.
/// The redundant `active` field remains true for schema compatibility.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub(super) struct ReaderView {
    pub(super) generation: u64,
    pub(super) active: bool,
    pub(super) request_id: RequestId,
    pub(super) entry: EntryId,
}

/// One bounded, redacted core page. Transfer arrays preserve pool slots, including vacant records.
/// Compare entry pages only at the same event position. `transfers_truncated` reports pool capacity
/// beyond the page bound, not the number of omitted active transfers.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub(super) struct CoreSnapshot {
    pub(super) schema_version: u32,
    pub(super) event_position: u64,
    pub(super) reserved_bytes: u64,
    pub(super) stored_bytes: u64,
    pub(super) disk_bytes_max: u64,
    pub(super) admission_rejection_count: u64,
    pub(super) stale_count: u64,
    pub(super) last_admission_failure: Option<Failure>,
    pub(super) uploads: [Option<UploadView>; PAGE_RECORDS],
    pub(super) readers: [Option<ReaderView>; PAGE_RECORDS],
    pub(super) entries: [Option<EntryView>; PAGE_RECORDS],
    pub(super) next_slot: Option<usize>,
    pub(super) transfers_truncated: bool,
}

/// Stable observation tags. Runtime request phases project into these without sharing their state.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum ConnectionPhase {
    Headers,
    Upload,
    Verify,
    Send,
    Response,
}

/// Redacted request phase and logical owners projected from one active connection.
/// Byte progress means upload acknowledgments, verified bytes or file reads, not socket delivery.
/// Responses retain the prior phase's progress. Deadlines are absolute milliseconds since startup.
#[derive(Clone, Copy, Serialize)]
pub(super) struct ConnectionView {
    pub(super) slot: usize,
    pub(super) phase: ConnectionPhase,
    pub(super) upload: Option<UploadId>,
    pub(super) reader: Option<ReaderId>,
    pub(super) transferred_bytes: u64,
    pub(super) deadline_ms: u64,
}

/// Complete schema version 1. The caller supplies process/counter facts and an applied-state page.
/// Failure tags must be static classifications, never formatted OS errors or user input.
/// Allocation counters are cumulative Rust requests, not live heap or resident-memory measurements.
#[derive(Serialize)]
pub(super) struct Capture<'a> {
    pub(super) schema_version: u32,
    pub(super) process_id: u32,
    pub(super) adapter_event_position: u64,
    pub(super) core: CoreSnapshot,
    pub(super) connections: &'a [Option<ConnectionView>; CONNECTION_COUNT],
    pub(super) file_io_queue_depth: u32,
    pub(super) io_failure_count: u64,
    pub(super) last_io_failure: Option<&'static str>,
    pub(super) application_allocations: u64,
    pub(super) application_allocated_bytes: u64,
    pub(super) file_io_concurrency_max: u32,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        core::{Config, Core, Key},
        diagnostic::encode,
    };

    #[test]
    fn unit_capture_preserves_literal_schema_and_buffer_failures() {
        let mut state = Core::new(Config {
            disk_bytes_max: 1024,
            entries_max: 3,
            uploads_max: 2,
            readers_max: 2,
        })
        .unwrap();

        let first_key = Key::object(&[b'a'; 64]).unwrap();
        let second_key = Key::object(&[b'b'; 64]).unwrap();
        let published = state.begin_upload(first_key, 3).unwrap();
        state.wrote(published, 0, 3).unwrap();
        state.seal(published, [7; 32]).unwrap();
        state.start_publish(published).unwrap();
        state.published(published).unwrap();

        let reader = state.begin_read(first_key).unwrap().unwrap();
        let upload = state.begin_upload(second_key, 2).unwrap();
        state.wrote(upload, 0, 1).unwrap();

        assert_eq!(state.begin_upload(second_key, 2), Err(Failure::Busy));
        assert!(!state.wrote(published, 0, 3).unwrap());

        let authoritative = state.clone();
        let mut connections = [None; CONNECTION_COUNT];
        connections[0] = Some(ConnectionView {
            slot: 0,
            phase: ConnectionPhase::Upload,
            upload: Some(upload),
            reader: None,
            transferred_bytes: 1,
            deadline_ms: 42,
        });
        connections[1] = Some(ConnectionView {
            slot: 1,
            phase: ConnectionPhase::Send,
            upload: None,
            reader: Some(reader),
            transferred_bytes: 0,
            deadline_ms: 43,
        });
        let capture = Capture {
            schema_version: 1,
            process_id: 17,
            adapter_event_position: 18,
            core: state.inspect(0),
            connections: &connections,
            file_io_queue_depth: 0,
            io_failure_count: 1,
            last_io_failure: Some("Io"),
            application_allocations: 19,
            application_allocated_bytes: 20,
            file_io_concurrency_max: 1,
        };

        // Literal bytes also catch accidentally exposed keys, digests or new record fields.
        let expected = concat!(
            r#"{"schema_version":1,"process_id":17,"adapter_event_position":18,"#,
            r#""core":{"schema_version":1,"event_position":10,"#,
            r#""reserved_bytes":50,"stored_bytes":51,"disk_bytes_max":1024,"#,
            r#""admission_rejection_count":1,"stale_count":1,"last_admission_failure":"Busy","#,
            r#""uploads":[{"generation":2,"state":"receiving","request_id":3,"#,
            r#""entry":{"slot":1,"generation":1},"written_bytes":1},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""readers":[{"generation":1,"active":true,"request_id":2,"#,
            r#""entry":{"slot":0,"generation":1}},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""entries":[{"slot":0,"generation":1,"state":"live","#,
            r#""body_bytes":3,"reader_count":1},"#,
            r#"{"slot":1,"generation":1,"state":"private","body_bytes":2,"reader_count":0},"#,
            r#"{"slot":2,"generation":0,"state":"free","body_bytes":0,"reader_count":0},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""next_slot":null,"transfers_truncated":false},"#,
            r#""connections":[{"slot":0,"phase":"upload","upload":{"slot":0,"generation":2},"#,
            r#""reader":null,"transferred_bytes":1,"deadline_ms":42},"#,
            r#"{"slot":1,"phase":"send","upload":null,"reader":{"slot":0,"generation":1},"#,
            r#""transferred_bytes":0,"deadline_ms":43},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""file_io_queue_depth":0,"io_failure_count":1,"last_io_failure":"Io","#,
            r#""application_allocations":19,"application_allocated_bytes":20,"#,
            r#""file_io_concurrency_max":1}"#,
        )
        .as_bytes();

        let mut output = [0; CAPTURE_BYTES_MAX];
        for capacity in 0..=expected.len() + 1 {
            let result = encode(&mut output[..capacity], &capture);
            if capacity < expected.len() {
                assert!(result.is_err(), "partial capture succeeded at {capacity}");
            } else {
                assert_eq!(result.unwrap(), expected);
            }
        }
        assert_eq!(state, authoritative);

        for (phase, expected) in [
            (ConnectionPhase::Headers, b"\"headers\"".as_slice()),
            (ConnectionPhase::Upload, b"\"upload\"".as_slice()),
            (ConnectionPhase::Verify, b"\"verify\"".as_slice()),
            (ConnectionPhase::Send, b"\"send\"".as_slice()),
            (ConnectionPhase::Response, b"\"response\"".as_slice()),
        ] {
            assert_eq!(encode(&mut output, &phase).unwrap(), expected);
        }
    }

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
