//! A read pins one version before opening its file. Jobs verify the entire value in bounded chunks
//! before streaming can begin. Each job uses its own resources without borrowing request buffers.
//!
//! The pin survives I/O errors and error responses. Cancellation stops delivery to the client.
//! For an issued job, the caller must still apply the result, pass the returned read to
//! [`Engine::prepare_close`] and apply any resulting close completion.

use std::io;

use kuna_core::{Digest, ENVELOPE_BYTES, EntryId, Failure, Key, ReaderId, RequestId, Value};
use sha2::{Digest as _, Sha256};

use crate::{
    Engine, OperationError, Rejected, TRANSFER_BYTES,
    operation::{Completion, Job, Outcome, Work},
};

/// Static read failures, without OS messages, paths or payloads.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ReadFailure {
    /// Opening or reading failed.
    Io,
    /// The declared body ended before its expected length.
    UnexpectedEof,
    /// The envelope or file length is invalid.
    Corrupt,
    /// The envelope disagrees with the pinned metadata.
    MetadataMismatch,
    /// The complete body disagrees with its expected digest.
    ChecksumMismatch,
}

/// A known read outcome. Partial physical progress remains observable even on error.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ReadOutcome {
    /// Successfully read bytes, including any prefix before failure.
    pub(crate) read_bytes: usize,
    /// Observed failure after the recorded prefix, if any.
    pub(crate) failure: Option<ReadFailure>,
}

impl ReadOutcome {
    /// Counts actual body bytes read by this operation, including a prefix before failure.
    pub fn read_bytes(self) -> usize {
        self.read_bytes
    }

    /// Reports the final failure, or None for a complete successful operation.
    pub fn failure(self) -> Option<ReadFailure> {
        self.failure
    }
}

/// The physical open/envelope result. Failure retains any descriptor that was opened.
pub enum OpenResult<F> {
    /// An opened file whose envelope and length match the pinned metadata.
    Opened(F),
    /// A known failure with any file retained for an error response or cancellation settlement.
    Failed {
        /// Descriptor returned even when envelope validation failed after opening.
        file: Option<F>,
        /// Static open/envelope failure, never an ambiguous physical outcome.
        failure: ReadFailure,
    },
}

enum ReadState {
    Verifying,
    Verified,
    Failed,
}

/// One read's descriptor, integrity state and pin. Only Engine constructs this owner.
/// A failed open can own a pin without a descriptor while an error response is pending.
/// Retire an idle owner with [`Engine::prepare_close`]. It releases a descriptor-free pin
/// immediately. If it returns a job, apply its completion with [`Engine::apply_close`] to release
/// the pin. Dropping the owner cannot release it.
///
/// Extracting the read from an applied result still requires an owner:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, ReadCompletion};
/// fn discard(engine: &mut Engine, completion: ReadCompletion<()>) {
///     engine.apply_read(completion, &mut []).unwrap().read;
/// }
/// ```
///
/// Rolling back a chunk returns its read for retry or closure, not an already released pin:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, ReadJob};
/// fn discard(engine: &mut Engine, job: ReadJob<()>) {
///     engine.rollback_read(job).unwrap().unwrap();
/// }
/// ```
#[must_use = "retain the read or retire it through Engine close preparation and application, dropping it does not release its pin"]
pub struct PinnedRead<F> {
    reader: ReaderId,
    value: Value,
    file: Option<F>,
    verified_bytes: u64,
    streamed_bytes: u64,
    hasher: Sha256,
    state: ReadState,
}

impl<F> PinnedRead<F> {
    /// Identifies the pin, not permission to release it independently of this owner.
    pub fn reader(&self) -> ReaderId {
        self.reader
    }

    /// Counts the complete expected body, excluding the envelope.
    pub fn body_bytes(&self) -> u64 {
        self.value.body_bytes()
    }

