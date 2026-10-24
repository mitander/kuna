//! Synchronous, loopback-only server. One owner applies Engine and namespace transitions.
//!
//! Each socket turn transfers at most 64 KiB, but disk calls have no time bound and can stall every
//! connection. The planned disk workers are not implemented here. Request phases own their
//! resources, including pins kept while sending an error response. Disk work moves through owned
//! Engine jobs and completions before returning to polling.

mod connection;
mod response;

use std::{
    io::{self, Read as _, Write as _},
    net::{Ipv4Addr, TcpListener, TcpStream},
    time::Instant,
};

use kuna_core::{EntryState, Failure, Key, UploadId};
use kuna_engine::{
    Completion, Engine, Job, Limits, OperationError, PrivateFile, ReadFailure, SetupResult,
    Submission,
};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use self::connection::{Connection, Download, Output, Owner, Phase, Request, Response, Upload};
use crate::{
    configuration,
    files::{self, Files, TRANSFER_BYTES},
    inspection::{CAPTURE_BYTES_MAX, CONNECTION_COUNT, Capture, ConnectionView},
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

const REQUEST_LIFETIME_MS: u64 = 10_000;
const CLEANUP_SCAN_MAX: usize = 16;
const COLLECTION_BODY_BYTES_MAX: u64 = 1024;
const POLL_IDLE_TIMEOUT_NS: i64 = 100_000_000;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Error {
    Io,
    UnexpectedEof,
    MetadataMismatch,
    ChecksumMismatch,
    ResponseTooLarge,
    State,
    Encoding,
    Core(Failure),
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ConnectionAction {
    KeepOpen,
    Close,
}

struct Server {
    engine: Engine,
    storage: Files,
    started: Instant,
    cleanup_cursor: usize,
    event_position: u64,
    io_failure_count: u64,
    last_io_failure: Option<&'static str>,
}

/// Recovers owned storage, then opens a loopback listener. Socket work is bounded per turn, but
/// syscall time is not. Broken metadata relationships stop the server instead of allowing more I/O.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let config = configuration::parse(arguments)?;

    let mut engine = Engine::new(config.core, Limits::default())?;
    let storage = Files::open(&config.storage_directory)?;
    storage.recover(&mut engine)?;

    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, config.port))?;
    listener.set_nonblocking(true)?;
    let mut server = Server {
        engine,
        storage,
        started: Instant::now(),
        cleanup_cursor: 0,
        event_position: 0,
        io_failure_count: 0,
        last_io_failure: None,
    };
    let mut connections: [Connection; CONNECTION_COUNT] =
        std::array::from_fn(|_| Connection::new());
    eprintln!(
        "listening {} entries_max={} disk_bytes_max={} core_pool_bytes={} core_pool_bytes_max={}",
        listener.local_addr()?,
        config.core.entries_max,
        config.core.disk_bytes_max,
        config.core_pool_bytes,
        config.core_pool_bytes_max,
    );

    loop {
        let mut poll_fds: [PollFd<'_>; CONNECTION_COUNT + 1] =
            std::array::from_fn(|_| PollFd::new(&listener, PollFlags::empty()));
        poll_fds[0] = PollFd::new(&listener, PollFlags::IN);
        let mut has_pending_verification = false;
        for (index, connection) in connections.iter().enumerate() {
            if let Some(request) = &connection.request {
                let is_sending = matches!(request.phase, Phase::Response(_) | Phase::Send(_));
                poll_fds[index + 1] = PollFd::new(
                    &request.socket,
                    if is_sending {
                        PollFlags::OUT
                    } else {
                        PollFlags::IN
                    },
                );
                has_pending_verification |= matches!(request.phase, Phase::Verify(_));
            }
        }

        let poll_timeout = Timespec {
            tv_sec: 0,
            tv_nsec: if has_pending_verification {
                0
            } else {
                POLL_IDLE_TIMEOUT_NS
            },
        };
        match poll(&mut poll_fds, Some(&poll_timeout)) {
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => continue,
            Err(_) => return Err(Error::Io.into()),
        }
        let is_accept_ready = poll_fds[0].revents().contains(PollFlags::IN);
        let connection_events: [PollFlags; CONNECTION_COUNT] =
            std::array::from_fn(|index| poll_fds[index + 1].revents());

        if is_accept_ready {
            match listener.accept() {
                Ok((socket, _)) => {
                    socket.set_nonblocking(true)?;
                    if let Some(connection) = connections
                        .iter_mut()
                        .find(|connection| connection.request.is_none())
                    {
                        let deadline_ms = server.now_ms().saturating_add(REQUEST_LIFETIME_MS);
                        connection.request = Some(Request::new(socket, deadline_ms));
                    }
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) => {}
                Err(error) => return Err(error.into()),
            }
        }

        for index in 0..CONNECTION_COUNT {
            let Some(request) = &connections[index].request else {
                continue;
            };
            let has_expired = server.now_ms() >= request.deadline_ms;

            // Capture here so connection state and Core state describe the same point in the loop.
            let connection_views = if matches!(request.phase, Phase::Headers { .. }) {
                std::array::from_fn(|slot| connections[slot].view(slot))
            } else {
                [None; CONNECTION_COUNT]
            };

            let connection = &mut connections[index];
            let events = connection_events[index];
            let has_socket_error = events.intersects(PollFlags::ERR | PollFlags::NVAL);
            let connection_action = if has_expired || has_socket_error {
                ConnectionAction::Close
            } else {
                match server.step_connection(connection, events, &connection_views) {
                    Ok(action) => action,

                    // Metadata can no longer be trusted. Closing this socket isn't enough.
                    Err(Error::Core(failure)) => return Err(failure.into()),
                    Err(Error::State) => return Err(Error::State.into()),
                    Err(failure) => {
                        server.record_io_failure(failure);
                        ConnectionAction::Close
                    }
                }
            };

            let has_hangup_without_input =
                events.contains(PollFlags::HUP) && !events.contains(PollFlags::IN);
            if connection_action == ConnectionAction::Close || has_hangup_without_input {
                server.close_connection(connection)?;
            }
        }

        server.cleanup_step()?;
    }
}

