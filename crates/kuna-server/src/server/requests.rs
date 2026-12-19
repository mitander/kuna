//! HTTP routing and bounded progression of data requests on the existing Server owner.
//!
//! Request phases prepare Engine jobs and retain their resources under pressure. Completion routing
//! stays in jobs, while polling supplies readiness, deadlines and opportunities to make progress.

use std::{io, ops::Range};

use kuna_core::{Failure, Key};
use kuna_engine::{AdmissionProgress, AdmissionStart, OperationError};
use rustix::event::PollFlags;

use super::{
    Admission, Connection, ConnectionAction, DiskJob, Download, Error, Output, Phase, Request,
    Server, Upload, UploadProgress,
    connection::{AdmissionState, PendingRequest},
    jobs::Continuation,
    nonblocking_read, operation_error, read_rejection, receive, response, send, upload_rejection,
};
use crate::{
    files::TRANSFER_BYTES,
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

// Cap the publication slots scanned in one turn so reclamation yields back to polling.
const ADMISSION_SCAN_MAX: usize = 16;

const COLLECTION_BODY_BYTES_MAX: u64 = 1024;

impl Server {
    /// Advances one bounded request turn. Polling owns deadlines, disconnects and final closure.
    /// Pending PUTs can buffer input but only the job driver advances their phase. Inspection
    /// leaves the request in Headers so the caller can capture all slots before responding.
    pub(super) fn step_connection(
        &mut self,
        connection: &mut Connection,
        events: PollFlags,
    ) -> Result<ConnectionAction, Error> {
        self.event_position = self.event_position.saturating_add(1);
        let request = connection.request.as_mut().ok_or(Error::State)?;
        let buffer = &mut connection.buffer;
        match &mut request.phase {
            Phase::Headers { used_bytes } => {
                if !events.contains(PollFlags::IN) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                let Some(count) = receive(
                    &request.socket,
                    &mut connection.request_prefix[*used_bytes..],
                )?
                else {
                    return Ok(ConnectionAction::KeepOpen);
                };
                if count == 0 {
                    return Ok(ConnectionAction::Close);
                }

                *used_bytes += count;
                let received = &connection.request_prefix[..*used_bytes];
                if let Some(head_bytes) = protocol::complete_head_bytes(received) {
                    return self.handle_request(request, received, head_bytes, buffer);
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(buffer, response::HEAD_TOO_LARGE)?;
                }
            }
            Phase::Admitting(admission) if self.admission_ready(admission) => {
                if matches!(admission.state, AdmissionState::Deferred { .. }) {
                    if admission.queued_input_ends_early(
                        buffer,
                        &mut connection.read_ahead,
                        &mut request.suffix,
                        &mut request.suffix_limit,
                        |bytes| request.socket.read(bytes),
                        || request.socket.peek(&mut [0]),
                    )? {
                        return Ok(ConnectionAction::Close);
                    }
                    admission.state = AdmissionState::Waiting;
                }
                self.continue_admission(request, buffer)?;
            }
            Phase::OpeningRead(key) => {
                let key = *key;
                self.begin_read(request, buffer, key)?;
            }
            Phase::CreatingUpload(_) => self.create_upload(request)?,
            Phase::Upload(Upload { progress, .. }) => {
                if progress.written_bytes == progress.body_bytes {
                    self.publish_upload(request)?;
                } else if progress.buffered_bytes > 0 {
                    let count = progress.buffered_bytes;
                    self.write_upload_chunk(request, buffer, count)?;
                } else if !request.suffix.is_empty() {
                    // Move a prefix into ordinary transfer storage. A rejected write keeps it there.
                    let count = request.suffix.len().min(TRANSFER_BYTES);
                    let start = request.suffix.start;
                    buffer[..count].copy_from_slice(&connection.read_ahead[start..start + count]);
                    request.suffix.start += count;
                    self.write_upload_chunk(request, buffer, count)?;
                } else if events.contains(PollFlags::IN) {
                    let wanted = usize::try_from(
                        (progress.body_bytes - progress.written_bytes).min(TRANSFER_BYTES as u64),
                    )
                    .expect("receive length is bounded by the usize transfer-buffer capacity");
                    let Some(count) = receive(&request.socket, &mut buffer[..wanted])? else {
                        return Ok(ConnectionAction::KeepOpen);
                    };
                    if count == 0 {
                        return Ok(ConnectionAction::Close);
                    }
                    self.write_upload_chunk(request, buffer, count)?;
                }
            }
            Phase::Verify(_) => {
                let read = request.take_read()?;
                let verified_bytes = read.verified_bytes();
                let reader = read.reader();
                let job = match self.engine.prepare_verification(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Verify(read);
                        return if pressure(error) {
                            Ok(ConnectionAction::KeepOpen)
                        } else {
                            Err(operation_error(error))
                        };
                    }
                };
                request.wait(
                    job.id(),
                    PendingRequest::Verification { reader, verified_bytes },
                );
                self.enqueue(DiskJob::Read(job), Continuation::Verify)?;
            }
            Phase::Send(download) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if download.output.sent_bytes < download.output.used_bytes {
                    // Stream progress counts bytes read from disk, including this pending buffer.
                    let on_drain = if download.read.streamed_bytes() == download.read.body_bytes() {
                        ConnectionAction::Close
                    } else {
                        ConnectionAction::KeepOpen
                    };
                    return send(buffer, &mut download.output, on_drain, |bytes| {
                        request.socket.write(bytes)
                    });
                }
                let read = request.take_read()?;
                let streamed_bytes = read.streamed_bytes();
                let reader = read.reader();
                let job = match self.engine.prepare_stream(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Send(Download {
                            read,
                            output: Output { used_bytes: 0, sent_bytes: 0 },
                        });
                        return if pressure(error) {
                            Ok(ConnectionAction::KeepOpen)
                        } else {
                            Err(operation_error(error))
                        };
                    }
                };
                request.wait(
                    job.id(),
                    PendingRequest::Streaming { reader, streamed_bytes },
                );
                self.enqueue(DiskJob::Read(job), Continuation::Stream)?;
            }
            Phase::Response(response) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                return send(
                    buffer,
                    &mut response.output,
                    ConnectionAction::Close,
                    |bytes| request.socket.write(bytes),
                );
            }
            Phase::Pending { .. } | Phase::Admitting(_) => {
                if events.contains(PollFlags::IN)
                    && let Some(range) = self.read_ahead_range(request)
                    && let Some(count) =
                        receive(&request.socket, &mut connection.read_ahead[range])?
                {
                    if count == 0 {
                        return Ok(ConnectionAction::Close);
                    }
                    request.suffix.end += count;
                }
            }
        }
        Ok(ConnectionAction::KeepOpen)
    }

    fn handle_request(
        &mut self,
        request: &mut Request,
        received: &[u8],
        head_bytes: usize,
        buffer: &mut [u8],
    ) -> Result<ConnectionAction, Error> {
        let head = match protocol::parse(&received[..head_bytes]) {
            Ok(head) => head,
            Err(_) => {
                request.respond(buffer, response::INVALID_REQUEST)?;
                return Ok(ConnectionAction::KeepOpen);
            }
        };
        let route = match protocol::route(head.target) {
            Ok(route) => route,
            Err(_) => {
                request.respond(buffer, response::NOT_FOUND)?;
                return Ok(ConnectionAction::KeepOpen);
            }
        };
        let body_bytes = head.content_length.unwrap_or(0);

        match route {
            Route::Inspection(slot) => {
                if head.method != Method::Get || body_bytes != 0 {
                    request.respond(buffer, response::METHOD_NOT_ALLOWED)?;
                } else {
                    return Ok(ConnectionAction::Inspect { page_start: slot });
                }
            }
            Route::Collection => {
                if body_bytes > COLLECTION_BODY_BYTES_MAX {
                    request.respond(buffer, response::COLLECTION_TOO_LARGE)?;
                    return Ok(ConnectionAction::KeepOpen);
                }
                let body_bytes = usize::try_from(body_bytes)
                    .expect("validated collection bodies are at most 1024 bytes");
                if body_bytes > HEADER_BYTES_MAX - head_bytes {
                    request.respond(buffer, response::HEAD_TOO_LARGE)?;
                    return Ok(ConnectionAction::KeepOpen);
                }

                if received.len() - head_bytes < body_bytes {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if head.method != Method::Propfind {
                    request.respond(buffer, response::METHOD_NOT_ALLOWED)?;
                    return Ok(ConnectionAction::KeepOpen);
                }

                let mut output = [0; response::COLLECTION_BYTES_MAX];
                let message = response::collection(&mut output, head.target)?;
                request.respond(buffer, message)?;
            }
            Route::Object(key) => match head.method {
                Method::Put => {
                    let Some(body_bytes) = head.content_length else {
                        request.respond(buffer, response::LENGTH_REQUIRED)?;
                        return Ok(ConnectionAction::KeepOpen);
                    };
                    let initial = &received[head_bytes..];
                    if initial.len() as u64 > body_bytes {
                        request.respond(buffer, response::INVALID_BODY)?;
                        return Ok(ConnectionAction::KeepOpen);
                    }
                    self.begin_upload(request, buffer, key, body_bytes, initial)?
                }
                Method::Get => {
                    if body_bytes != 0 {
                        request.respond(buffer, response::INVALID_BODY)?;
                        return Ok(ConnectionAction::KeepOpen);
                    }
                    self.begin_read(request, buffer, key)?
                }
                _ => request.respond(buffer, response::METHOD_NOT_ALLOWED)?,
            },
        }
        Ok(ConnectionAction::KeepOpen)
    }

    /// Retains the initial body prefix while admission or private-file setup waits for capacity.
    pub(super) fn begin_upload(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
        body_bytes: u64,
        initial: &[u8],
    ) -> Result<(), Error> {
        let now_ms = self.now_ms();
        let defer =
            self.uploads_stalled_at(now_ms) && self.engine.can_defer_admission(key, body_bytes);
        buffer[..initial.len()].copy_from_slice(initial);
        request.phase = Phase::Admitting(Admission {
            key,
            body_bytes,
            initial_bytes: initial.len(),
            state: if defer {
                AdmissionState::Deferred { since_ms: now_ms }
            } else {
                AdmissionState::Waiting
            },
        });
        if defer {
            return Ok(());
        }
        self.continue_admission(request, buffer)
    }

    /// Poll and dispatch agree on when this request can advance without a socket event.
    pub(super) fn admission_ready(&self, admission: &Admission) -> bool {
        !self.has_close_debt()
            && self.engine.admission_owner() == admission.pressure()
            && self.worker_wait_since_ms(admission).is_none()
    }

    fn continue_admission(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
    ) -> Result<(), Error> {
        if self.has_close_debt() {
            return Ok(());
        }
        let Phase::Admitting(admission) = &mut request.phase else {
            return Err(Error::State);
        };
        let id = if let Some(owner) = admission.pressure() {
            match self.engine.progress_admission(owner, ADMISSION_SCAN_MAX) {
                Ok(AdmissionProgress::Reserved(upload)) => upload,
                Ok(AdmissionProgress::Evict(job)) => {
                    let Phase::Admitting(admission) =
                        std::mem::replace(&mut request.phase, Phase::Headers { used_bytes: 0 })
                    else {
                        return Err(Error::State);
                    };
                    request.wait(job.id(), PendingRequest::Admission { admission: owner });
                    return self.enqueue(DiskJob::Evict(job), Continuation::Admission(admission));
                }
                Ok(AdmissionProgress::Continue) | Err(OperationError::OperationsFull) => {
                    return Ok(());
                }
                Err(OperationError::Core(failure)) => {
                    admission.state = AdmissionState::Waiting;
                    return request.respond(buffer, upload_rejection(failure.into())?);
                }
                Err(error) => return Err(operation_error(error)),
            }
        } else {
            match self
                .engine
                .begin_admission(admission.key, admission.body_bytes)
            {
                Ok(AdmissionStart::Reserved(upload)) => upload,
                Ok(AdmissionStart::WaitForPressure) => return Ok(()),
                Ok(AdmissionStart::Reclaim(owner)) => {
                    admission.state = AdmissionState::Reclaiming(owner);
                    return Ok(());
                }
                Err(failure) => return request.respond(buffer, upload_rejection(failure.into())?),
            }
        };

        request.phase = Phase::CreatingUpload(UploadProgress {
            id,
            entry: self.engine.upload(id).ok_or(Error::State)?.entry(),
            body_bytes: admission.body_bytes,
            written_bytes: 0,
            buffered_bytes: admission.initial_bytes,
        });
        self.create_upload(request)
    }

    fn create_upload(&mut self, request: &mut Request) -> Result<(), Error> {
        let Phase::CreatingUpload(start) = request.phase else {
            return Err(Error::State);
        };
        let job = match self.engine.prepare_setup(start.id) {
            Ok(job) => job,
            Err(OperationError::OperationsFull) => return Ok(()),
            Err(error) => return Err(operation_error(error)),
        };

        request.wait(job.id(), PendingRequest::Setup { upload: start.id });
        self.enqueue(DiskJob::Setup(job), Continuation::Setup(start))
    }

    /// Prepares a pinned open or waits for a same-key fence. Waiting keeps the slot and deadline
    /// without claiming a pin or credit.
    pub(super) fn begin_read(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
    ) -> Result<(), Error> {
        let job = match self.engine.prepare_read(key) {
            Ok(Some(job)) => job,
            Ok(None) => return request.respond(buffer, response::OBJECT_NOT_FOUND),
            Err(OperationError::Core(Failure::Busy)) => {
                request.phase = Phase::OpeningRead(key);
                return Ok(());
            }
            Err(OperationError::OperationsFull | OperationError::BuffersFull) => {
                return request.respond(buffer, response::READ_UNAVAILABLE);
            }
            Err(OperationError::Core(failure)) => {
                return request.respond(buffer, read_rejection(failure)?);
            }
            Err(error) => return Err(operation_error(error)),
        };

        request.wait(job.id(), PendingRequest::ReadOpen { reader: job.reader() });
        self.enqueue(DiskJob::Open(job), Continuation::Open)
    }

    /// Transfers the private file into a write job. Under pressure, retains the file and its
    /// buffered prefix with the request.
    pub(super) fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        count_bytes: usize,
    ) -> Result<(), Error> {
        let Upload { mut progress, file } = request.take_upload()?;
        progress.buffered_bytes = count_bytes;
        let job = match self
            .engine
            .prepare_write(progress.id, file, &buffer[..count_bytes])
        {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                request.phase = Phase::Upload(Upload { progress, file });
                return if pressure(error) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };

        self.queue_upload_write(request, job, progress)
    }

    /// Prepares publication only after close debt settles. Rejection restores the private owner.
    pub(super) fn publish_upload(&mut self, request: &mut Request) -> Result<(), Error> {
        if self.has_close_debt() {
            return Ok(());
        }
        let Upload { progress, file } = request.take_upload()?;
        let job = match self.engine.prepare_publication(progress.id, file) {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                request.phase = Phase::Upload(Upload { progress, file });
                return if pressure(error) || error == OperationError::Core(Failure::Busy) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };

        request.wait(job.id(), PendingRequest::Publication);
        self.enqueue(
            DiskJob::PublishClosed(job),
            Continuation::Publish {
                upload: progress.id,
                entry: progress.entry,
                written_bytes: progress.written_bytes,
            },
        )
    }
}

