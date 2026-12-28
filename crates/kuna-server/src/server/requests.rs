//! The HTTP driver routes requests and advances each connection one bounded step per turn.
//!
//! The poll loop checks readiness and deadlines. These methods prepare Engine jobs and keep track
//! of what the request still owns while it waits. The `jobs` module handles disk completions.

use std::{io, ops::Range};

use kuna_core::{Failure, Key};
use kuna_engine::{AdmissionProgress, AdmissionStart, OperationError};
use rustix::event::PollFlags;

use super::{
    Admission, Connection, ConnectionAction, DiskJob, Download, Error, Output, Phase, Request,
    Server, Upload, UploadProgress, UploadStep, connection::AdmissionState, jobs::Continuation,
    nonblocking_read, operation_error, read_rejection, receive, response, send, upload_rejection,
};
use crate::{
    files::TRANSFER_BYTES,
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

// Cap the publication slots scanned in one turn so reclamation yields back to polling.
const ADMISSION_SCAN_MAX: usize = 16;

const COLLECTION_BODY_BYTES_MAX: u64 = 1024;

/// The next action on the data listener. PUT borrows only the body bytes already received.
#[derive(Debug, Eq, PartialEq)]
enum DataRequest<'a> {
    NeedMore,
    Inspect(usize),
    Collection(&'a str),
    Get(Key),
    Put {
        key: Key,
        body_bytes: u64,
        prefix: &'a [u8],
    },
}

// The caller passes at most one fixed request prefix. No route here knows about cache state.
fn classify_data(received: &[u8]) -> Result<DataRequest<'_>, response::Message<'static>> {
    let Some(head_bytes) = protocol::complete_head_bytes(received) else {
        return if received.len() == HEADER_BYTES_MAX {
            Err(response::HEAD_TOO_LARGE)
        } else {
            Ok(DataRequest::NeedMore)
        };
    };
    let head = protocol::parse(&received[..head_bytes]).map_err(|_| response::INVALID_REQUEST)?;
    let route = protocol::route(head.target).map_err(|_| response::NOT_FOUND)?;
    let prefix = &received[head_bytes..];
    let body_bytes = head.content_length.unwrap_or(0);

    match route {
        Route::Inspection(slot) if head.method == Method::Get && body_bytes == 0 => {
            Ok(DataRequest::Inspect(slot))
        }
        Route::Inspection(_) => Err(response::METHOD_NOT_ALLOWED),
        Route::Collection => {
            if body_bytes > COLLECTION_BODY_BYTES_MAX {
                return Err(response::COLLECTION_TOO_LARGE);
            }
            let body_bytes = usize::try_from(body_bytes).expect("collection limit fits in usize");
            if body_bytes > HEADER_BYTES_MAX - head_bytes {
                return Err(response::HEAD_TOO_LARGE);
            }
            if prefix.len() < body_bytes {
                return Ok(DataRequest::NeedMore);
            }
            if head.method != Method::Propfind {
                return Err(response::METHOD_NOT_ALLOWED);
            }
            Ok(DataRequest::Collection(head.target))
        }
        Route::Object(key) => match head.method {
            Method::Put => {
                let body_bytes = head.content_length.ok_or(response::LENGTH_REQUIRED)?;
                if prefix.len() as u64 > body_bytes {
                    return Err(response::INVALID_BODY);
                }
                Ok(DataRequest::Put { key, body_bytes, prefix })
            }
            Method::Get if body_bytes == 0 => Ok(DataRequest::Get(key)),
            Method::Get => Err(response::INVALID_BODY),
            _ => Err(response::METHOD_NOT_ALLOWED),
        },
    }
}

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
                match classify_data(received) {
                    Err(message) => request.respond(buffer, message)?,
                    Ok(DataRequest::NeedMore) => {}
                    Ok(DataRequest::Inspect(page_start)) => {
                        return Ok(ConnectionAction::Inspect { page_start });
                    }
                    Ok(DataRequest::Collection(target)) => {
                        let mut output = [0; response::COLLECTION_BYTES_MAX];
                        request.respond(buffer, response::collection(&mut output, target)?)?;
                    }
                    Ok(DataRequest::Get(key)) => self.begin_read(request, buffer, key)?,
                    Ok(DataRequest::Put { key, body_bytes, prefix }) => {
                        self.begin_upload(request, buffer, key, body_bytes, prefix)?;
                    }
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
            Phase::Upload(upload) => {
                let count = match upload.next_step(&request.suffix) {
                    UploadStep::Publish => {
                        self.publish_upload(request)?;
                        return Ok(ConnectionAction::KeepOpen);
                    }
                    UploadStep::Write => upload.progress.buffered_bytes,
                    UploadStep::Receive => {
                        if !events.contains(PollFlags::IN) {
                            return Ok(ConnectionAction::KeepOpen);
                        }
                        let missing = upload.progress.remaining_input(&request.suffix);
                        let wanted = usize::try_from(missing.min(TRANSFER_BYTES as u64))
                            .expect("one socket turn fits in the transfer buffer");
                        let Some(received) = receive(&request.socket, &mut buffer[..wanted])?
                        else {
                            return Ok(ConnectionAction::KeepOpen);
                        };
                        if received == 0 {
                            return Ok(ConnectionAction::Close);
                        }
                        received
                    }
                };
                self.write_upload_chunk(request, &buffer[..count], &connection.read_ahead)?;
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
                self.suspend(
                    request,
                    DiskJob::Read(job),
                    Continuation::Verify { reader, verified_bytes },
                );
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
                self.suspend(
                    request,
                    DiskJob::Read(job),
                    Continuation::Stream { reader, streamed_bytes },
                );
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
                    self.suspend(
                        request,
                        DiskJob::Evict(job),
                        Continuation::Admission(admission),
                    );
                    return Ok(());
                }
                Ok(AdmissionProgress::Continue) | Err(OperationError::OperationsFull) => {
                    return Ok(());
                }
                Err(OperationError::Core(failure)) => {
                    admission.state = AdmissionState::Waiting;
                    return request.respond(buffer, upload_rejection(failure)?);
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
                Err(failure) => return request.respond(buffer, upload_rejection(failure)?),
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

        self.suspend(request, DiskJob::Setup(job), Continuation::Setup(start));
        Ok(())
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

        let reader = job.reader();
        self.suspend(request, DiskJob::Open(job), Continuation::Open(reader));
        Ok(())
    }

    /// Offers the transfer prefix before saved input. Only a prepared job consumes saved bytes.
    pub(super) fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        prefix: &[u8],
        read_ahead: &[u8],
    ) -> Result<(), Error> {
        let bytes = if prefix.is_empty() {
            let saved = &read_ahead[request.suffix.clone()];
            &saved[..saved.len().min(TRANSFER_BYTES)]
        } else {
            prefix
        };
        let Upload { mut progress, file } = request.take_upload()?;
        let job = match self.engine.prepare_write(progress.id, file, bytes) {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                progress.buffered_bytes = prefix.len();
                request.phase = Phase::Upload(Upload { progress, file });
                return if pressure(error) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };

        if prefix.is_empty() {
            request.suffix.start += bytes.len();
        }
        progress.buffered_bytes = bytes.len();
        self.suspend(request, DiskJob::Write(job), Continuation::Write(progress));
        Ok(())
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

        self.suspend(
            request,
            DiskJob::Publish(job),
            Continuation::Publish { written_bytes: progress.written_bytes },
        );
        Ok(())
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
    fn unit_data_prefix_decides_before_any_engine_call() {
        use DataRequest::*;

        let put = b"PUT /rust-ci/v1/.sccache_check HTTP/1.1\r\nContent-Length: 4\r\n\r\nabcd";
        let head_bytes = put.len() - 4;
        for end in 0..head_bytes {
            assert_eq!(classify_data(&put[..end]), Ok(NeedMore), "PUT at {end}");
        }
        for count in 0..=4 {
            let prefix = &b"abcd"[..count];
            assert_eq!(
                classify_data(&put[..head_bytes + count]),
                Ok(Put { key: Key::Probe, body_bytes: 4, prefix }),
            );
        }
        assert_eq!(
            classify_data(b"GET /rust-ci/v1/.sccache_check HTTP/1.1\r\n\r\n"),
            Ok(Get(Key::Probe)),
        );
        assert_eq!(
            classify_data(b"GET /_inspect?slot=7 HTTP/1.1\r\n\r\nx"),
            Ok(Inspect(7))
        );

        // The encoder checks the bytes of each named reply. Here the decision is which one.
        let refusals: &[(&[u8], _)] = &[
            (b"GET /bad HTTP/1.1\r\n\r\n", response::NOT_FOUND),
            (
                b"GET /bad HTTP/1.1\r\nExpect: xxx\r\n\r\n",
                response::INVALID_REQUEST,
            ),
            (
                b"PUT /rust-ci/v1/.sccache_check HTTP/1.1\r\n\r\n",
                response::LENGTH_REQUIRED,
            ),
            (
                b"PUT /rust-ci/v1/.sccache_check HTTP/1.1\r\nContent-Length: 0\r\n\r\nx",
                response::INVALID_BODY,
            ),
            (
                b"GET /_inspect HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
                response::INVALID_REQUEST,
            ),
            (
                b"GET /_inspect?slot=no HTTP/1.1\r\n\r\n",
                response::NOT_FOUND,
            ),
            (
                b"PUT /_inspect HTTP/1.1\r\nContent-Length: 0\r\n\r\n",
                response::METHOD_NOT_ALLOWED,
            ),
            (
                b"GET /_inspect HTTP/1.1\r\nContent-Length: 1\r\n\r\nx",
                response::METHOD_NOT_ALLOWED,
            ),
            (
                b"PROPFIND / HTTP/1.1\r\nDepth: 0\r\nContent-Length: 1025\r\n\r\n",
                response::COLLECTION_TOO_LARGE,
            ),
            (&[b'a'; 8192], response::HEAD_TOO_LARGE),
        ];
        for &(request, reply) in refusals {
            assert_eq!(
                classify_data(request),
                Err(reply),
                "{}",
                String::from_utf8_lossy(request)
            );
        }
    }

    #[test]
    fn unit_collection_waits_for_the_declared_body_even_when_rejecting_the_method() {
        let discovery = b"PROPFIND /rust-ci/ HTTP/1.1\r\nDepth: 0\r\nContent-Length: 3\r\n\r\nabc";
        let create = b"MKCOL / HTTP/1.1\r\nContent-Length: 3\r\n\r\nabc";
        for request in [discovery.as_slice(), create.as_slice()] {
            for end in 0..request.len() {
                assert_eq!(
                    classify_data(&request[..end]),
                    Ok(DataRequest::NeedMore),
                    "at {end}"
                );
            }
        }
        assert_eq!(
            classify_data(discovery),
            Ok(DataRequest::Collection("/rust-ci/"))
        );
        assert_eq!(classify_data(create), Err(response::METHOD_NOT_ALLOWED));
    }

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