impl Server {
    fn now_ms(&self) -> u64 {
        self.started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64
    }

    fn record_io_failure(&mut self, failure: Error) {
        self.io_failure_count = self.io_failure_count.saturating_add(1);
        self.last_io_failure = Some(failure.tag());
    }

    fn close_connection(&mut self, connection: &mut Connection) -> Result<(), Error> {
        let Some(request) = connection.request.take() else {
            return Ok(());
        };

        match request.phase.into_owner() {
            Owner::None => {}
            Owner::Reservation(upload) => {
                self.engine.cancel_upload(upload)?;
            }
            Owner::Upload(upload) => {
                drop(upload.file);
                self.engine.cancel_upload(upload.id)?;
            }
            Owner::Reader(reader) => self.engine.cancel_read(reader).map_err(operation_error)?,
            Owner::Read(read) => self
                .engine
                .close_read(read)
                .map_err(|rejected| operation_error(rejected.into_parts().0))?,
        }

        Ok(())
    }

    fn cleanup_step(&mut self) -> Result<(), Error> {
        let entries_max = self.engine.config().entries_max;
        for _ in 0..CLEANUP_SCAN_MAX.min(entries_max) {
            let slot = self.cleanup_cursor;
            self.cleanup_cursor = (slot + 1) % entries_max;
            let entry = self.engine.entry_at(slot).ok_or(Error::State)?;
            if entry.state() != EntryState::Garbage || !self.engine.can_cleanup(entry.id()) {
                continue;
            }

            let job = match self.engine.prepare_cleanup::<std::fs::File>(entry.id()) {
                Ok(job) => job,
                Err(OperationError::OperationsFull) => return Ok(()),
                Err(error) => return Err(operation_error(error)),
            };
            let completion = self.execute_job(job, |job, storage| {
                job.cleanup(|entry| storage.remove_private(entry).is_ok())
            })?;
            let applied = self
                .engine
                .apply_lifecycle(completion)
                .map_err(|_| Error::State)?;
            if !applied.succeeded {
                self.record_io_failure(Error::Io);
            }
            return Ok(());
        }
        Ok(())
    }