    /// Counts physical verification bytes, including a prefix before failure.
    pub fn verified_bytes(&self) -> u64 {
        self.verified_bytes
    }

    /// Counts physical second-pass bytes, not socket delivery.
    pub fn streamed_bytes(&self) -> u64 {
        self.streamed_bytes
    }

    /// True only after all expected bytes matched the pinned digest without error.
    pub fn is_verified(&self) -> bool {
        matches!(self.state, ReadState::Verified)
    }

    /// Observes the descriptor without changing recorded integrity or streaming progress.
    pub fn file(&self) -> Option<&F> {
        self.file.as_ref()
    }
}

/// Body-read purpose, with verification distinct from already-verified streaming.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum ReadChunkKind {
    /// Hash the next body prefix without delivering it.
    Verify,
    /// Read bytes from an already verified descriptor for delivery.
    Stream,
}

/// Copied read coordination: only chunks claim a buffer slot and bounded body progress facts.
#[derive(Clone, Copy)]
pub(crate) enum ReadKind {
    /// Open a pinned entry and check its envelope before body verification.
    Open,
    /// Read at most `TRANSFER_BYTES` at a body offset that excludes the envelope. The job owns
    /// the buffer. `buffer_slot` identifies where to return it.
    Chunk {
        kind: ReadChunkKind,
        offset_bytes: u64,
        count_bytes: usize,
        buffer_slot: usize,
    },
}

/// Copied coordination facts. Cancellation and buffer-slot ownership never move to the executor.
#[derive(Clone, Copy)]
pub(crate) struct ReadWork {
    /// Pin that survives until the read is retired.
    pub(crate) reader: ReaderId,
    /// Original admitted request, even after cancellation.
    pub(crate) request: RequestId,
    /// Exact entry incarnation held by the pin.
    pub(crate) entry: EntryId,
    /// Current physical read step.
    pub(crate) kind: ReadKind,
    /// Suppresses delivery without settling the outstanding operation.
    pub(crate) is_cancelled: bool,
}

enum ReadExecution {
    Open,
    Chunk {
        buffer: Box<[u8]>,
        kind: ReadChunkKind,
        offset_bytes: u64,
        count_bytes: usize,
    },
}

/// Read execution resources. Open carries no transfer buffer. A chunk owns its fixed buffer.
pub struct ReadOperation<F> {
    read: PinnedRead<F>,
    execution: ReadExecution,
}

/// A read job owns its file, integrity state and any chunk buffer through execution.
pub type ReadJob<F> = Job<ReadOperation<F>>;

/// A known read result retains all resources until metadata application.
pub type ReadCompletion<F> = Completion<ReadOperation<F>>;

/// An applied read result. Cancellation suppresses output, not ownership or close obligations.
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, ReadCompletion};
/// fn discard(engine: &mut Engine, completion: ReadCompletion<()>) {
///     engine.apply_read(completion, &mut []).unwrap();
/// }
/// ```
///
/// Propagating rejection with `?` still leaves the successful read owner to handle:
///
/// ```compile_fail
/// #![deny(unused_must_use)]
/// use kuna_engine::{Engine, ReadCompletion, Rejected};
/// fn discard(
///     engine: &mut Engine,
///     completion: ReadCompletion<()>,
/// ) -> Result<(), Rejected<ReadCompletion<()>>> {
///     engine.apply_read(completion, &mut [])?;
///     Ok(())
/// }
/// ```
#[must_use = "retain or close the returned read through its Engine, dropping the applied result does not release its pin"]
pub struct AppliedRead<F> {
    /// Retire this [`PinnedRead`] even after cancellation or failure, with or without a file.
    pub read: PinnedRead<F>,
    /// Actual progress and failure, independent of delivery to an active request.
    pub outcome: ReadOutcome,
}

impl<F> Job<ReadOperation<F>> {
    /// Identifies the pin retained by this job, without transferring its ownership.
    pub fn reader(&self) -> ReaderId {
        self.payload.read.reader
    }

