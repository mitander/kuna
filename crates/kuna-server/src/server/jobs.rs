//! The driver matches disk results by operation ID. A connection slot can already belong to a
//! different request by the time a worker finishes.
//!
//! The driver applies results even after a disconnect.
//! If a close has to wait for an Engine credit, the driver keeps the descriptor as close debt.

use std::{fs::File, ops::Range};

use kuna_core::ReaderId;
use kuna_engine::{Closing, OPERATIONS_MAX, OperationError, OperationId};

use super::{
    Admission, CONNECTION_COUNT, Connection, ConnectionView, DiskJob, Download, EntryState, Error,
    Output, Phase, ReadFailure, Request, Response, Server, Upload, UploadProgress,
    connection::{self, AdmissionState, Owner},
    fatal_invariant, operation_error, read_error, response,
};
use crate::{
    executor::{Event, Returned, work::DiskCompletion},
    inspection::ConnectionPhase,
};

const UPLOAD_STALL_MS: u64 = 2_000;

/// The driver retains the operation ID, timing and continuation independently of the socket.
/// Only the job transfers to the executor on acceptance.
pub(super) struct Pending {
    id: OperationId,
    // Read-ahead includes queue time. Stall detection counts only time since Started.
    enqueued_ms: u64,
    started_ms: Option<u64>,
    continuation: Continuation,
}

/// Request progress or maintenance intent retained while the disk job owns its payload.
/// A missing request suppresses delivery, not application of the physical result.
pub(super) enum Continuation {
    /// Restore or retire the private owner returned by setup.
    Setup(UploadProgress),
    /// Apply body progress and route the returned private owner.
    Write(UploadProgress),
    /// Applied progress for inspection and the eventual reply.
    Publish { written_bytes: u64 },
    /// Apply a pinned open before starting verification.
    Open(ReaderId),
    /// Apply hash progress before deciding whether the read can stream.
    Verify {
        reader: ReaderId,
        verified_bytes: u64,
    },
    /// Restore a pinned descriptor and deliver any produced body bytes.
    Stream {
        reader: ReaderId,
        streamed_bytes: u64,
    },
    /// Apply the selected victim outcome before resuming reclamation.
    Admission(Admission),
    /// Settle removal of abandoned private storage or a confirmed corrupt value.
    Cleanup,
    /// Release the pin or fence after physical descriptor retirement.
    Close,
}

/// Closing a waiter is a delivery decision, not another I/O failure.
enum CompletionAction {
    Done,
    Close,
}

impl Continuation {
    fn waiter(&self) -> (ConnectionPhase, Owner, u64) {
        match self {
            Self::Setup(progress) => (ConnectionPhase::Headers, Owner::Reservation(progress.id), 0),
            Self::Write(progress) => (
                ConnectionPhase::Upload,
                Owner::Reservation(progress.id),
                progress.written_bytes,
            ),
            Self::Publish { written_bytes } => {
                (ConnectionPhase::Upload, Owner::None, *written_bytes)
            }
            Self::Open(reader) => (ConnectionPhase::Headers, Owner::Reader(*reader), 0),
            Self::Verify { reader, verified_bytes } => (
                ConnectionPhase::Verify,
                Owner::Reader(*reader),
                *verified_bytes,
            ),
            Self::Stream { reader, streamed_bytes } => (
                ConnectionPhase::Send,
                Owner::Reader(*reader),
                *streamed_bytes,
            ),
            Self::Admission(admission) => (
                ConnectionPhase::Headers,
                Owner::Admission(admission.pressure().unwrap_or_else(|| fatal_invariant())),
                0,
            ),
            Self::Cleanup | Self::Close => fatal_invariant(),
        }
    }
}

impl Server {
    /// A socket waits on the exact accepted operation. It retains no independent progress or owner.
    pub(super) fn suspend(
        &mut self,
        request: &mut Request,
        job: DiskJob,
        continuation: Continuation,
    ) {
        let operation = self.enqueue(job, continuation);
        request.phase = Phase::Pending { operation };
    }