    /// Tries admission, then at most one eviction and one retry under reclaimable pressure.
    /// An impossible empty-store charge never evicts. Other failures after victim selection can
    /// still discard a value without admitting the upload.
    fn admit_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Error> {
        match self.engine.begin_upload(key, body_bytes) {
            Ok(upload) => return Ok(upload),
            Err(Failure::Capacity) if !self.engine.config().upload_fits_empty_store(body_bytes) => {
                return Err(Failure::Capacity.into());
            }
            Err(Failure::Capacity | Failure::MetadataFull) => {}
            Err(failure) => return Err(failure.into()),
        }

        // Scan the whole pool so we don't miss the only entry that can be evicted.
        if let Some(job) = self
            .engine
            .prepare_eviction(self.engine.config().entries_max)
            .map_err(operation_error)?
        {
            let completion = self.execute_job(job, |job, storage| {
                job.evict(|value| storage.evict(value.key()).is_ok())
            })?;
            let succeeded = self
                .engine
                .apply_eviction(completion)
                .map_err(|_| Error::State)?;
            if !succeeded {
                self.record_io_failure(Error::Io);
                return Err(Error::Io);
            }
        }

        Ok(self.engine.begin_upload(key, body_bytes)?)
    }

    fn respond_inspection(
        &self,
        request: &mut Request,
        buffer: &mut [u8],
        slot: usize,
        connection_views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let (allocation_count, allocated_bytes) = crate::allocation::counts();
        let capture = Capture {
            schema_version: 3,
            process_id: std::process::id(),
            adapter_event_position: self.event_position,
            core: self.engine.inspect(slot),
            engine: self.engine.operations(),
            connections: connection_views,
            file_io_queue_depth: 0,
            io_failure_count: self.io_failure_count,
            last_io_failure: self.last_io_failure,
            application_allocations: allocation_count,
            application_allocated_bytes: allocated_bytes,
            file_io_concurrency_max: 1,
        };

        let mut output = [0; CAPTURE_BYTES_MAX];
        let body = crate::diagnostic::encode(&mut output, &capture).map_err(|_| Error::Encoding)?;
        request.respond(buffer, response::inspection(body))
    }

    fn handle_request(
        &mut self,
        request: &mut Request,
        received_bytes: &[u8],
        head_bytes: usize,
        buffer: &mut [u8],
        connection_views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let request_head = match protocol::parse(&received_bytes[..head_bytes]) {
            Ok(head) => head,
            Err(_) => return request.respond(buffer, response::INVALID_REQUEST),
        };
        let route = match protocol::route(request_head.target) {
            Ok(route) => route,
            Err(_) => return request.respond(buffer, response::NOT_FOUND),
        };
        let body_bytes = request_head.content_length.unwrap_or(0);

        match route {
            Route::Inspection(slot) => {
                if request_head.method != Method::Get || body_bytes != 0 {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }
                self.respond_inspection(request, buffer, slot, connection_views)
            }

            Route::Collection => {
                if body_bytes > COLLECTION_BODY_BYTES_MAX {
                    return request.respond(buffer, response::COLLECTION_TOO_LARGE);
                }
                if body_bytes as usize > HEADER_BYTES_MAX - head_bytes {
                    return request.respond(buffer, response::HEAD_TOO_LARGE);
                }

                // The body may arrive after the headers. Keep reading until it is complete.
                if received_bytes.len() - head_bytes < body_bytes as usize {
                    return Ok(());
                }
                if request_head.method != Method::Propfind {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }

                let mut output = [0; response::COLLECTION_BYTES_MAX];
                let message = response::collection(&mut output, request_head.target)?;
                request.respond(buffer, message)
            }

            Route::Object(key) => match request_head.method {
                Method::Put => {
                    let Some(body_bytes) = request_head.content_length else {
                        return request.respond(buffer, response::LENGTH_REQUIRED);
                    };
                    let initial_body = &received_bytes[head_bytes..];
                    if initial_body.len() as u64 > body_bytes {
                        return request.respond(buffer, response::INVALID_BODY);
                    }

                    self.begin_upload(request, buffer, key, body_bytes, initial_body)
                }
                Method::Get => {
                    if body_bytes != 0 {
                        return request.respond(buffer, response::INVALID_BODY);
                    }
                    self.begin_read(request, buffer, key)
                }
                _ => request.respond(buffer, response::METHOD_NOT_ALLOWED),
            },
        }
    }