impl Admission {
    // Only the first admission attempt after a worker wait can consume this extra socket turn.
    // No writes have started, so the entire suffix still follows the initial transfer prefix.
    fn queued_input_ends_early(
        &mut self,
        buffer: &mut [u8],
        ahead: &mut [u8],
        suffix: &mut Range<usize>,
        suffix_limit: &mut usize,
        mut read: impl FnMut(&mut [u8]) -> io::Result<usize>,
        peek: impl FnOnce() -> io::Result<usize>,
    ) -> Result<bool, Error> {
        let missing = self.remaining_input(suffix);
        if missing == 0 {
            return Ok(false);
        }
        let wanted = usize::try_from(missing.min(TRANSFER_BYTES as u64))
            .expect("one socket turn fits in the transfer buffer");

        // Make room only for this turn. Compact once, without returning spent read-ahead.
        let free = ahead.len() - suffix.end;
        let moved = wanted
            .saturating_sub(free)
            .min(buffer.len() - self.initial_bytes);
        if moved > 0 {
            let end = self.initial_bytes + moved;
            buffer[self.initial_bytes..end].copy_from_slice(&ahead[..moved]);
            ahead.copy_within(moved..suffix.end, 0);
            self.initial_bytes = end;
            suffix.end -= moved;
            *suffix_limit -= moved;
        }

        let stop = (suffix.end + wanted).min(ahead.len());
        for _ in 0..4 {
            if suffix.end == stop {
                break;
            }
            match nonblocking_read(read(&mut ahead[suffix.end..stop]))? {
                Some(0) => return Ok(true),
                Some(count) => {
                    suffix.end += count;
                    *suffix_limit = (*suffix_limit).max(suffix.end);
                }
                None => break,
            }
        }

        // EOF can sit exactly at the byte or syscall bound. Don't consume another byte to check.
        Ok(self.remaining_input(suffix) > 0 && nonblocking_read(peek())? == Some(0))
    }
}

