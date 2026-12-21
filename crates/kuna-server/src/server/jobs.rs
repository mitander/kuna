//! The driver matches disk results by operation ID. A connection slot can already belong to a
//! different request by the time a worker finishes.
//!
//! The driver retries unissued jobs in bounded turns and applies results even after a disconnect.
//! If a close has to wait for an Engine credit, the driver keeps the descriptor as close debt.

use std::{fs::File, ops::Range};

use kuna_engine::{Closing, Engine, OPERATIONS_MAX, OperationError, OperationId, WriteJob};

use super::{
    Admission, CONNECTION_COUNT, Connection, ConnectionView, DiskExecutor, DiskJob, Download,
    EntryState, Error, Output, Phase, ReadFailure, Request, Response, Server, Upload,
    UploadProgress,
    connection::{self, AdmissionState, PendingRequest},
    fatal_invariant, operation_error, read_error, response,
};
use crate::executor::{Event, Returned, work::DiskCompletion};

const UPLOAD_STALL_MS: u64 = 2_000;

/// The driver retains the operation ID, timing and continuation independently of the socket.
/// Only the job transfers to the executor on acceptance.
pub(super) struct Pending {
    id: OperationId,
    // Read-ahead delay includes the wait for submission. Stall detection counts only time
    // since the driver applied Started.
    enqueued_ms: u64,
    started_ms: Option<u64>,
    job: Option<DiskJob>,
    continuation: Continuation,
}

/// Request progress or maintenance intent retained while the disk job owns its payload.
/// A missing request suppresses delivery, not application of the physical result.
pub(super) enum Continuation {
    /// Restore or retire the private owner returned by setup.
    Setup(UploadProgress),
    /// Apply body progress and route the returned private owner.
    Write(UploadProgress),
    /// Before acceptance, `upload` lets the driver cancel after rollback. `entry` identifies
    /// any file returned for closure. `written_bytes` preserves progress for inspection.
    Publish {
        upload: kuna_core::UploadId,
        entry: kuna_core::EntryId,
        written_bytes: u64,
    },
    /// Apply a pinned open before starting verification.
    Open,
    /// Apply hash progress before deciding whether the read can stream.
    Verify,
    /// Restore a pinned descriptor and deliver any produced body bytes.
    Stream,
    /// Apply the selected victim outcome before resuming reclamation.
    Admission(Admission),
    /// Settle removal of abandoned private storage or a confirmed corrupt value.
    Cleanup,
    /// Release the pin or fence after physical descriptor retirement.
    Close,
}

impl Pending {
    fn is_put(&self) -> bool {
        matches!(
            self.continuation,
            Continuation::Setup(_)
                | Continuation::Write(_)
                | Continuation::Publish { .. }
                | Continuation::Admission(_)
        )
    }

    fn submit(&mut self, engine: &mut Engine, executor: &mut DiskExecutor) -> Result<(), Error> {
        let job = self.job.take().ok_or(Error::State)?;
        if let Err((error, job)) = job.submit(engine, executor) {
            self.job = Some(job);
            if error != OperationError::Submission {
                return Err(Error::State);
            }
        }
        Ok(())
    }
}

impl Server {
    /// Pairs the request's cancellable upload and acknowledged offset with the prepared write.
    /// The driver keeps the full progress record and must settle the job even after disconnect.
    pub(super) fn queue_upload_write(
        &mut self,
        request: &mut Request,
        job: WriteJob<File>,
        progress: UploadProgress,
    ) -> Result<(), Error> {
        request.wait(
            job.id(),
            PendingRequest::Write {
                upload: progress.id,
                written_bytes: progress.written_bytes,
            },
        );
        self.enqueue(DiskJob::Write(job), Continuation::Write(progress))
    }

    /// Takes a prepared job and its continuation, then attempts nonblocking submission. A full
    /// queue leaves the job here for retry; even an error does not return ownership to the caller.
    pub(super) fn enqueue(
        &mut self,
        job: DiskJob,
        continuation: Continuation,
    ) -> Result<(), Error> {
        let pending = Pending {
            id: job.id(),
            enqueued_ms: self.now_ms(),
            started_ms: None,
            job: Some(job),
            continuation,
        };
        let slot = self
            .pending
            .iter_mut()
            .find(|slot| slot.is_none())
            .unwrap_or_else(|| fatal_invariant());

        // This turn authorizes only this job, not another request's rejected upload.
        slot.insert(pending)
            .submit(&mut self.engine, &mut self.executor)
    }

    /// Applies at most `2 * OPERATIONS_MAX` notifications, including results for disconnected
    /// requests. Schedules closes before retrying other queued submissions.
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
                    let current = connection_index.and_then(|index| {
                        let connection = &mut connections[index];
                        connection
                            .request
                            .as_mut()
                            .map(|request| (request, connection.buffer.as_mut()))
                    });