    fn begin_upload(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
        body_bytes: u64,
        initial_body: &[u8],
    ) -> Result<(), Error> {
        let upload_id = match self.admit_upload(key, body_bytes) {
            Ok(upload_id) => upload_id,
            Err(failure) => {
                let rejection = upload_rejection(failure)?;
                return request.respond(buffer, rejection);
            }
        };
        request.phase = Phase::CreatingUpload(upload_id);
        let entry_id = self.engine.upload(upload_id).ok_or(Error::State)?.entry();

        let job = match self.engine.prepare_setup(upload_id) {
            Ok(job) => job,
            Err(OperationError::OperationsFull) => {
                return request.respond(buffer, response::UPLOAD_REJECTED);
            }
            Err(error) => return Err(operation_error(error)),
        };
        let completion = self.execute_job(job, |job, storage| {
            job.setup(|entry| {
                let Ok(file) = storage.create(entry) else {
                    return SetupResult {
                        private: None,
                        succeeded: false,
                    };
                };
                let mut private = PrivateFile::new(file);
                let succeeded = files::write_initial_envelope(private.file_mut()).is_ok();
                SetupResult {
                    private: Some(private),
                    succeeded,
                }
            })
        })?;
        let applied = self
            .engine
            .apply_lifecycle(completion)
            .map_err(|_| Error::State)?;
        if !applied.succeeded {
            let was_created = applied.private.is_some();
            drop(applied.private);
            request.phase = Phase::Headers { used_bytes: 0 };
            if !was_created {
                self.record_io_failure(Error::Io);
                return request.respond(buffer, response::FILE_CREATION_FAILED);
            }
            return Err(Error::Io);
        }
        if !applied.delivered {
            return Err(Error::State);
        }
        request.phase = Phase::Upload(Upload {
            id: upload_id,
            entry: entry_id,
            file: applied.private.ok_or(Error::State)?,
            body_bytes,
            written_bytes: 0,
        });

        buffer[..initial_body.len()].copy_from_slice(initial_body);
        self.write_upload_chunk(request, buffer, initial_body.len())
    }

    fn begin_read(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
    ) -> Result<(), Error> {
        let job = match self.engine.prepare_read(key) {
            Ok(Some(job)) => job,
            Ok(None) => return request.respond(buffer, response::OBJECT_NOT_FOUND),
            Err(
                OperationError::OperationsFull
                | OperationError::BuffersFull
                | OperationError::Core(Failure::Busy),
            ) => {
                return request.respond(buffer, response::READ_UNAVAILABLE);
            }
            Err(OperationError::Core(failure)) => {
                return request.respond(buffer, read_rejection(failure)?);
            }
            Err(error) => return Err(operation_error(error)),
        };
        request.phase = Phase::OpeningRead(job.reader());

        let completion = self.execute_job(job, |job, storage| {
            job.open(|value| storage.open_value(value))
        })?;
        let applied = self
            .engine
            .apply_read(completion, &mut [])
            .map_err(|_| Error::State)?;

        request.phase = Phase::Verify(applied.read.ok_or(Error::State)?);
        if let Some(failure) = applied.outcome.failure() {
            self.record_io_failure(read_error(failure));
            let message = match failure {
                ReadFailure::Io => response::READ_FAILED,
                ReadFailure::MetadataMismatch => response::CORRUPT_METADATA,
                _ => response::CORRUPT_OBJECT,
            };
            return request.respond(buffer, message);
        }
        Ok(())
    }

    fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        count_bytes: usize,
    ) -> Result<(), Error> {
        let mut upload = request.take_upload()?;
        let job = match self
            .engine
            .prepare_write(upload.id, upload.file, &buffer[..count_bytes])
        {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                upload.file = file;
                request.phase = Phase::Upload(upload);
                return Err(match error {
                    OperationError::Core(failure) => failure.into(),
                    OperationError::OperationsFull | OperationError::BuffersFull => Error::Io,
                    _ => Error::State,
                });
            }
        };

        // This executor is synchronous, but owns the same queued job and completion as simulation.
        // A coordination rejection here is an invariant failure: stop, retaining pending charges.
        let completion = self.execute_job(job, |job, _| job.execute(files::write_private))?;
        let applied = self.engine.apply(completion).map_err(|_| Error::State)?;
        upload.file = applied.private;
        upload.written_bytes += applied.outcome.written_bytes() as u64;
        let is_complete = upload.written_bytes == upload.body_bytes;
        request.phase = Phase::Upload(upload);
        if !applied.delivered {
            return Err(Error::State);
        }
        if applied.outcome.failure().is_some() {
            return Err(Error::Io);
        }
        if is_complete {
            self.publish_upload(request, buffer)?;
        }
        Ok(())
    }

    fn publish_upload(&mut self, request: &mut Request, buffer: &mut [u8]) -> Result<(), Error> {
        let upload = request.take_upload()?;
        let written_bytes = upload.written_bytes;
        if self.engine.upload(upload.id).ok_or(Error::State)?.entry() != upload.entry {
            return Err(Error::State);
        }
        let job = match self.engine.prepare_publication(upload.id, upload.file) {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                request.phase = Phase::Upload(Upload {
                    file: file.ok_or(Error::State)?,
                    ..upload
                });
                return Err(operation_error(error));
            }
        };
        let completion = self.execute_job(job, |job, storage| {
            job.publish(|file, entry, value| storage.publish(file, entry, value).is_ok())
        })?;
        let applied = self
            .engine
            .apply_lifecycle(completion)
            .map_err(|_| Error::State)?;
        drop(applied.private);
        let message = if applied.succeeded {
            response::UPLOAD_CREATED
        } else {
            self.record_io_failure(Error::Io);
            response::PUBLICATION_FAILED
        };
        let mut response = Response::encode(buffer, message)?;
        response.transferred_bytes = written_bytes;
        request.phase = Phase::Response(response);
        Ok(())
    }

    /// Runs the shared submission/notification lifecycle synchronously, retaining the completion
    /// for operation-specific application by the caller. Success has not released credit or fence.
    /// Coordination errors are fatal to this server. Do not retry them as ordinary I/O failures.
    fn execute_job<P>(
        &mut self,
        job: Job<P>,
        execute: impl FnOnce(Job<P>, &Files) -> Completion<P>,
    ) -> Result<Completion<P>, Error> {
        let mut queued = None;
        let id = self
            .engine
            .submit(job, |job| {
                queued = Some(job);
                Submission::Accepted
            })
            .map_err(|_| Error::State)?;
        self.engine.executing(id).map_err(|_| Error::State)?;
        let completion = execute(queued.ok_or(Error::State)?, &self.storage);
        if !self
            .engine
            .finished(completion.receipt())
            .map_err(|_| Error::State)?
        {
            return Err(Error::State);
        }
        Ok(completion)
    }

    fn step_connection(
        &mut self,
        connection: &mut Connection,
        events: PollFlags,
        connection_views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<ConnectionAction, Error> {
        self.event_position = self.event_position.saturating_add(1);
        let request = connection.request.as_mut().ok_or(Error::State)?;
        let buffer = &mut connection.buffer;

        match &mut request.phase {
            Phase::Headers { used_bytes } => {
                if !events.contains(PollFlags::IN) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                let Some(count_bytes) = receive(
                    &request.socket,
                    &mut connection.request_prefix[*used_bytes..],
                )?
                else {
                    return Ok(ConnectionAction::KeepOpen);
                };
                if count_bytes == 0 {
                    return Ok(ConnectionAction::Close);
                }

                *used_bytes += count_bytes;
                let received_bytes = &connection.request_prefix[..*used_bytes];
                if let Some(head_bytes) = protocol::complete_head_bytes(received_bytes) {
                    self.handle_request(
                        request,
                        received_bytes,
                        head_bytes,
                        buffer,
                        connection_views,
                    )?;
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(buffer, response::HEAD_TOO_LARGE)?;
                }
            }

            Phase::Upload(upload) => {
                if !events.contains(PollFlags::IN) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                let remaining_bytes = upload.body_bytes - upload.written_bytes;
                let wanted_bytes = TRANSFER_BYTES.min(remaining_bytes as usize);
                let Some(count_bytes) = receive(&request.socket, &mut buffer[..wanted_bytes])?
                else {
                    return Ok(ConnectionAction::KeepOpen);
                };
                if count_bytes == 0 {
                    return Ok(ConnectionAction::Close);
                }

                self.write_upload_chunk(request, buffer, count_bytes)?;
            }

            Phase::Verify(_) => {
                let read = request.take_read()?;
                let job = match self.engine.prepare_verification(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Verify(read);
                        if matches!(
                            error,
                            OperationError::OperationsFull | OperationError::BuffersFull
                        ) {
                            request.respond(buffer, response::READ_UNAVAILABLE)?;
                            return Ok(ConnectionAction::KeepOpen);
                        }
                        return Err(operation_error(error));
                    }
                };

                let completion = self.execute_job(job, |job, _| {
                    job.read(|file, bytes, offset_bytes| files::read_at(file, bytes, offset_bytes))
                })?;
                let applied = self
                    .engine
                    .apply_read(completion, &mut [])
                    .map_err(|_| Error::State)?;

                let read = applied.read.ok_or(Error::State)?;
                let body_bytes = read.body_bytes();
                let is_verified = read.is_verified();
                request.phase = Phase::Verify(read);
                if let Some(failure) = applied.outcome.failure() {
                    if failure == ReadFailure::ChecksumMismatch {
                        self.record_io_failure(read_error(failure));
                        request.respond(buffer, response::CHECKSUM_MISMATCH)?;
                        return Ok(ConnectionAction::KeepOpen);
                    }
                    return Err(read_error(failure));
                }
                if is_verified {
                    let used_bytes = response::encode_download_head(buffer, body_bytes)?;
                    request.start_send(Output {
                        used_bytes,
                        sent_bytes: 0,
                    })?;
                }
            }

            Phase::Send(download) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if download.output.sent_bytes < download.output.used_bytes {
                    return send(&request.socket, buffer, &mut download.output);
                }
                if download.read.streamed_bytes() == download.read.body_bytes() {
                    return Ok(ConnectionAction::Close);
                }

                let read = request.take_read()?;
                let job = match self.engine.prepare_stream(read) {
                    Ok(job) => job,
                    Err(rejected) => {
                        let (error, read) = rejected.into_parts();
                        request.phase = Phase::Send(Download {
                            read,
                            output: Output {
                                used_bytes: 0,
                                sent_bytes: 0,
                            },
                        });
                        return Err(operation_error(error));
                    }
                };

                let completion = self.execute_job(job, |job, _| {
                    job.read(|file, bytes, offset_bytes| files::read_at(file, bytes, offset_bytes))
                })?;
                let applied = self
                    .engine
                    .apply_read(completion, buffer)
                    .map_err(|_| Error::State)?;

                request.phase = Phase::Send(Download {
                    read: applied.read.ok_or(Error::State)?,
                    output: Output {
                        used_bytes: applied.outcome.read_bytes(),
                        sent_bytes: 0,
                    },
                });
                if let Some(failure) = applied.outcome.failure() {
                    return Err(read_error(failure));
                }
            }

            Phase::Response(response) => {
                if !events.contains(PollFlags::OUT) {
                    return Ok(ConnectionAction::KeepOpen);
                }
                if response.output.sent_bytes == response.output.used_bytes {
                    return Ok(ConnectionAction::Close);
                }
                return send(&request.socket, buffer, &mut response.output);
            }

            // Create and read-open are synchronous. Apply their results before returning to polling.
            Phase::CreatingUpload(_) | Phase::OpeningRead(_) => return Err(Error::State),
        }
        Ok(ConnectionAction::KeepOpen)
    }
}

