//! Bounded applied-state operation and credit observations, without keys, paths or payloads.
//!
//! Executor notifications describe only facts already applied by the metadata owner. These copies
//! are not resource owners and cannot restore or release an operation.

use kuna_core::{EntryId, RequestId, UploadId};
use serde::Serialize;

use crate::{Engine, OPERATIONS_MAX, OperationId, Phase};

/// Applied coordination phase, independent of the executor's physical scheduling.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationPhase {
    /// A credit and buffer are claimed but no executor owns the job yet.
    Preparing,
    /// Submission succeeded, retaining the same resources and credit.
    Queued,
    /// The owner applied the executor's start notification.
    Executing,
    /// A known physical result arrived, but metadata application and resource return remain pending.
    AwaitingApplication,
}

/// One bounded private-write observation. Identities are generation checked, not ownership tokens.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct OperationView {
    /// Identifies this use of an operation slot.
    pub operation: OperationId,
    /// Identifies the admitted request, even after cancellation.
    pub request: RequestId,
    /// Identifies the original upload slot incarnation, not a replacement request.
    pub upload: UploadId,
    /// Identifies the charged private entry that cannot yet be cleaned up.
    pub entry: EntryId,
    /// Last coordination phase applied by the owner.
    pub phase: OperationPhase,
    /// Sequential body offset at issue time.
    pub offset_bytes: u64,
    /// Offered bytes in the owned fixed buffer.
    pub count_bytes: usize,
}

/// Version 1 credit/resource facts. Available excludes executing and unapplied work.
/// Preparing + queued + executing + awaiting_application + available equals operations_max.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct EngineSnapshot {
    /// Version of these Engine records, separate from Core's and HTTP's schemas.
    pub schema_version: u32,
    /// Startup operation-credit count.
    pub operations_max: usize,
    /// Credits with no pending physical owner.
    pub available: usize,
    /// Credits preparing submission.
    pub preparing: usize,
    /// Credits accepted by the executor.
    pub queued: usize,
    /// Credits whose execution start has been applied.
    pub executing: usize,
    /// Credits whose known completion has not yet been applied.
    pub awaiting_application: usize,
    /// Startup fixed-buffer count.
    pub buffers_max: usize,
    /// Buffers returned to the pool after rollback or full application.
    pub buffers_available: usize,
    /// Bounded active operation records. Empty slots are null, not omitted authority.
    pub operations: [Option<OperationView>; OPERATIONS_MAX],
}

impl Engine {
    /// Copies one coherent applied-state view without changing Core, resources or credit ownership.
    pub fn operations(&self) -> EngineSnapshot {
        let mut snapshot = EngineSnapshot {
            schema_version: 1,
            operations_max: self.limits.operations_max,
            available: 0,
            preparing: 0,
            queued: 0,
            executing: 0,
            awaiting_application: 0,
            buffers_max: self.limits.buffers_max,
            buffers_available: self
                .buffers
                .iter()
                .filter(|buffer| buffer.is_some())
                .count(),
            operations: [None; OPERATIONS_MAX],
        };

        for (slot, operation) in self.operations.iter().enumerate() {
            let (write, phase) = match operation.phase {
                Phase::Free => {
                    snapshot.available += 1;
                    continue;
                }
                Phase::Preparing(write) => {
                    snapshot.preparing += 1;
                    (write, OperationPhase::Preparing)
                }
                Phase::Queued(write) => {
                    snapshot.queued += 1;
                    (write, OperationPhase::Queued)
                }
                Phase::Executing(write) => {
                    snapshot.executing += 1;
                    (write, OperationPhase::Executing)
                }
                Phase::AwaitingApplication(write, _) => {
                    snapshot.awaiting_application += 1;
                    (write, OperationPhase::AwaitingApplication)
                }
            };

            snapshot.operations[slot] = Some(OperationView {
                operation: OperationId {
                    slot,
                    generation: operation.generation,
                },
                request: write.request,
                upload: write.upload,
                entry: write.entry,
                phase,
                offset_bytes: write.offset_bytes,
                count_bytes: write.count_bytes,
            });
        }

        snapshot
    }
}
