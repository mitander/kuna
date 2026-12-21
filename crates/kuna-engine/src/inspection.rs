//! Snapshots show the operation phases and credit counts Engine has recorded. If a worker finishes
//! before Engine processes its start notification, the job still appears as `queued`.
//!
//! Snapshots have a fixed size and omit keys, paths and payloads. The copied records can't restore
//! an operation or release its resources.

use kuna_core::{EntryId, ReaderId, RequestId, UploadId};
use serde::Serialize;

use crate::{
    AdmissionId, Engine, OPERATIONS_MAX, OperationId,
    lifecycle::UploadKind,
    operation::{Phase, Work},
    read::{ReadChunkKind, ReadKind},
};

/// Applied coordination phase, independent of the executor's physical scheduling.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationPhase {
    /// A credit and any required buffer are claimed, but no executor owns the job yet.
    Preparing,
    /// Submission succeeded, retaining the same resources and credit.
    Queued,
    /// The owner applied the executor's start notification.
    Executing,
    /// A known physical result awaits metadata application and resource return.
    AwaitingApplication,
}

/// One key's conflict owner, retained through physical result and metadata application.
/// The operation's retained entry identifies the key internally. Keys are never serialized.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum NamespaceOwner {
    /// An owned publication, including an unknown or unapplied outcome.
    Publication(OperationId),
    /// A pinned read whose file-open result has not been applied.
    ReadOpen(OperationId),
    /// A selected victim whose unlink result has not been applied.
    Eviction(OperationId),
    /// A private descriptor close fences its key under the ordering required by
    /// [`Engine::prepare_close`]. A read close retains its pin without fencing the key.
    Close(OperationId),
}

/// Redacted disk-operation label. Runtime transitions use their own operation-specific kinds.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationKind {
    /// Create and initialize a private file.
    Setup,
    /// Write a sealed envelope and replace the visible name.
    Publish,
    /// Unlink an abandoned private file.
    Cleanup,
    /// Open a pinned complete value and validate its envelope.
    ReadOpen,
    /// Hash one bounded body chunk before permitting HTTP success.
    Verify,
    /// Read one bounded chunk from a verified descriptor.
    Stream,
    /// Unlink an unpinned live or named corrupt value.
    Evict,
    /// Close a descriptor before releasing its pin or permitting private cleanup.
    Close,
}

/// One bounded disk-operation observation. Identities are generation checked, not ownership tokens.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct OperationView {
    /// Identifies this use of an operation slot.
    pub operation: OperationId,
    /// Admitted request, even after cancellation. Absent for cleanup, eviction and close.
    pub request: Option<RequestId>,
    /// Original upload incarnation for setup, writes and publication. Absent during close.
    pub upload: Option<UploadId>,
    /// Original read pin, including cancelled work and read close, but not private close.
    pub reader: Option<ReaderId>,
    /// Operation kind, including descriptor close. Only private body writes use null.
    pub kind: Option<OperationKind>,
    /// Identifies the entry whose charge this operation protects.
    pub entry: EntryId,
    /// Last coordination phase applied by the owner.
    pub phase: OperationPhase,
    /// Sequential body offset at issue time.
    pub offset_bytes: u64,
    /// Offered bytes in the owned fixed buffer.
    pub count_bytes: usize,
}

/// Redacted pressure-admission owner. A pending unlink retains this owner after cancellation.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct AdmissionView {
    /// Identifies this incarnation of the single pressure owner.
    pub admission: AdmissionId,
    /// Full requested body, excluding the envelope. No body bytes are included.
    pub body_bytes: u64,
    /// Maximum further visits to eviction candidates. The traversal can end sooner.
    pub scan_remaining: usize,
    /// Selected unlink awaiting rollback or result application.
    pub pending: Option<OperationId>,
    /// Request cancellation suppresses admission, not settlement of that unlink.
    pub is_cancelled: bool,
}

/// Version 4 credit/resource and key-local namespace ownership facts.
/// The six credit counts sum to operations_max. Available excludes preparing, queued, executing,
/// unapplied and retired records.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct EngineSnapshot {
    /// Version of these Engine records, separate from Core's and HTTP's schemas.
    pub schema_version: u32,
    /// Startup operation-credit count.
    pub operations_max: usize,
    /// Credits with no pending physical owner.
    pub available: usize,
    /// Free records permanently unavailable because their generation space is exhausted.
    pub retired: usize,
    /// Credits preparing submission.
    pub preparing: usize,
    /// Credits accepted by the executor.
    pub queued: usize,
    /// Credits whose execution start has been applied.
    pub executing: usize,
    /// Credits whose known completion has not yet been applied.
    pub awaiting_application: usize,
    /// Conflict owners indexed by operation slot. Null means that slot holds no namespace fence.
    /// At most `operations_max` keys are fenced. Private body writes, already-open read chunks
    /// and read closes do not fence keys.
    pub namespace_owners: [Option<NamespaceOwner>; OPERATIONS_MAX],
    /// Startup fixed-buffer count.
    pub buffers_max: usize,
    /// Buffers returned to the pool after rollback or full application.
    pub buffers_available: usize,
    /// Single pressure owner, separate from physical operation credits. Keys remain redacted.
    pub pressure_admission: Option<AdmissionView>,
    /// Bounded active operation records. Empty slots are null, not omitted authority.
    pub operations: [Option<OperationView>; OPERATIONS_MAX],
}