    /// Executes open and envelope validation against the copied pinned value facts.
    /// Ordinary failure returns any opened descriptor for settlement.
    /// Panics if invoked on a verification or streaming job rather than an open job.
    pub fn open(mut self, open: impl FnOnce(Value) -> OpenResult<F>) -> ReadCompletion<F> {
        assert!(matches!(self.payload.execution, ReadExecution::Open));

        let failure = match open(self.payload.read.value) {
            OpenResult::Opened(file) => {
                self.payload.read.file = Some(file);
                None
            }
            OpenResult::Failed { file, failure } => {
                self.payload.read.file = file;
                self.payload.read.state = ReadState::Failed;
                Some(failure)
            }
        };
        Completion {
            job: self,
            outcome: Outcome::Read(ReadOutcome { read_bytes: 0, failure }),
        }
    }

    /// Executes one bounded verification or streaming chunk. The callback reads at the absolute
    /// file offset, including the envelope. Interrupted reads retry. Short reads preserve progress.
    /// A zero read before the requested length is UnexpectedEof, never successful completion.
    /// Panics on an open job or if the adapter reports a count beyond its offered slice.
    pub fn read(
        mut self,
        mut read_at: impl FnMut(&mut F, &mut [u8], u64) -> io::Result<usize>,
    ) -> ReadCompletion<F> {
        let ReadExecution::Chunk { buffer, kind, offset_bytes, count_bytes } =
            &mut self.payload.execution
        else {
            panic!("body reads require a prepared chunk");
        };
        let read = &mut self.payload.read;
        let file = read.file.as_mut().expect("prepared read owns a file");

        let mut read_bytes = 0;
        let mut failure = None;
        while read_bytes < *count_bytes {
            let bytes = &mut buffer[read_bytes..*count_bytes];
            match read_at(
                file,
                bytes,
                ENVELOPE_BYTES + *offset_bytes + read_bytes as u64,
            ) {
                Ok(0) => {
                    failure = Some(ReadFailure::UnexpectedEof);
                    break;
                }
                Ok(received_bytes) => {
                    assert!(
                        received_bytes <= bytes.len(),
                        "read adapter returned an impossible count"
                    );
                    if *kind == ReadChunkKind::Verify {
                        read.hasher.update(&bytes[..received_bytes]);
                    }
                    read_bytes += received_bytes;
                }
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(_) => {
                    failure = Some(ReadFailure::Io);
                    break;
                }
            }
        }

        match kind {
            ReadChunkKind::Verify => {
                read.verified_bytes += read_bytes as u64;
                if failure.is_none() && read.verified_bytes == read.value.body_bytes() {
                    let digest: Digest = read.hasher.clone().finalize().into();
                    if digest == read.value.digest() {
                        read.state = ReadState::Verified;
                    } else {
                        failure = Some(ReadFailure::ChecksumMismatch);
                    }
                }
            }
            ReadChunkKind::Stream => read.streamed_bytes += read_bytes as u64,
        }
        if failure.is_some() {
            read.state = ReadState::Failed;
        }
        Completion {
            job: self,
            outcome: Outcome::Read(ReadOutcome { read_bytes, failure }),
        }
    }
}

impl Engine {
    /// Claims an operation credit, Core pin and namespace fence before opening a visible value.
    /// Missing values return None. Exhaustion and conflicts claim no pin, file or fence.
    pub fn prepare_read<F>(&mut self, key: Key) -> Result<Option<ReadJob<F>>, OperationError> {
        if self.has_namespace_conflict(key) {
            return Err(OperationError::Core(Failure::Busy));
        }
        let slot = self.available_operation()?;

        let Some(reader) = self.core.begin_read(key).map_err(OperationError::Core)? else {
            return Ok(None);
        };
        let description = self.core.reader(reader).expect("newly claimed reader");
        let value = self
            .core
            .entry(description.entry())
            .expect("pinned entry")
            .value();
        let work = ReadWork {
            reader,
            request: description.request_id(),
            entry: description.entry(),
            kind: ReadKind::Open,
            is_cancelled: false,
        };
        let read = PinnedRead {
            reader,
            value,
            file: None,
            verified_bytes: 0,
            streamed_bytes: 0,
            hasher: Sha256::new(),
            state: ReadState::Verifying,
        };

        let id = self.prepare_operation(slot, Work::Read(work));
        Ok(Some(Job {
            id,
            payload: ReadOperation { read, execution: ReadExecution::Open },
        }))
    }