fn receive(mut socket: &TcpStream, buffer: &mut [u8]) -> Result<Option<usize>, Error> {
    match socket.read(buffer) {
        Ok(count_bytes) => Ok(Some(count_bytes)),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(error.into()),
    }
}

fn send(
    mut socket: &TcpStream,
    buffer: &[u8],
    output: &mut Output,
) -> Result<ConnectionAction, Error> {
    match socket.write(&buffer[output.sent_bytes..output.used_bytes]) {
        Ok(0) => Ok(ConnectionAction::Close),
        Ok(count_bytes) => {
            output.sent_bytes += count_bytes;
            Ok(ConnectionAction::KeepOpen)
        }
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
            ) =>
        {
            Ok(ConnectionAction::KeepOpen)
        }
        Err(error) => Err(error.into()),
    }
}

fn upload_rejection(failure: Error) -> Result<response::Message<'static>, Error> {
    match failure {
        Error::Core(Failure::Oversize) => Ok(response::UPLOAD_TOO_LARGE),
        Error::Core(Failure::Busy) => Ok(response::UPLOAD_CONFLICT),
        Error::Core(
            Failure::Capacity | Failure::MetadataFull | Failure::UploadsFull | Failure::Exhausted,
        )
        | Error::Io => Ok(response::UPLOAD_REJECTED),
        failure => Err(failure),
    }
}

