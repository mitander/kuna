//! Single-owner coordination of Core metadata and bounded owned private writes.
//!
//! Credits and buffers remain unavailable through preparation, submission, execution and unapplied
//! completion. Cancellation frees the request, not its physical work. Namespace operations remain
//! synchronous adapter obligations during the partial migration. This unpublished workspace API is
//! not a cache SDK. There is no mutable Core escape hatch.

#![deny(unsafe_code)]

pub mod inspection;
mod metadata;
mod write;

use kuna_core::{Config, Core, EntryId, Failure, RequestId, UploadId, UploadState};
use serde::Serialize;

pub use self::write::{
    AppliedWrite, PrivateFile, Rejected, Submission, WriteCompletion, WriteFailure, WriteJob,
    WriteOutcome, WriteReceipt,
};

/// Maximum supported operation-credit pool size. The starting profile uses eight credits.
pub const OPERATIONS_MAX: usize = 16;

/// Fixed capacity of a private-write transfer buffer, excluding the storage envelope.
pub const TRANSFER_BYTES: usize = 64 * 1024;

/// Startup operation and buffer capacities. Buffers are a separately owned subset of credits.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Bounds preparing, queued, executing and unapplied writes together, from 1 through OPERATIONS_MAX.
    pub operations_max: usize,
    /// Bounds fixed transfer buffers. Must be positive and no greater than operations_max.
    pub buffers_max: usize,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            operations_max: 8,
            buffers_max: 8,
        }
    }
}

/// One use of an operation slot. Copies do not own its file, buffer or credit.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
pub struct OperationId {
    slot: usize,
    generation: u64,
}

/// Why a private write could not transition. Owned inputs are returned with rejected transitions.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum WriteError {
    /// The upload identity or phase no longer admits this write.
    Core(Failure),
    /// All operation records are occupied or retired.
    OperationsFull,
    /// Every transfer buffer is owned by an unfinished operation.
    BuffersFull,
    /// The offered bytes exceed the buffer or remaining declared body.
    Length,
    /// The operation identity or expected phase differs.
    State,
    /// The bounded executor rejected submission and returned its job.
    Submission,
}

impl std::fmt::Display for WriteError {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(output, "{self:?}")
    }
}
impl std::error::Error for WriteError {}

#[derive(Clone, Copy)]
struct Write {
    upload: UploadId,
    request: RequestId,
    entry: EntryId,
    offset_bytes: u64,
    count_bytes: usize,
    buffer_slot: usize,
}

#[derive(Clone, Copy, Default)]
enum Phase {
    #[default]
    Free,
    Preparing(Write),
    Queued(Write),
    Executing(Write),
    AwaitingApplication(Write, WriteOutcome),
}

impl Phase {
    fn write(self) -> Option<Write> {
        match self {
            Self::Free => None,
            Self::Preparing(write)
            | Self::Queued(write)
            | Self::Executing(write)
            | Self::AwaitingApplication(write, _) => Some(write),
        }
    }
}

#[derive(Default)]
struct Operation {
    generation: u64,
    phase: Phase,
}

/// The sole authoritative Core and the credits that protect issued physical work.
/// Construct all pools before recovering storage or admitting requests. Methods require one owner.
pub struct Engine {
    core: Core,
    operations: Box<[Operation]>,
    buffers: Box<[Option<Box<[u8]>>]>,
    limits: Limits,
}

impl Engine {
    /// Validates capacities and allocates Core, operation records and transfer buffers at startup.
    /// Invalid relationships or allocation failure return before any disk work or request admission.
    pub fn new(config: Config, limits: Limits) -> Result<Self, Failure> {
        let has_valid_operation_count = (1..=OPERATIONS_MAX).contains(&limits.operations_max);
        let has_valid_buffer_count = (1..=limits.operations_max).contains(&limits.buffers_max);
        if !has_valid_operation_count || !has_valid_buffer_count {
            return Err(Failure::InvalidConfig);
        }

        let core = Core::new(config)?;

        let mut operations = Vec::new();
        operations
            .try_reserve_exact(limits.operations_max)
            .map_err(|_| Failure::Allocation)?;
        operations.resize_with(limits.operations_max, Operation::default);

        let mut buffers = Vec::new();
        buffers
            .try_reserve_exact(limits.buffers_max)
            .map_err(|_| Failure::Allocation)?;
        for _ in 0..limits.buffers_max {
            let mut buffer = Vec::new();
            buffer
                .try_reserve_exact(TRANSFER_BYTES)
                .map_err(|_| Failure::Allocation)?;
            buffer.resize(TRANSFER_BYTES, 0);
            buffers.push(Some(buffer.into_boxed_slice()));
        }

        Ok(Self {
            core,
            operations: operations.into_boxed_slice(),
            buffers: buffers.into_boxed_slice(),
            limits,
        })
    }