fn pressure(error: OperationError) -> bool {
    matches!(
        error,
        OperationError::OperationsFull | OperationError::BuffersFull
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unit_deferred_read_stops_at_one_turn_or_the_spare_transfer_space() {
        // Independent limits: prefix, suffix, newly readable bytes, remaining delayed allowance.
        for (prefix, before, room, left) in
            [(3, 0, 65_536, 196_608), (3, 200_000, 65_536, 0), (8037, 262_144, 57_499, 0)]
        {
            for extra in [0, 1] {
                let mut connection = Connection::new();
                let mut suffix = 0..before;
                let mut limit = 262_144;
                let mut admission = Admission {
                    key: Key::Probe,
                    body_bytes: (prefix + before + room + 1) as u64,
                    initial_bytes: prefix,
                    state: AdmissionState::Deferred { since_ms: 0 },
                };
                let body: Vec<_> = (0_u8..251)
                    .cycle()
                    .take(prefix + before + room + extra)
                    .collect();
                connection.buffer[..prefix].copy_from_slice(&body[..prefix]);
                connection.read_ahead[..before].copy_from_slice(&body[prefix..prefix + before]);
                let queued = &body[prefix + before..];
                let eof = admission
                    .queued_input_ends_early(
                        &mut connection.buffer,
                        &mut connection.read_ahead,
                        &mut suffix,
                        &mut limit,
                        |bytes| {
                            assert_eq!(bytes.len(), room);
                            bytes.copy_from_slice(&queued[..room]);
                            Ok(room)
                        },
                        || Ok(extra),
                    )
                    .unwrap();
                assert_eq!(eof, extra == 0);
                assert_eq!(admission.remaining_input(&suffix), 1);
                assert_eq!(limit - suffix.end, left);
                let received =
                    [&connection.buffer[..admission.initial_bytes], &connection.read_ahead[suffix]]
                        .concat();
                assert_eq!(received, body[..prefix + before + room]);
            }
        }
    }

    #[test]
    fn unit_deferred_read_bounds_short_reads_and_distinguishes_eof_from_an_open_sender() {
        for end in [
            Ok(0),
            Ok(1),
            Err(io::ErrorKind::WouldBlock),
            Err(io::ErrorKind::Interrupted),
            Err(io::ErrorKind::ConnectionReset),
        ] {
            let mut connection = Connection::new();
            let mut suffix = 0..0;
            let mut limit = 262_144;
            let mut admission = Admission {
                key: Key::Probe,
                body_bytes: 5,
                initial_bytes: 0,
                state: AdmissionState::Deferred { since_ms: 0 },
            };
            let mut input = b"abcd".iter();
            let result = admission.queued_input_ends_early(
                &mut connection.buffer,
                &mut connection.read_ahead,
                &mut suffix,
                &mut limit,
                |bytes| {
                    bytes[0] = *input.next().unwrap();
                    Ok(1)
                },
                || end.map_err(Into::into),
            );
            assert_eq!(
                result,
                match end {
                    Ok(0) => Ok(true),
                    Err(io::ErrorKind::ConnectionReset) => Err(Error::Io),
                    _ => Ok(false),
                }
            );
            assert_eq!(&connection.read_ahead[suffix], b"abcd");
        }
    }
}