impl Engine {
    /// Copies one coherent applied-state view without changing Core, resources or credit ownership.
    pub fn operations(&self) -> EngineSnapshot {
        let mut snapshot = EngineSnapshot {
            schema_version: 4,
            operations_max: self.limits.operations_max,
            available: 0,
            retired: 0,
            preparing: 0,
            queued: 0,
            executing: 0,
            awaiting_application: 0,
            namespace_owners: [None; OPERATIONS_MAX],
            buffers_max: self.limits.buffers_max,
            buffers_available: self
                .buffers
                .iter()
                .filter(|buffer| buffer.is_some())
                .count(),
            pressure_admission: self.admission.map(|admission| AdmissionView {
                admission: admission.id,
                body_bytes: admission.body_bytes,
                scan_remaining: admission.scan_remaining,
                pending: admission.pending,
                is_cancelled: admission.is_cancelled,
            }),
            operations: [None; OPERATIONS_MAX],
        };

        for (slot, operation) in self.operations.iter().enumerate() {
            let (work, phase) = match operation.phase {
                Phase::Free => {
                    if operation.generation == u64::MAX {
                        snapshot.retired += 1;
                    } else {
                        snapshot.available += 1;
                    }
                    continue;
                }
                Phase::Preparing(work) => {
                    snapshot.preparing += 1;
                    (work, OperationPhase::Preparing)
                }
                Phase::Queued(work) => {
                    snapshot.queued += 1;
                    (work, OperationPhase::Queued)
                }
                Phase::Executing(work) => {
                    snapshot.executing += 1;
                    (work, OperationPhase::Executing)
                }
                Phase::AwaitingApplication(work, _) => {
                    snapshot.awaiting_application += 1;
                    (work, OperationPhase::AwaitingApplication)
                }
            };

            let mut view = OperationView {
                operation: OperationId { slot, generation: operation.generation },
                request: None,
                upload: None,
                reader: None,
                kind: None,
                entry: work.entry(),
                phase,
                offset_bytes: 0,
                count_bytes: 0,
            };
            match work {
                Work::Write(write) => {
                    view.request = Some(write.request);
                    view.upload = Some(write.upload);
                    view.offset_bytes = write.offset_bytes;
                    view.count_bytes = write.count_bytes;
                }
                Work::Lifecycle(record) => {
                    view.request = record.request;
                    view.upload = record.upload;
                    view.kind = Some(match record.kind {
                        UploadKind::Setup => OperationKind::Setup,
                        UploadKind::Publish => OperationKind::Publish,
                        UploadKind::Cleanup => OperationKind::Cleanup,
                    });
                }
                Work::Read(record) => {
                    view.request = Some(record.request);
                    view.reader = Some(record.reader);
                    view.kind = Some(match record.kind {
                        ReadKind::Open => OperationKind::ReadOpen,
                        ReadKind::Chunk { kind, offset_bytes, count_bytes, .. } => {
                            view.offset_bytes = offset_bytes;
                            view.count_bytes = count_bytes;
                            match kind {
                                ReadChunkKind::Verify => OperationKind::Verify,
                                ReadChunkKind::Stream => OperationKind::Stream,
                            }
                        }
                    });
                }
                Work::Eviction(_) => {
                    view.kind = Some(OperationKind::Evict);
                }
                Work::Close(record) => {
                    view.reader = record.reader;
                    view.kind = Some(OperationKind::Close);
                }
            }
            snapshot.namespace_owners[slot] = match work {
                Work::Lifecycle(record) if record.kind == UploadKind::Publish => {
                    Some(NamespaceOwner::Publication(view.operation))
                }
                Work::Read(record) if matches!(record.kind, ReadKind::Open) => {
                    Some(NamespaceOwner::ReadOpen(view.operation))
                }
                Work::Eviction(_) => Some(NamespaceOwner::Eviction(view.operation)),
                Work::Close(record) if record.reader.is_none() => {
                    Some(NamespaceOwner::Close(view.operation))
                }
                _ => None,
            };
            snapshot.operations[slot] = Some(view);
        }

        snapshot
    }
}
