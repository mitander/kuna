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
    /// Reading a request head or waiting to start servicing it.
    Headers,
    /// Receiving, writing, or publishing an upload.
    Upload,
    /// Checking a pinned value's digest before download.
    Verify,
    /// Streaming a verified value.
    Send,
    /// Sending a buffered reply.
    Response,
}

/// One active connection's phase and resource identities, with sensitive data removed.
/// Byte progress counts acknowledged upload bytes, verified bytes or file reads, not bytes sent.
/// Responses retain the prior phase's progress. Deadlines are absolute milliseconds since startup.
#[derive(Clone, Copy, Serialize)]
pub(super) struct ConnectionView {
    /// Reusable adapter slot index, not an operation identity.
    pub(super) slot: usize,
    /// Redacted phase label for the observed request.
    pub(super) phase: ConnectionPhase,
    /// Upload incarnation when this phase exposes one.
    pub(super) upload: Option<UploadId>,
    /// Reader incarnation when this phase exposes one.
    pub(super) reader: Option<ReaderId>,
    /// Applied progress for the current request path, not worker-owned pending bytes.
    pub(super) transferred_bytes: u64,
    /// Absolute expiry in milliseconds since server startup.
    pub(super) deadline_ms: u64,
}

/// Serving eligibility at the applied capture boundary, not a prediction of individual I/O.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum Readiness {
    /// Data admission is open with capacity for new work.
    Ready,
    /// Data slots, operation credits or transfer buffers are exhausted.
    Saturated,
    /// Descriptors still need close preparation.
    Degraded,
    /// The driver is settling work without accepting new data requests.
    Draining,
}

impl Readiness {
    /// Classifies only applied serving facts. Historical I/O failures and the instantaneous worker
    /// state are not health probes. Draining takes precedence over recoverable resource pressure.
    pub(super) fn classify(
        draining: bool,
        close_debt: usize,
        connections_used: usize,
        operations: &EngineSnapshot,
    ) -> Self {
        if draining {
            Self::Draining
        } else if close_debt != 0 {
            Self::Degraded
        } else if connections_used == CONNECTION_COUNT
            || operations.available == 0
            || operations.buffers_available == 0
        {
            Self::Saturated
        } else {
            Self::Ready
        }
    }
}

/// Bounded operator admission facts. Operator slots never own data credits or file resources.
#[derive(Clone, Copy, Serialize)]
pub(super) struct OperatorView {
    /// Fixed capacity of the separate inspection listener.
    pub(super) connections_max: usize,
    /// Operator slots holding requests at capture time.
    pub(super) connections_used: usize,
    /// Lifetime allowed for one operator request, in milliseconds.
    pub(super) request_lifetime_ms: u64,
    /// Cumulative operator admissions rejected for lack of an available slot.
    pub(super) rejected_count: u64,
}

/// Schema version 4 with key-local conflict owners and reader identities. After an applied
/// transition, the caller supplies process facts, counters and a Core page. Failure tags must be
/// static, never formatted OS errors or user input. Allocation counters total Rust allocation
/// requests, not live heap or resident memory.
#[derive(Serialize)]
pub(super) struct Capture<'a> {
    /// Version of the serialized capture layout.
    pub(super) schema_version: u32,
    /// Process identity of the serving instance.
    pub(super) process_id: u32,
    /// Adapter event counter sampled with the capture.
    pub(super) adapter_event_position: u64,
    /// Readiness reported at capture time.
    pub(super) readiness: Readiness,
    /// Whether the driver is accepting data connections.
    pub(super) data_admission_open: bool,
    /// Number of descriptors still awaiting close preparation.
    pub(super) close_debt: usize,
    /// Operator listener summary, if enabled.
    pub(super) operator: Option<OperatorView>,
    /// Core metadata and accounting snapshot.
    pub(super) core: CoreSnapshot,
    /// Engine operation and ownership snapshot.
    pub(super) engine: EngineSnapshot,
    /// Data requests by adapter slot. Empty slots remain null.
    pub(super) connections: &'a [Option<ConnectionView>; CONNECTION_COUNT],
    /// Operations recorded as queued by Engine, not a channel length sample.
    pub(super) file_io_queue_depth: u32,
    /// Cumulative I/O failures recorded by the adapter.
    pub(super) io_failure_count: u64,
    /// Static tag for the most recent recorded failure, if any.
    pub(super) last_io_failure: Option<&'static str>,
    /// Number of allocations reported by the application meter.
    pub(super) application_allocations: u64,
    /// Byte total reported by the application allocation meter.
    pub(super) application_allocated_bytes: u64,
    /// Configured maximum worker concurrency.
    pub(super) file_io_concurrency_max: u32,
}

