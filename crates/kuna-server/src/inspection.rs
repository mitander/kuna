//! Versioned inspection records without paths, keys or payloads, independent of transport.
//!
//! The metadata owner captures state without applying transitions in between. A later page is a
//! separate observation. Adapters send these records through the bounded diagnostic encoder.
//! A capture or copied identity cannot authorize changes or restore process state.
//! Core owns its page records and limits. This module adds connection and process facts.

use kuna_core::{ReaderId, UploadId, inspection::CoreSnapshot};
use kuna_engine::inspection::EngineSnapshot;
use serde::Serialize;

/// Fixed connection slots shared by the worker-driven adapter and its observation array.
pub(super) const CONNECTION_COUNT: usize = 16;

/// Largest serialized HTTP capture, excluding response headers.
pub(super) const CAPTURE_BYTES_MAX: usize = 16 * 1024;

/// Stable tags for reporting request phases. They do not carry the runtime phase's state.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum ConnectionPhase {
    Headers,
    Upload,
    Verify,
    Send,
    Response,
}

/// One active connection's phase and resource identities, with sensitive data removed.
/// Byte progress counts acknowledged upload bytes, verified bytes or file reads, not bytes sent.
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

/// Schema version 4 with key-local conflict owners and reader identities. After an applied
/// transition, the caller supplies process facts, counters and a Core page. Failure tags must be
/// static, never formatted OS errors or user input. Allocation counters total Rust allocation
/// requests, not live heap or resident memory.
#[derive(Serialize)]
pub(super) struct Capture<'a> {
    pub(super) schema_version: u32,
    pub(super) process_id: u32,
    pub(super) adapter_event_position: u64,
    pub(super) core: CoreSnapshot,
    pub(super) engine: EngineSnapshot,
    pub(super) connections: &'a [Option<ConnectionView>; CONNECTION_COUNT],
    pub(super) file_io_queue_depth: u32,
    pub(super) io_failure_count: u64,
    pub(super) last_io_failure: Option<&'static str>,
    pub(super) application_allocations: u64,
    pub(super) application_allocated_bytes: u64,
    pub(super) file_io_concurrency_max: u32,
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use kuna_core::{Config, Core, Failure, Key};

    use super::*;
    use crate::diagnostic::encode;

    #[test]
    fn unit_operation_labels_preserve_literal_wire_spelling() {
        use kuna_engine::inspection::OperationKind;

        // Literal labels keep the expected wire spelling independent of the serializer.
        let mut output = [0; 32];
        for (kind, expected) in [
            (OperationKind::Setup, b"\"setup\"".as_slice()),
            (OperationKind::Publish, b"\"publish\""),
            (OperationKind::Cleanup, b"\"cleanup\""),
            (OperationKind::ReadOpen, b"\"read_open\""),
            (OperationKind::Verify, b"\"verify\""),
            (OperationKind::Stream, b"\"stream\""),
            (OperationKind::Evict, b"\"evict\""),
            (OperationKind::Close, b"\"close\""),
        ] {
            assert_eq!(encode(&mut output, &kind).unwrap(), expected);
        }
    }

    #[test]
    fn unit_pending_read_inspection_has_literal_redacted_ownership_and_does_not_mutate() {
        let mut state =
            kuna_engine::Engine::new(Config::standard(1024), kuna_engine::Limits::default())
                .unwrap();
        let key = Key::object(&[b'a'; 64]).unwrap();
        state.recover_value(key, 3, [7; 32]).unwrap();
        let job = state.prepare_read::<()>(key).unwrap().unwrap();
        let core_before = state.inspect(0);
        let engine_before = state.operations();

        // Literal fields catch leaked value facts and changes in identity/namespace spelling.
        let expected = concat!(
            r#"{"schema_version":4,"#,
            r#""operations_max":8,"available":7,"retired":0,"#,
            r#""preparing":1,"queued":0,"executing":0,"awaiting_application":0,"#,
            r#""namespace_owners":[{"read_open":{"slot":0,"generation":1}},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""buffers_max":8,"buffers_available":8,"pressure_admission":null,"#,
            r#""operations":[{"operation":{"slot":0,"generation":1},"#,
            r#""request":2,"upload":null,"reader":{"slot":0,"generation":1},"#,
            r#""kind":"read_open","entry":{"slot":0,"generation":1},"#,
            r#""phase":"preparing","offset_bytes":0,"count_bytes":0},"#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null]}"
        )
        .as_bytes();
        let mut output = [0; CAPTURE_BYTES_MAX];
        assert_eq!(encode(&mut output, &state.operations()).unwrap(), expected);
        assert_eq!(state.inspect(0), core_before);
        assert_eq!(state.operations(), engine_before);
        state.rollback_read(job).unwrap();
    }

    #[test]
    fn unit_pressure_admission_capture_reports_ownership_without_keys_or_mutation() {
        let mut state =
            kuna_engine::Engine::new(Config::standard(1024), kuna_engine::Limits::default())
                .unwrap();
        let key = Key::object(&[b'a'; 64]).unwrap();
        let owner = state.prepare_admission(key, 19).unwrap();
        let before = state.inspect(0);
        let operations_before = state.operations();
        let mut output = [0; CAPTURE_BYTES_MAX];
        let view = state.operations().pressure_admission.unwrap();
        let expected = concat!(
            r#"{"admission":1,"body_bytes":19,"scan_remaining":256,"#,
            r#""pending":null,"is_cancelled":false}"#,
        )
        .as_bytes();
        assert_eq!(encode(&mut output, &view).unwrap(), expected);
        assert_eq!(state.inspect(0), before);
        assert_eq!(state.operations(), operations_before);
        state.cancel_admission(owner).unwrap();
    }

    #[test]
    fn unit_capture_preserves_literal_schema_within_http_budget() {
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
            schema_version: 4,
            process_id: 17,
            adapter_event_position: 18,
            core: state.inspect(0),
            engine: EngineSnapshot {
                schema_version: 4,
                operations_max: 8,
                available: 8,
                retired: 0,
                preparing: 0,
                queued: 0,
                executing: 0,
                awaiting_application: 0,
                namespace_owners: [None; 16],
                buffers_max: 8,
                buffers_available: 8,
                pressure_admission: None,
                operations: [None; 16],
            },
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
            r#"{"schema_version":4,"process_id":17,"adapter_event_position":18,"#,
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
            r#""engine":{"schema_version":4,"#,
            r#""operations_max":8,"available":8,"retired":0,"#,
            r#""preparing":0,"queued":0,"executing":0,"awaiting_application":0,"#,
            r#""namespace_owners":["#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null],",
            r#""buffers_max":8,"buffers_available":8,"pressure_admission":null,"#,
            r#""operations":["#,
            "null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null]},",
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
        assert_eq!(encode(&mut output, &capture).unwrap(), expected);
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
}