                    if let Err(failure) = self.apply_return(pending.continuation, returned, current)
                    {
                        if matches!(failure, Error::Core(_) | Error::State) {
                            return Err(failure);
                        }
                        self.record_io_failure(failure);
                        if let Some(index) = connection_index {
                            self.close_connection(&mut connections[index])?;
                        }
                    }
                }
            }
        }

        self.schedule_closes()?;
        self.retry_pending(connections)?;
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

    fn retry_pending(&mut self, connections: &[Connection; CONNECTION_COUNT]) -> Result<(), Error> {
        for index in 0..self.pending.len() {
            let Some(pending) = &self.pending[index] else {
                continue;
            };
            if pending.job.is_none() {
                continue;
            }

            // Returns can free queue space before the poll loop checks deadlines. Leave expired
            // work unissued for close_connection to roll back, even on the final queue check.
            if pending.is_put() {
                let request = connections
                    .iter()
                    .filter_map(|connection| connection.request.as_ref())
                    .find(|request| request.pending_operation() == Some(pending.id))
                    .ok_or(Error::State)?;
                if self.now_ms() >= request.deadline_ms {
                    continue;
                }
            }
            self.pending[index]
                .as_mut()
                .unwrap_or_else(|| fatal_invariant())
                .submit(&mut self.engine, &mut self.executor)?;
        }
        Ok(())
    }

    fn apply_return(
        &mut self,
        continuation: Continuation,
        returned: Returned,
        current: Option<(&mut Request, &mut [u8])>,
    ) -> Result<(), Error> {
        let (completion, _store) = returned.into_parts();
        match (continuation, completion) {
            (Continuation::Setup(progress), DiskCompletion::Setup(completion)) => {
                let applied = checked(self.engine.apply_setup(completion));
                let Some((request, buffer)) = current else {
                    if let Some(file) = applied.private {
                        self.retire(Closing::Private(progress.entry, file))?;
                    }
                    return Ok(());
                };

                if !applied.succeeded {
                    let was_created = applied.private.is_some();
                    if let Some(file) = applied.private {
                        self.retire(Closing::Private(progress.entry, file))?;
                    }
                    request.phase = Phase::Headers { used_bytes: 0 };
                    if was_created {
                        return Err(Error::Io);
                    }
                    self.record_io_failure(Error::Io);
                    return request.respond(buffer, response::FILE_CREATION_FAILED);
                }

                if !applied.delivered {
                    fatal_invariant();
                }
                request.phase = Phase::Upload(Upload {
                    progress,
                    file: applied.private.ok_or(Error::State)?,
                });

                Ok(())
            }
            (Continuation::Write(mut progress), DiskCompletion::Write(completion)) => {
                let applied = checked(self.engine.apply_write(completion));
                let Some((request, _)) = current else {
                    return self.retire(Closing::Private(progress.entry, applied.private));
                };

                progress.written_bytes += applied.outcome.written_bytes() as u64;
                progress.buffered_bytes = 0;
                request.phase = Phase::Upload(Upload { progress, file: applied.private });

                if !applied.delivered {
                    return Err(Error::State);
                }
                if applied.outcome.failure().is_some() {
                    return Err(Error::Io);
                }

                Ok(())
            }
            (
                Continuation::Publish { entry, written_bytes, .. },
                DiskCompletion::Publication(completion),
            ) => {
                let applied = checked(self.engine.apply_publication(completion));
                if let Some(file) = applied.private {
                    self.retire(Closing::Private(entry, file))?;
                }

                let message = if applied.succeeded {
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
                Ok(())
            }
            (
                kind @ (Continuation::Open | Continuation::Verify | Continuation::Stream),
                DiskCompletion::Read(completion),
            ) => {
                let mut current = current;
                let output = current
                    .as_mut()
                    .map_or(&mut [][..], |(_, buffer)| &mut **buffer);
                let applied = checked(self.engine.apply_read(completion, output));
                let read = applied.read;
                let Some((request, buffer)) = current else {
                    return self.retire(Closing::Read(read));
                };

                let failure = applied.outcome.failure();
                if matches!(kind, Continuation::Stream) {
                    request.phase = Phase::Send(Download {
                        read,
                        output: Output {
                            used_bytes: applied.outcome.read_bytes(),
                            sent_bytes: 0,
                        },
                    });
                    return failure.map_or(Ok(()), |failure| Err(read_error(failure)));
                }

                let is_verified = read.is_verified();
                let body_bytes = read.body_bytes();
                request.phase = Phase::Verify(read);

                if let Some(failure) = failure {
                    self.record_io_failure(read_error(failure));
                    let message = match failure {
                        ReadFailure::ChecksumMismatch => response::CHECKSUM_MISMATCH,
                        ReadFailure::MetadataMismatch => response::CORRUPT_METADATA,
                        ReadFailure::Io => response::READ_FAILED,
                        _ => response::CORRUPT_OBJECT,
                    };
                    return request.respond(buffer, message);
                }

                if is_verified {
                    let used_bytes = response::encode_download_head(buffer, body_bytes)?;
                    request.start_send(Output { used_bytes, sent_bytes: 0 })?;
                }
                Ok(())
            }
            (Continuation::Admission(admission), DiskCompletion::Eviction(completion)) => {
                let succeeded = self
                    .engine
                    .apply_eviction(completion)
                    .map_err(|_| Error::State)?;
                if !succeeded {
                    self.record_io_failure(Error::Io);
                }
                if let Some((request, buffer)) = current {
                    if !succeeded {
                        request.phase = Phase::Headers { used_bytes: 0 };
                        return request.respond(buffer, response::UPLOAD_REJECTED);
                    }

                    // Resume on the next connection turn, not recursively while draining returns.
                    // Each turn has one bounded victim scan even when workers complete immediately.
                    request.phase = Phase::Admitting(admission);
                }
                Ok(())
            }
            (Continuation::Cleanup, DiskCompletion::Eviction(completion)) => {
                if !checked(self.engine.apply_eviction(completion)) {
                    self.record_io_failure(Error::Io);
                }
                Ok(())
            }
            (Continuation::Cleanup, DiskCompletion::Cleanup(completion)) => {
                let succeeded = checked(self.engine.apply_cleanup(completion));
                if !succeeded {
                    self.record_io_failure(Error::Io);
                }
                Ok(())
            }
            (Continuation::Close, DiskCompletion::Close(completion)) => {
                checked(self.engine.apply_close(completion));
                Ok(())
            }
            _ => fatal_invariant(),
        }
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
                Ok(Some(job)) => self.enqueue(DiskJob::Close(job), Continuation::Close)?,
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

        if self.cleanup_remaining == 0 {
            if self.now_ms() < self.cleanup_next_ms {
                return Ok(());
            }
            self.cleanup_remaining = self.engine.config().entries_max;
        }
        self.cleanup_step()?;
        if self.cleanup_remaining == 0 {
            self.cleanup_next_ms = self.now_ms().saturating_add(100);
        }
        Ok(())
    }

    /// Rolls back rejected PUT work before the request cancels its reservation or admission.
    /// Only publication keeps its cancellation identity here. Accepted jobs must still settle.
    pub(super) fn cancel_unissued_upload(&mut self, id: OperationId) -> Result<(), Error> {
        let Some(slot) = self.pending.iter_mut().find(|slot| {
            slot.as_ref().is_some_and(|pending| {
                pending.id == id && pending.job.is_some() && pending.is_put()
            })
        }) else {
            return Ok(());
        };
        let Pending { job, continuation, .. } = slot.take().unwrap_or_else(|| fatal_invariant());
        match (job, continuation) {
            (Some(DiskJob::Setup(job)), Continuation::Setup(_)) => {
                checked(self.engine.rollback_setup(job))
            }
            (Some(DiskJob::Write(job)), Continuation::Write(progress)) => {
                let file = checked(self.engine.rollback_write(job));
                return self.retire(Closing::Private(progress.entry, file));
            }
            (Some(DiskJob::PublishClosed(job)), Continuation::Publish { upload, entry, .. }) => {
                let file = checked(self.engine.rollback_publication(job));
                self.retire(Closing::Private(entry, file))?;
                self.engine.cancel_upload(upload)?;
                return Ok(());
            }
            (Some(DiskJob::Evict(job)), Continuation::Admission(_)) => {
                checked(self.engine.rollback_eviction(job))
            }
            _ => fatal_invariant(),
        }
        self.schedule_closes()
    }

    /// Projects the connection's applied facts. A suspended publication must still have a
    /// driver continuation under the same operation identity.
    pub(super) fn connection_view(
        &self,
        slot: usize,
        connection: &Connection,
    ) -> Option<ConnectionView> {
        let request = connection.request.as_ref()?;
        Some(request.view(slot, |id| match self.pending_by_id(id) {
            Some(Pending {
                continuation: Continuation::Publish { written_bytes, .. },
                ..
            }) => *written_bytes,
            _ => fatal_invariant(),
        }))
    }

    fn pending_by_id(&self, id: OperationId) -> Option<&Pending> {
        self.pending
            .iter()
            .flatten()
            .find(|pending| pending.id == id)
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
            Phase::Pending { operation, .. } => {
                let pending = self.pending_by_id(*operation)?;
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
        self.pending_by_id(id)
            .is_some_and(|pending| match &pending.continuation {
                Continuation::Setup(progress) | Continuation::Write(progress) => {
                    progress.remaining_input(&request.suffix) > 0
                }
                Continuation::Admission(admission) => {
                    admission.remaining_input(&request.suffix) > 0
                }
                _ => false,
            })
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