#[cfg(test)]
mod tests {
    use kuna_core::{Config, Core, Failure, Key};

    use super::*;
    use crate::diagnostic::encode;

    #[test]
    fn unit_readiness_distinguishes_admission_pressure_debt_and_drain() {
        let engine =
            kuna_engine::Engine::new(Config::standard(1024), kuna_engine::Limits::default())
                .unwrap();
        let mut operations = engine.operations();
        assert_eq!(
            Readiness::classify(false, 0, 0, &operations),
            Readiness::Ready
        );
        assert_eq!(
            Readiness::classify(false, 0, 16, &operations),
            Readiness::Saturated
        );
        operations.available = 0;
        assert_eq!(
            Readiness::classify(false, 0, 0, &operations),
            Readiness::Saturated
        );
        operations.available = 8;
        operations.buffers_available = 0;
        assert_eq!(
            Readiness::classify(false, 0, 0, &operations),
            Readiness::Saturated
        );
        assert_eq!(
            Readiness::classify(false, 1, 16, &operations),
            Readiness::Degraded
        );
        assert_eq!(
            Readiness::classify(true, 1, 16, &operations),
            Readiness::Draining
        );
    }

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
        let expected: serde_json::Value =
            serde_json::from_str(include_str!("fixtures/pending_read.json")).unwrap();
        let mut output = [0; CAPTURE_BYTES_MAX];
        let actual: serde_json::Value =
            serde_json::from_slice(encode(&mut output, &state.operations()).unwrap()).unwrap();
        assert_eq!(actual, expected);
        assert_eq!(state.inspect(0), core_before);
        assert_eq!(state.operations(), engine_before);
        state.rollback_read(job).unwrap();
    }

    #[test]
    fn unit_pressure_admission_capture_reports_ownership_without_keys_or_mutation() {
        let mut state =
            kuna_engine::Engine::new(Config::standard(67), kuna_engine::Limits::default()).unwrap();
        let key = Key::object(&[b'a'; 64]).unwrap();
        state.recover_value(Key::Probe, 19, [7; 32]).unwrap();
        let kuna_engine::AdmissionStart::Reclaim(owner) = state.begin_admission(key, 19).unwrap()
        else {
            panic!("the full store must start reclamation");
        };
        let before = state.inspect(0);
        let operations_before = state.operations();
        let mut output = [0; CAPTURE_BYTES_MAX];
        let view = state.operations().pressure_admission.unwrap();
        let expected = serde_json::json!({
            "admission": 1,
            "body_bytes": 19,
            "scan_remaining": 256,
            "pending": null,
            "is_cancelled": false
        });
        let actual: serde_json::Value =
            serde_json::from_slice(encode(&mut output, &view).unwrap()).unwrap();
        assert_eq!(actual, expected);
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
            readiness: Readiness::Ready,
            data_admission_open: true,
            close_debt: 0,
            operator: None,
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

        // Complete literal fields catch exposed keys, digests or new fields. JSON object order
        // and whitespace are not schema promises. The encoder still has to fit the HTTP budget.
        let expected: serde_json::Value =
            serde_json::from_str(include_str!("fixtures/capture.json")).unwrap();
        let mut output = [0; CAPTURE_BYTES_MAX];
        let actual: serde_json::Value =
            serde_json::from_slice(encode(&mut output, &capture).unwrap()).unwrap();
        assert_eq!(actual, expected);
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