    /// Claims a fixed buffer and credit for the next verification chunk. Rejection returns the
    /// exact read owner. Complete verification, including an empty body, must precede streaming.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns inline file and hash ownership without allocation"
    )]
    pub fn prepare_verification<F>(
        &mut self,
        read: PinnedRead<F>,
    ) -> Result<ReadJob<F>, Rejected<PinnedRead<F>>> {
        self.prepare_read_chunk(read, ReadChunkKind::Verify)
    }

    /// Claims a fixed buffer and credit for the next second-pass chunk of a verified descriptor.
    /// Already-open reads need no namespace fence. Rejection returns the pin/file unchanged.
    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns inline file and hash ownership without allocation"
    )]
    pub fn prepare_stream<F>(
        &mut self,
        read: PinnedRead<F>,
    ) -> Result<ReadJob<F>, Rejected<PinnedRead<F>>> {
        self.prepare_read_chunk(read, ReadChunkKind::Stream)
    }

    /// Marks pending read work undeliverable without releasing its pin, credit, buffer or fence.
    /// Apply the eventual known result even after cancellation. Idle owners use prepare_close.
    pub fn cancel_read(&mut self, reader: ReaderId) -> Result<(), OperationError> {
        for operation in &mut self.operations {
            if let Some(Work::Read(work)) = operation.phase.work_mut()
                && work.reader == reader
            {
                work.is_cancelled = true;
                return Ok(());
            }
        }
        Err(OperationError::Core(Failure::Stale))
    }

    /// Rolls back an unissued read. An unissued open has no descriptor and releases its pin
    /// immediately. A chunk returns its pin/file owner, including cancelled work, for retry or
    /// prepare_close. Never use for issued/lost work.
    #[expect(
        clippy::result_large_err,
        reason = "Rollback returns inline owned resources without allocation"
    )]
    pub fn rollback_read<F>(
        &mut self,
        job: ReadJob<F>,
    ) -> Result<Option<PinnedRead<F>>, Rejected<ReadJob<F>>> {
        let Ok(Work::Read(work)) = self.preparing(job.id) else {
            return Err(Rejected { error: OperationError::State, owned: job });
        };

        match (work.kind, job.payload.execution) {
            (ReadKind::Open, ReadExecution::Open) => {}
            (ReadKind::Chunk { buffer_slot, .. }, ReadExecution::Chunk { buffer, .. }) => {
                self.return_buffer(buffer_slot, buffer);
            }
            _ => unreachable!("read execution matches its prepared kind"),
        }
        self.release_operation(job.id);
        if matches!(work.kind, ReadKind::Open) {
            self.core
                .end_read(job.payload.read.reader)
                .expect("unissued open retains its pin without a descriptor");
            Ok(None)
        } else {
            Ok(Some(job.payload.read))
        }
    }

    /// Applies a known read exactly once, returning its file/pin and releasing credit/buffer/fence.
    /// Streaming copies the actual prefix to caller-owned output before returning the fixed buffer.
    /// A short output rejects application without losing resources. Cancelled work never writes
    /// output, but still returns its owner. Route obsolete reads through prepare_close and
    /// apply_close. Returning a failed or cancelled read does not authorize delivery or retry.
    #[expect(
        clippy::result_large_err,
        reason = "Rejected outcomes retain inline resources without allocation"
    )]
    pub fn apply_read<F>(
        &mut self,
        completion: ReadCompletion<F>,
        output: &mut [u8],
    ) -> Result<AppliedRead<F>, Rejected<ReadCompletion<F>>> {
        let (Ok(Work::Read(work)), Outcome::Read(outcome)) =
            (self.awaiting(&completion), completion.outcome)
        else {
            return Err(Rejected {
                error: OperationError::State,
                owned: completion,
            });
        };

        let copies_output = !work.is_cancelled
            && matches!(
                work.kind,
                ReadKind::Chunk { kind: ReadChunkKind::Stream, .. }
            );
        if copies_output && output.len() < outcome.read_bytes {
            return Err(Rejected {
                error: OperationError::Length,
                owned: completion,
            });
        }

        let ReadOperation { read, execution } = completion.job.payload;
        match (work.kind, execution) {
            (ReadKind::Open, ReadExecution::Open) => {}
            (ReadKind::Chunk { buffer_slot, .. }, ReadExecution::Chunk { buffer, .. }) => {
                if copies_output {
                    output[..outcome.read_bytes].copy_from_slice(&buffer[..outcome.read_bytes]);
                }
                self.return_buffer(buffer_slot, buffer);
            }
            _ => unreachable!("read execution matches its prepared kind"),
        }
        match outcome.failure {
            Some(
                ReadFailure::Corrupt
                | ReadFailure::MetadataMismatch
                | ReadFailure::ChecksumMismatch
                | ReadFailure::UnexpectedEof,
            ) => self.core.confirmed_corrupt(work.entry),
            None | Some(ReadFailure::Io) => {}
        }
        self.release_operation(completion.job.id);
        Ok(AppliedRead { read, outcome })
    }

    #[expect(
        clippy::result_large_err,
        reason = "Rejection returns inline file and hash ownership without allocation"
    )]
    fn prepare_read_chunk<F>(
        &mut self,
        read: PinnedRead<F>,
        kind: ReadChunkKind,
    ) -> Result<ReadJob<F>, Rejected<PinnedRead<F>>> {
        let preparation = (|| {
            let description = self
                .core
                .reader(read.reader)
                .ok_or(OperationError::Core(Failure::Stale))?;
            if !matches!(
                (&read.state, kind),
                (ReadState::Verifying, ReadChunkKind::Verify)
                    | (ReadState::Verified, ReadChunkKind::Stream)
            ) || read.file.is_none()
            {
                return Err(OperationError::State);
            }
            let slot = self.available_operation()?;
            let buffer_slot = self
                .buffers
                .iter()
                .position(Option::is_some)
                .ok_or(OperationError::BuffersFull)?;
            Ok((description, slot, buffer_slot))
        })();
        let (description, slot, buffer_slot) = match preparation {
            Ok(facts) => facts,
            Err(error) => return Err(Rejected { error, owned: read }),
        };

        let offset_bytes = match kind {
            ReadChunkKind::Verify => read.verified_bytes,
            ReadChunkKind::Stream => read.streamed_bytes,
        };
        let count_bytes =
            usize::try_from((read.value.body_bytes() - offset_bytes).min(TRANSFER_BYTES as u64))
                .expect("chunk length is bounded by the usize transfer-buffer capacity");
        let work = ReadWork {
            reader: read.reader,
            request: description.request_id(),
            entry: description.entry(),
            kind: ReadKind::Chunk {
                kind,
                offset_bytes,
                count_bytes,
                buffer_slot,
            },
            is_cancelled: false,
        };

        let buffer = self.buffers[buffer_slot]
            .take()
            .expect("selected available buffer");
        let id = self.prepare_operation(slot, Work::Read(work));
        Ok(Job {
            id,
            payload: ReadOperation {
                read,
                execution: ReadExecution::Chunk { buffer, kind, offset_bytes, count_bytes },
            },
        })
    }
}