    /// Claims a credit and a fixed buffer, copying the offered bytes before returning the owned job.
    /// Rejects a second pending write for an upload. Rejection leaves metadata and resources unchanged.
    /// No disk work occurs here. Even an empty body takes a credit until its completion is applied.
    pub fn prepare_write<F>(
        &mut self,
        upload: UploadId,
        private: PrivateFile<F>,
        bytes: &[u8],
    ) -> Result<WriteJob<F>, Rejected<PrivateFile<F>>> {
        match self.prepare(upload, bytes) {
            Ok((id, buffer)) => Ok(WriteJob {
                id,
                private,
                buffer,
                count_bytes: bytes.len(),
            }),
            Err(error) => Err(Rejected {
                error,
                owned: private,
            }),
        }
    }

    fn prepare(
        &mut self,
        upload: UploadId,
        bytes: &[u8],
    ) -> Result<(OperationId, Box<[u8]>), WriteError> {
        let description = self
            .core
            .upload(upload)
            .ok_or(WriteError::Core(Failure::Stale))?;
        if description.state() != UploadState::Receiving {
            return Err(WriteError::Core(Failure::State));
        }

        let has_pending_write = self.operations.iter().any(|operation| {
            operation
                .phase
                .write()
                .is_some_and(|write| write.upload == upload)
        });
        if has_pending_write {
            return Err(WriteError::State);
        }

        let value = self
            .core
            .entry(description.entry())
            .ok_or(WriteError::State)?
            .value();
        if bytes.len() > TRANSFER_BYTES {
            return Err(WriteError::Length);
        }

        let remaining_body_bytes = value.body_bytes() - description.written_bytes();
        if bytes.len() as u64 > remaining_body_bytes {
            return Err(WriteError::Length);
        }

        let slot = self
            .operations
            .iter()
            .position(|operation| {
                let is_free = matches!(operation.phase, Phase::Free);
                let can_advance_generation = operation.generation < u64::MAX;
                is_free && can_advance_generation
            })
            .ok_or(WriteError::OperationsFull)?;
        let buffer_slot = self
            .buffers
            .iter()
            .position(Option::is_some)
            .ok_or(WriteError::BuffersFull)?;

        let operation = &mut self.operations[slot];
        operation.generation += 1;
        let id = OperationId {
            slot,
            generation: operation.generation,
        };
        let mut buffer = self.buffers[buffer_slot]
            .take()
            .expect("selected an available buffer");
        buffer[..bytes.len()].copy_from_slice(bytes);

        operation.phase = Phase::Preparing(Write {
            upload,
            request: description.request_id(),
            entry: description.entry(),
            offset_bytes: description.written_bytes(),
            count_bytes: bytes.len(),
            buffer_slot,
        });
        Ok((id, buffer))
    }