    /// One position per credit. A refused offer means lost coordination, not live pressure.
    pub(super) fn enqueue(&mut self, job: DiskJob, continuation: Continuation) -> OperationId {
        let enqueued_ms = self.now_ms();
        let slot = self
            .pending
            .iter_mut()
            .find(|slot| slot.is_none())
            .unwrap_or_else(|| fatal_invariant());

        // Abort before unwinding the unissued job. Never acknowledge or retry a lost executor.
        let id = checked(job.submit(&mut self.engine, &mut self.executor));
        *slot = Some(Pending {
            id,
            enqueued_ms,
            started_ms: None,
            continuation,
        });
        id
    }

    /// Applies at most `2 * OPERATIONS_MAX` notifications, including results for disconnected
    /// requests. Schedules closes when credits return.
    /// A coordination failure is not an ordinary request error or proof of settlement.
    pub(super) fn progress_jobs(
        &mut self,
        connections: &mut [Connection; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        for _ in 0..2 * OPERATIONS_MAX {
            let event = self.executor.try_next().map_err(|_| Error::State)?;
            match event {
                None => break,
                Some(Event::Started(id)) => {
                    self.engine.executing(id).map_err(operation_error)?;
                    let now_ms = self.now_ms();
                    let pending = self
                        .pending
                        .iter_mut()
                        .flatten()
                        .find(|pending| pending.id == id)
                        .unwrap_or_else(|| fatal_invariant());
                    pending.started_ms = Some(now_ms);
                }
                Some(Event::Unknown(_id)) => return Err(Error::State),
                Some(Event::Completed(returned)) => {
                    let id = returned.id();
                    let slot = self
                        .pending
                        .iter_mut()
                        .find(|slot| slot.as_ref().is_some_and(|pending| pending.id == id))
                        .unwrap_or_else(|| fatal_invariant());
                    let pending = slot.take().unwrap_or_else(|| fatal_invariant());
                    if !checked(self.engine.finished(returned.receipt())) {
                        fatal_invariant();
                    }

                    let connection_index = connections.iter().position(|connection| {
                        connection
                            .request
                            .as_ref()
                            .is_some_and(|request| request.pending_operation() == Some(id))
                    });
                    let current = connection_index.map(|index| {
                        let connection = &mut connections[index];
                        let request = connection
                            .request
                            .as_mut()
                            .unwrap_or_else(|| fatal_invariant());

                        // The continuation is no longer in the array. Even if encoding fails,
                        // disconnect must not look up the consumed operation for cancellation.
                        request.phase = Phase::Headers { used_bytes: 0 };
                        (request, connection.buffer.as_mut())
                    });

                    match self.apply_return(pending.continuation, returned, current) {
                        Ok(CompletionAction::Done) => continue,
                        Ok(CompletionAction::Close) => {}
                        Err(error @ (Error::Core(_) | Error::State)) => return Err(error),
                        Err(error) => self.record_io_failure(error),
                    }
                    if let Some(index) = connection_index {
                        self.close_connection(&mut connections[index])?;
                    }
                }
            }
        }

        self.schedule_closes()?;
        if self.executor.failure().is_some() {
            return Err(Error::State);
        }
        Ok(())
    }

    /// Stops data admission, settles known work, and joins workers while servicing inspection.
    /// This is a returning-I/O drain, not a timed shutdown: it waits for issued calls to return
    /// and garbage cleanup to succeed.
    pub(super) fn drain(&mut self, connections: &mut [Connection; CONNECTION_COUNT]) {
        self.draining = true;

        // An unknown result or broken coordination cannot be repaired by request-level cleanup.
        if self.executor.failure().is_some() {
            fatal_invariant();
        }

        for connection in connections.iter_mut() {
            if self.close_connection(connection).is_err() {
                fatal_invariant();
            }
        }

        loop {
            // A broken operator listener cannot prevent physical settlement. Its peers then see
            // unavailability rather than a misleading successful drain observation.
            if self.service_operator(connections).is_err() {
                self.operator = None;
            }
            if self.progress_jobs(connections).is_err() || self.maintenance().is_err() {
                fatal_invariant();
            }

            let is_settled = self.pending.iter().all(Option::is_none)
                && self.engine.admission_owner().is_none()
                && !self.has_close_debt()
                && self.engine.entries().all(|entry| {
                    !matches!(entry.state(), EntryState::Garbage | EntryState::Corrupt)
                });
            if is_settled {
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(1));
        }

        self.executor.stop();
        loop {
            if self.service_operator(connections).is_err() {
                self.operator = None;
            }
            match self.executor.join_if_drained() {
                Ok(true) => break,
                Ok(false) => std::thread::sleep(std::time::Duration::from_millis(1)),
                Err(_) => fatal_invariant(),
            }
        }
    }

    /// Record the physical outcome at application, before routing the returned owner or reply.
    /// `Err` reports a separate driver failure, never the disk failure that prompted a close.
    fn apply_return(
        &mut self,
        continuation: Continuation,
        returned: Returned,
        current: Option<(&mut Request, &mut [u8])>,
    ) -> Result<CompletionAction, Error> {
        let (completion, _store) = returned.into_parts();
        match (continuation, completion) {
            (Continuation::Setup(progress), DiskCompletion::Setup(completion)) => {
                let applied = checked(self.engine.apply_setup(completion));
                if !applied.succeeded {
                    self.record_io_failure(Error::Io);
                    if let Some(file) = applied.private {
                        self.retire(Closing::Private(progress.entry, file))?;
                        return Ok(CompletionAction::Close);
                    }
                    if let Some((request, buffer)) = current {
                        request.respond(buffer, response::FILE_CREATION_FAILED)?;
                    }
                    return Ok(CompletionAction::Done);
                }

                let file = applied.private.ok_or(Error::State)?;
                if let Some((request, _)) = current {
                    if !applied.delivered {
                        fatal_invariant();
                    }
                    request.phase = Phase::Upload(Upload { progress, file });
                } else {
                    self.retire(Closing::Private(progress.entry, file))?;
                }
            }
            (Continuation::Write(mut progress), DiskCompletion::Write(completion)) => {
                let applied = checked(self.engine.apply_write(completion));
                let failed = applied.outcome.failure().is_some();
                if failed {
                    self.record_io_failure(Error::Io);
                }

                let Some((request, _)) = current else {
                    self.retire(Closing::Private(progress.entry, applied.private))?;
                    return Ok(CompletionAction::Done);
                };

                progress.written_bytes += applied.outcome.written_bytes() as u64;
                progress.buffered_bytes = 0;
                request.phase = Phase::Upload(Upload { progress, file: applied.private });

                if !applied.delivered {
                    return Err(Error::State);
                }
                if failed {
                    return Ok(CompletionAction::Close);
                }
            }
            (Continuation::Publish { written_bytes }, DiskCompletion::Publication(completion)) => {
                let succeeded = checked(self.engine.apply_publication(completion));
                let message = if succeeded {
                    response::UPLOAD_CREATED
                } else {
                    self.record_io_failure(Error::Io);
                    response::PUBLICATION_FAILED
                };
                if let Some((request, buffer)) = current {
                    let mut response = Response::encode(buffer, message)?;
                    response.transferred_bytes = written_bytes;
                    request.phase = Phase::Response(response);
                }
            }
            (
                kind @ (Continuation::Open(_)
                | Continuation::Verify { .. }
                | Continuation::Stream { .. }),
                DiskCompletion::Read(completion),
            ) => {
                let mut current = current;
                let output = current
                    .as_mut()
                    .map_or(&mut [][..], |(_, buffer)| &mut **buffer);
                let applied = checked(self.engine.apply_read(completion, output));
                let failure = applied.outcome.failure();
                if let Some(failure) = failure {
                    self.record_io_failure(read_error(failure));
                }

                let read = applied.read;
                let Some((request, buffer)) = current else {
                    self.retire(Closing::Read(read))?;
                    return Ok(CompletionAction::Done);
                };
                if matches!(kind, Continuation::Stream { .. }) {
                    request.phase = Phase::Send(Download {
                        read,
                        output: Output {
                            used_bytes: applied.outcome.read_bytes(),
                            sent_bytes: 0,
                        },
                    });
                    return Ok(if failure.is_some() {
                        CompletionAction::Close
                    } else {
                        CompletionAction::Done
                    });
                }

                let is_verified = read.is_verified();
                let body_bytes = read.body_bytes();
                request.phase = Phase::Verify(read);

                if let Some(failure) = failure {
                    let message = match failure {
                        ReadFailure::ChecksumMismatch => response::CHECKSUM_MISMATCH,
                        ReadFailure::MetadataMismatch => response::CORRUPT_METADATA,
                        ReadFailure::Io => response::READ_FAILED,
                        _ => response::CORRUPT_OBJECT,
                    };
                    request.respond(buffer, message)?;
                } else if is_verified {
                    let used_bytes = response::encode_download_head(buffer, body_bytes)?;
                    request.start_send(Output { used_bytes, sent_bytes: 0 })?;
                }
            }
            (Continuation::Admission(admission), DiskCompletion::Eviction(completion)) => {
                let succeeded = checked(self.engine.apply_eviction(completion));
                if !succeeded {
                    self.record_io_failure(Error::Io);
                }
                if let Some((request, buffer)) = current {
                    if !succeeded {
                        request.respond(buffer, response::UPLOAD_REJECTED)?;
                        return Ok(CompletionAction::Done);
                    }

                    // Resume on the next connection turn, not recursively while draining returns.
                    // Each turn has one bounded victim scan even when workers complete immediately.
                    request.phase = Phase::Admitting(admission);
                }
            }
            (Continuation::Cleanup, DiskCompletion::Eviction(completion)) => {
                if !checked(self.engine.apply_eviction(completion)) {
                    self.record_io_failure(Error::Io);
                }
            }
            (Continuation::Cleanup, DiskCompletion::Cleanup(completion)) => {
                let succeeded = checked(self.engine.apply_cleanup(completion));
                if !succeeded {
                    self.record_io_failure(Error::Io);
                }
            }
            (Continuation::Close, DiskCompletion::Close(completion)) => {
                checked(self.engine.apply_close(completion));
            }
            _ => fatal_invariant(),
        }
        Ok(CompletionAction::Done)
    }

    /// Transfers the close owner to the driver even if scheduling fails. Credit pressure leaves
    /// a descriptor in close debt. A descriptor-free read can release its pin at preparation.
    /// Descriptor-bearing work keeps its pin or fence until close application.
    pub(super) fn retire(&mut self, closing: Closing<File>) -> Result<(), Error> {
        let slot = self
            .closing
            .iter_mut()
            .find(|slot| slot.is_none())
            .unwrap_or_else(|| fatal_invariant());
        *slot = Some(closing);

        self.schedule_closes()
    }

    fn schedule_closes(&mut self) -> Result<(), Error> {
        for index in 0..self.closing.len() {
            let Some(closing) = self.closing[index].take() else {
                continue;
            };
            match self.engine.prepare_close(closing) {
                Ok(Some(job)) => {
                    self.enqueue(DiskJob::Close(job), Continuation::Close);
                }
                Ok(None) => {}
                Err(rejected) => {
                    let (error, closing) = rejected.into_parts();
                    self.closing[index] = Some(closing);
                    if error != OperationError::OperationsFull {
                        return Err(operation_error(error));
                    }
                    break;
                }
            }
        }
        Ok(())
    }

    /// Gives descriptor closes first use of credits, then advances one bounded cleanup scan.
    /// Only a finished sweep starts the delay before another sweep.
    pub(super) fn maintenance(&mut self) -> Result<(), Error> {
        self.schedule_closes()?;

        if self.cleanup_sweep_complete() {
            if self.now_ms() < self.cleanup_next_ms {
                return Ok(());
            }
            self.cleanup_cursor = 0;
        }
        self.cleanup_step()?;
        if self.cleanup_sweep_complete() {
            self.cleanup_next_ms = self.now_ms().saturating_add(100);
        }
        Ok(())
    }

    /// Resolves cancellation and inspection through the exact live operation.
    pub(super) fn waiter(&self, id: OperationId) -> (ConnectionPhase, Owner, u64) {
        self.pending_by_id(id).continuation.waiter()
    }

    /// Projects the connection's applied facts.
    pub(super) fn connection_view(
        &self,
        slot: usize,
        connection: &Connection,
    ) -> Option<ConnectionView> {
        let request = connection.request.as_ref()?;
        Some(request.view(slot, |id| self.waiter(id)))
    }

    fn pending_by_id(&self, id: OperationId) -> &Pending {
        self.pending
            .iter()
            .flatten()
            .find(|pending| pending.id == id)
            .unwrap_or_else(|| fatal_invariant())
    }

    /// Every worker must still have a setup or write that was already stalled at `at_ms`.
    /// A waiter keeps its original observation time so a replacement job cannot prolong its wait.
    /// Started and completion are applied in order even when the request has disconnected.
    pub(super) fn uploads_stalled_at(&self, at_ms: u64) -> bool {
        self.pending
            .iter()
            .flatten()
            .filter(|pending| {
                matches!(
                    pending.continuation,
                    Continuation::Setup(_) | Continuation::Write(_)
                ) && pending
                    .started_ms
                    .is_some_and(|start| at_ms.saturating_sub(start) >= UPLOAD_STALL_MS)
            })
            .count()
            == self.executor.worker_count()
    }

    /// A competing pressure owner or close debt can delay the final EOF check after recovery.
    /// Keep the deferred marker for that check, but stop spending read-ahead on this wait.
    pub(super) fn worker_wait_since_ms(&self, admission: &Admission) -> Option<u64> {
        let AdmissionState::Deferred { since_ms } = admission.state else {
            return None;
        };
        self.uploads_stalled_at(since_ms).then_some(since_ms)
    }

    /// Admission waits start their own delay. For jobs the delay includes queue time.
    pub(super) fn read_ahead_range(&self, request: &Request) -> Option<Range<usize>> {
        let suffix = &request.suffix;
        let (remaining, since_ms) = match &request.phase {
            Phase::Admitting(admission) => (
                admission.remaining_input(suffix),
                self.worker_wait_since_ms(admission)?,
            ),
            Phase::Pending { operation } => {
                let pending = self.pending_by_id(*operation);
                let progress = match &pending.continuation {
                    Continuation::Setup(progress) | Continuation::Write(progress) => progress,
                    _ => return None,
                };
                (progress.remaining_input(suffix), pending.enqueued_ms)
            }
            _ => return None,
        };
        connection::read_ahead_range(
            suffix.end,
            request.suffix_limit,
            remaining,
            self.now_ms().saturating_sub(since_ms),
        )
    }

    /// Reports whether a deferred upload still needs bytes from its peer. Counts buffered input
    /// as received, even when the driver has not applied its write yet.
    pub(super) fn pending_incomplete_upload(&self, request: &Request) -> bool {
        if let Phase::Admitting(admission) = &request.phase {
            return admission.remaining_input(&request.suffix) > 0;
        }
        if let Phase::CreatingUpload(progress) = &request.phase {
            return progress.remaining_input(&request.suffix) > 0;
        }
        let Some(id) = request.pending_operation() else {
            return false;
        };
        match &self.pending_by_id(id).continuation {
            Continuation::Setup(progress) | Continuation::Write(progress) => {
                progress.remaining_input(&request.suffix) > 0
            }
            Continuation::Admission(admission) => admission.remaining_input(&request.suffix) > 0,
            _ => false,
        }
    }

    /// Reports close owners still held by the driver before close preparation. Issued closes are
    /// tracked separately and may still own pins or fences when this returns false.
    pub(super) fn has_close_debt(&self) -> bool {
        self.closing.iter().any(Option::is_some)
    }
}

/// Returns the success value or aborts before unwinding can drop the rejected resources.
/// Use only when rejection means an invariant is broken.
fn checked<T, E>(result: Result<T, E>) -> T {
    match result {
        Ok(value) => value,
        Err(_retained) => fatal_invariant(),
    }
}

/// Fatal-child scenario: omit `finished` so the real eviction result is rejected at application.
#[cfg(test)]
pub(super) fn apply_unrecorded_eviction(server: &mut Server, marker: &std::path::Path) -> ! {
    let Some(Event::Started(id)) = server.executor.try_next().unwrap() else {
        panic!("expected eviction start");
    };
    server.engine.executing(id).unwrap();
    let Some(Event::Completed(returned)) = server.executor.try_next().unwrap() else {
        panic!("expected eviction result");
    };
    let pressure = server.engine.operations().pressure_admission.unwrap();
    assert_eq!(pressure.pending, Some(id));
    let pending = server.pending.iter_mut().find_map(Option::take).unwrap();
    assert_eq!(pending.id, id);
    assert_eq!(returned.id(), id);
    assert!(matches!(pending.continuation, Continuation::Admission(_)));

    std::fs::write(marker, b"filesystem owner reached").unwrap();
    let _result = server.apply_return(pending.continuation, returned, None);
    std::process::exit(19);
}

#[test]
fn unit_pending_request_mapping_retains_cancellation_and_progress() {
    use kuna_core::{Config, Key};
    use kuna_engine::{AdmissionStart, Engine, Limits};

    let mut engine = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    let upload = engine.begin_upload(Key::Probe, 10).unwrap();
    let progress = UploadProgress {
        id: upload,
        entry: engine.upload(upload).unwrap().entry(),
        body_bytes: 10,
        written_bytes: 0,
        buffered_bytes: 0,
    };
    let key = Key::object(&[b'a'; 64]).unwrap();
    engine.recover_value(key, 10, [1; 32]).unwrap();
    let open = engine.prepare_read::<()>(key).unwrap().unwrap();
    let reader = open.reader();
    let mut admission_engine = Engine::new(Config::standard(58), Limits::default()).unwrap();
    admission_engine.recover_value(key, 10, [1; 32]).unwrap();
    let AdmissionStart::Reclaim(admission) =
        admission_engine.begin_admission(Key::Probe, 10).unwrap()
    else {
        panic!("expected pressure");
    };
    let cases = [
        (
            Continuation::Setup(progress),
            ConnectionPhase::Headers,
            0,
            Owner::Reservation(upload),
        ),
        (
            Continuation::Write(UploadProgress {
                written_bytes: 4,
                buffered_bytes: 3,
                ..progress
            }),
            ConnectionPhase::Upload,
            4,
            Owner::Reservation(upload),
        ),
        (
            Continuation::Publish { written_bytes: 10 },
            ConnectionPhase::Upload,
            10,
            Owner::None,
        ),
        (
            Continuation::Open(reader),
            ConnectionPhase::Headers,
            0,
            Owner::Reader(reader),
        ),
        (
            Continuation::Verify { reader, verified_bytes: 6 },
            ConnectionPhase::Verify,
            6,
            Owner::Reader(reader),
        ),
        (
            Continuation::Stream { reader, streamed_bytes: 8 },
            ConnectionPhase::Send,
            8,
            Owner::Reader(reader),
        ),
        (
            Continuation::Admission(Admission {
                key: Key::Probe,
                body_bytes: 10,
                initial_bytes: 0,
                state: AdmissionState::Reclaiming(admission),
            }),
            ConnectionPhase::Headers,
            0,
            Owner::Admission(admission),
        ),
    ];

    for (continuation, tag, progress, owner) in cases {
        let (phase, actual, bytes) = continuation.waiter();
        assert_eq!((phase, bytes), (tag, progress));
        match (actual, owner) {
            (Owner::None, Owner::None) => {}
            (Owner::Reservation(a), Owner::Reservation(b)) => assert_eq!(a, b),
            (Owner::Reader(a), Owner::Reader(b)) => assert_eq!(a, b),
            (Owner::Admission(a), Owner::Admission(b)) => assert_eq!(a, b),
            _ => panic!("incorrect cancellation owner"),
        }
    }
    assert!(engine.rollback_read(open).unwrap().is_none());
    admission_engine.cancel_admission(admission).unwrap();
}