fn operation_error(error: OperationError) -> Error {
    match error {
        OperationError::Core(Failure::Busy) => Error::Io,
        OperationError::Core(failure) => Error::Core(failure),
        OperationError::OperationsFull
        | OperationError::BuffersFull
        | OperationError::Submission => Error::Io,
        OperationError::Length | OperationError::State => Error::State,
    }
}

fn read_error(failure: ReadFailure) -> Error {
    match failure {
        ReadFailure::Io | ReadFailure::Corrupt => Error::Io,
        ReadFailure::UnexpectedEof => Error::UnexpectedEof,
        ReadFailure::MetadataMismatch => Error::MetadataMismatch,
        ReadFailure::ChecksumMismatch => Error::ChecksumMismatch,
    }
}

fn read_rejection(failure: Failure) -> Result<response::Message<'static>, Error> {
    match failure {
        Failure::ReadersFull | Failure::Exhausted => Ok(response::READ_UNAVAILABLE),
        failure => Err(failure.into()),
    }
}

impl Error {
    fn tag(self) -> &'static str {
        match self {
            Self::Io => "Io",
            Self::UnexpectedEof => "UnexpectedEof",
            Self::MetadataMismatch => "MetadataMismatch",
            Self::ChecksumMismatch => "ChecksumMismatch",
            Self::ResponseTooLarge => "ResponseTooLarge",
            Self::State => "State",
            Self::Encoding => "Encoding",
            Self::Core(_) => "CoreFailure",
        }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, output: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        output.write_str(self.tag())
    }
}

impl std::error::Error for Error {}

impl From<io::Error> for Error {
    fn from(_: io::Error) -> Self {
        Self::Io
    }
}

impl From<Failure> for Error {
    fn from(failure: Failure) -> Self {
        Self::Core(failure)
    }
}

impl From<files::Error> for Error {
    fn from(_: files::Error) -> Self {
        Self::Io
    }
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests {
    use super::*;

    fn rejection_status(rejection: Result<response::Message<'_>, Error>) -> Result<u16, Error> {
        let message = rejection?;
        let mut buffer = [0; 256];
        let used_bytes = message.encode(&mut buffer).unwrap();
        let mut headers = [httparse::EMPTY_HEADER; 4];
        let mut parsed = httparse::Response::new(&mut headers);
        assert!(matches!(
            parsed.parse(&buffer[..used_bytes]).unwrap(),
            httparse::Status::Complete(_)
        ));
        Ok(parsed.code.unwrap())
    }

    #[test]
    fn unit_admission_rejects_operating_failures_and_propagates_invariant_failures() {
        for (failure, upload_status, read_status) in [
            (Failure::InvalidConfig, None, None),
            (Failure::Allocation, None, None),
            (Failure::Busy, Some(409), None),
            (Failure::Capacity, Some(507), None),
            (Failure::MetadataFull, Some(507), None),
            (Failure::UploadsFull, Some(507), None),
            (Failure::ReadersFull, None, Some(503)),
            (Failure::Oversize, Some(413), None),
            (Failure::Stale, None, None),
            (Failure::Length, None, None),
            (Failure::State, None, None),
            (Failure::Exhausted, Some(507), Some(503)),
        ] {
            assert_eq!(
                rejection_status(upload_rejection(Error::Core(failure))),
                upload_status.ok_or(Error::Core(failure)),
                "upload admission: {failure:?}",
            );
            assert_eq!(
                rejection_status(read_rejection(failure)),
                read_status.ok_or(Error::Core(failure)),
                "read admission: {failure:?}",
            );
        }
        assert_eq!(rejection_status(upload_rejection(Error::Io)), Ok(507));
        assert_eq!(
            rejection_status(upload_rejection(Error::State)),
            Err(Error::State)
        );
    }
}

#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod native_tests;