    /// Offers the owned job to an executor without releasing its credit. The callback must either
    /// retain it or return that same job. Rejection restores Preparing for explicit rollback or retry.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected jobs return inline hash state and resources without allocation"
    )]
    pub fn submit<F>(
        &mut self,
        job: WriteJob<F>,
        submit: impl FnOnce(WriteJob<F>) -> Submission<F>,
    ) -> Result<OperationId, Rejected<WriteJob<F>>> {
        let id = job.id;
        let Some(operation) = self.operation_mut(id) else {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        };
        let Phase::Preparing(write) = operation.phase else {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        };

        operation.phase = Phase::Queued(write);
        if let Submission::Rejected(job) = submit(job) {
            if job.id == id {
                self.operations[id.slot].phase = Phase::Preparing(write);
            }
            return Err(Rejected {
                error: WriteError::Submission,
                owned: job,
            });
        }
        Ok(id)
    }

    /// Retires an unsubmitted or rejected job, returning its descriptor and digest without applying bytes.
    /// Only a Preparing job from this Engine can roll back. Rejection returns the job unchanged.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback must return the owned job without allocating"
    )]
    pub fn rollback<F>(
        &mut self,
        job: WriteJob<F>,
    ) -> Result<PrivateFile<F>, Rejected<WriteJob<F>>> {
        let Some(operation) = self.operation_mut(job.id) else {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        };
        let Phase::Preparing(write) = operation.phase else {
            return Err(Rejected {
                error: WriteError::State,
                owned: job,
            });
        };

        operation.phase = Phase::Free;
        self.buffers[write.buffer_slot] = Some(job.buffer);
        Ok(job.private)
    }

    /// Applies the executor's start notification. Dequeue does not make any credit or buffer available.
    pub fn executing(&mut self, id: OperationId) -> Result<(), WriteError> {
        let operation = self.operation_mut(id).ok_or(WriteError::State)?;
        let Phase::Queued(write) = operation.phase else {
            return Err(WriteError::State);
        };

        operation.phase = Phase::Executing(write);
        Ok(())
    }

    /// Records a known result awaiting application. Duplicate and obsolete notifications return false.
    /// Resources remain with the completion owner, and neither credit nor buffer becomes available.
    pub fn finished(&mut self, receipt: WriteReceipt) -> Result<bool, WriteError> {
        let Some(operation) = self.operation_mut(receipt.id) else {
            return Ok(false);
        };

        match operation.phase {
            Phase::Executing(write) => {
                let outcome = receipt.outcome;
                let exceeds_offered_bytes = outcome.written_bytes > write.count_bytes;
                let is_incomplete_success =
                    outcome.failure.is_none() && outcome.written_bytes != write.count_bytes;
                if exceeds_offered_bytes || is_incomplete_success {
                    return Err(WriteError::Length);
                }

                operation.phase = Phase::AwaitingApplication(write, receipt.outcome);
                Ok(true)
            }
            Phase::Free | Phase::AwaitingApplication(_, _) => Ok(false),
            Phase::Preparing(_) | Phase::Queued(_) => Err(WriteError::State),
        }
    }

    /// Applies a matching known result exactly once, including successful prefixes before failure.
    /// Cancellation suppresses delivery but never settlement. Returns descriptor/digest only after the
    /// buffer and credit return to their pools. An invalid completion is returned unchanged, still owned.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected completions retain their owned resources without allocation"
    )]
    pub fn apply<F>(
        &mut self,
        completion: WriteCompletion<F>,
    ) -> Result<AppliedWrite<F>, Rejected<WriteCompletion<F>>> {
        let id = completion.job.id;
        let write = match self.operation_mut(id).map(|operation| operation.phase) {
            Some(Phase::AwaitingApplication(write, outcome)) if outcome == completion.outcome => {
                write
            }
            _ => {
                return Err(Rejected {
                    error: WriteError::State,
                    owned: completion,
                });
            }
        };

        let delivered = match self.core.wrote(
            write.upload,
            write.offset_bytes,
            completion.outcome.written_bytes as u64,
        ) {
            Ok(delivered) => delivered,
            Err(error) => {
                return Err(Rejected {
                    error: WriteError::Core(error),
                    owned: completion,
                });
            }
        };

        self.operations[id.slot].phase = Phase::Free;
        self.buffers[write.buffer_slot] = Some(completion.job.buffer);
        Ok(AppliedWrite {
            private: completion.job.private,
            outcome: completion.outcome,
            delivered,
        })
    }

    fn operation_mut(&mut self, id: OperationId) -> Option<&mut Operation> {
        self.operations
            .get_mut(id.slot)
            .filter(|operation| operation.generation == id.generation)
    }

    fn has_pending_entry(&self, entry: EntryId) -> bool {
        self.operations.iter().any(|operation| {
            operation
                .phase
                .write()
                .is_some_and(|write| write.entry == entry)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_limits_reject_invalid_relationships_and_bound_startup_allocations() {
        for limits in [
            Limits {
                operations_max: 0,
                buffers_max: 1,
            },
            Limits {
                operations_max: 1,
                buffers_max: 0,
            },
            Limits {
                operations_max: 1,
                buffers_max: 2,
            },
            Limits {
                operations_max: OPERATIONS_MAX + 1,
                buffers_max: 1,
            },
        ] {
            assert_eq!(
                Engine::new(Config::standard(1024), limits).err(),
                Some(Failure::InvalidConfig)
            );
        }

        let engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let snapshot = engine.operations();
        assert_eq!((snapshot.available, snapshot.buffers_available), (8, 8));
    }

    #[test]
    fn unit_rejected_write_returns_resources_without_claiming_or_wrapping_identity() {
        let mut engine = Engine::new(
            Config::standard(1024),
            Limits {
                operations_max: 1,
                buffers_max: 1,
            },
        )
        .unwrap();
        let upload = engine.begin_upload(kuna_core::Key::Probe, 1).unwrap();

        let (error, private) = engine
            .prepare_write(upload, PrivateFile::new(123_u32), b"xx")
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, WriteError::Length);
        assert_eq!(*private.file(), 123);
        assert_eq!(engine.operations().available, 1);

        engine.operations[0].generation = u64::MAX;
        let (error, private) = engine
            .prepare_write(upload, private, b"x")
            .err()
            .unwrap()
            .into_parts();
        assert_eq!(error, WriteError::OperationsFull);
        assert_eq!(*private.file(), 123);
        assert_eq!(engine.operations[0].generation, u64::MAX);
        assert_eq!(engine.operations().buffers_available, 1);
        assert_eq!(engine.upload(upload).unwrap().written_bytes(), 0);
    }
}
