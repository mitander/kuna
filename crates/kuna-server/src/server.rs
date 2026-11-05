//! Local TCP/Unix HTTP driver. Engine is the sole metadata and settlement owner.
//!
//! Bounded disk workers own filesystem operations. Request phases suspend without borrowing their
//! buffers and completions route by operation identity, including after disconnect. Socket turns
//! transfer at most 64 KiB. Neither deadlines nor cancellation settle physical work.

mod connection;
mod jobs;
mod operator;
mod response;
mod transport;

use std::{io, sync::Arc, time::Instant};

use kuna_core::{EntryState, Failure, Key};
use kuna_engine::{AdmissionProgress, Closing, Engine, Limits, OperationError, ReadFailure};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use self::{
    connection::{
        Admission, Connection, Download, Output, Owner, Phase, Request, Response, Upload,
        UploadStart,
    },
    jobs::{Continuation, Pending},
    transport::{Listener, Socket},
};
use crate::{
    configuration,
    executor::{DiskExecutor, DiskJob, Settings},
    files::{self, Files, TRANSFER_BYTES},
    inspection::{
        CAPTURE_BYTES_MAX, CONNECTION_COUNT, Capture, ConnectionPhase, ConnectionView,
        OperatorView, Readiness,
    },
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

const REQUEST_LIFETIME_MS: u64 = 10_000;
const CLEANUP_SCAN_MAX: usize = 16;
const ADMISSION_SCAN_MAX: usize = 16;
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
    operator: Option<operator::Operator>,
    draining: bool,
    // Retain the store even when no job owns a lease, through descriptor retirement and joins.
    #[cfg_attr(
        not(test),
        expect(dead_code, reason = "Store lease is retained for its Drop lifetime")
    )]
    storage: Arc<Files>,
    executor: DiskExecutor,
    pending: [Option<Pending>; kuna_engine::OPERATIONS_MAX],
    closing: [Option<Closing<std::fs::File>>; CONNECTION_COUNT + kuna_engine::OPERATIONS_MAX],
    started: Instant,
    cleanup_cursor: usize,
    cleanup_remaining: usize,
    cleanup_next_ms: u64,
    event_position: u64,
    io_failure_count: u64,
    last_io_failure: Option<&'static str>,
}

/// Recovers owned storage, starts bounded workers, then opens the selected local listener. Broken metadata
/// relationships stop the process. Syscalls have no cancellation or wall-clock completion bound.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let config = configuration::parse(arguments)?;
    let mut engine = Engine::new(config.core, Limits::default())?;
    let storage = Arc::new(match &config.endpoint {
        configuration::Endpoint::Loopback(_) => Files::open(&config.storage_directory)?,
        configuration::Endpoint::Unix(_) => Files::open_private(&config.storage_directory)?,
    });
    storage.recover(&mut engine)?;
    let executor = DiskExecutor::start(&engine, Arc::clone(&storage), Settings::default())
        .map_err(|_| Error::State)?;
    install_fatal_hook();

    let listener = Listener::bind(&config.endpoint)?;
    let mut server = Server::new(engine, storage, executor);
    server.operator = config
        .operator_socket
        .as_deref()
        .map(operator::Operator::bind)
        .transpose()?;
    let mut connections = std::array::from_fn(|_| Connection::new());
    eprintln!(
        "listening {} entries_max={} disk_bytes_max={} core_pool_bytes={} core_pool_bytes_max={}",
        listener.label()?,
        config.core.entries_max,
        config.core.disk_bytes_max,
        config.core_pool_bytes,
        config.core_pool_bytes_max,
    );
    loop {
        if let Err(error) = server.poll_turn(&listener, &mut connections) {
            server.drain(&mut connections);
            eprintln!("drained: {}", error.tag());
            return Err(error.into());
        }
    }
}

fn install_fatal_hook() {
    // A panic must not unwind file-bearing owner locals or unlock the store beneath workers.
    // Worker panic is contained only to report Unknown. It is not a recoverable request failure.
    std::panic::set_hook(Box::new(|info| {
        eprintln!("fatal cache invariant: {info}");
        if !std::thread::current()
            .name()
            .is_some_and(|name| name.starts_with("kuna-disk-"))
        {
            std::process::abort();
        }
    }));
}

fn fatal_invariant() -> ! {
    eprintln!("fatal cache ownership invariant or unknown physical outcome");
    std::process::abort()
}

impl Server {
    fn new(engine: Engine, storage: Arc<Files>, executor: DiskExecutor) -> Self {
        let cleanup_remaining = engine.config().entries_max;
        Self {
            engine,
            operator: None,
            draining: false,
            storage,
            executor,
            pending: std::array::from_fn(|_| None),
            closing: std::array::from_fn(|_| None),
            started: Instant::now(),
            cleanup_cursor: 0,
            cleanup_remaining,
            cleanup_next_ms: 0,
            event_position: 0,
            io_failure_count: 0,
            last_io_failure: None,
        }
    }

    fn now_ms(&self) -> u64 {
        self.started.elapsed().as_millis().min(u128::from(u64::MAX)) as u64
    }

    fn poll_turn(
        &mut self,
        listener: &Listener,
        connections: &mut [Connection; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        self.progress_jobs(connections)?;
        self.maintenance()?;
        self.executor.drain_wakeup().map_err(|_| Error::State)?;
        // Clearing a wake must be followed by an authoritative queue check before blocking.
        self.progress_jobs(connections)?;
        let wake = self.executor.wakeup_fd();
        let mut poll_fds: [PollFd<'_>; CONNECTION_COUNT + 5] =
            std::array::from_fn(|_| PollFd::new(listener, PollFlags::empty()));
        poll_fds[0] = PollFd::new(listener, PollFlags::IN);
        poll_fds[CONNECTION_COUNT + 1] = PollFd::new(&wake, PollFlags::IN);
        if let Some(operator) = &self.operator {
            for (slot, fd) in operator.poll_fds().into_iter().enumerate() {
                poll_fds[CONNECTION_COUNT + 2 + slot] = fd;
            }
        }
        let has_capacity = self.engine.operations().available > 0;
        let mut has_ready_work = self.cleanup_remaining > 0;
        for (index, connection) in connections.iter().enumerate() {
            if let Some(request) = &connection.request {
                poll_fds[index + 1] = PollFd::new(
                    &request.socket,
                    match &request.phase {
                        Phase::Response(_) => PollFlags::OUT,
                        Phase::Send(download)
                            if download.output.sent_bytes < download.output.used_bytes
                                || has_capacity =>
                        {
                            PollFlags::OUT
                        }
                        Phase::Headers { .. } => PollFlags::IN,
                        Phase::Upload(upload)
                            if upload.buffered_bytes == 0
                                && upload.written_bytes < upload.body_bytes =>
                        {
                            PollFlags::IN
                        }
                        _ => PollFlags::empty(),
                    },
                );
                has_ready_work |= has_capacity
                    && matches!(
                        request.phase,
                        Phase::Verify(_)
                            | Phase::CreatingUpload(_)
                            | Phase::Upload(Upload { buffered_bytes: 1.., .. })
                    );
                has_ready_work |= has_capacity
                    && matches!(&request.phase, Phase::Admitting(admission)
                        if self.engine.admission_owner().is_none()
                            || admission.pressure == self.engine.admission_owner()
                    );
            }
        }
        let timeout = Timespec {
            tv_sec: 0,
            tv_nsec: if has_ready_work {
                0
            } else {
                POLL_IDLE_TIMEOUT_NS
            },
        };
        match poll(&mut poll_fds, Some(&timeout)) {
            Ok(_) => {}
            Err(rustix::io::Errno::INTR) => return Ok(()),
            Err(_) => return Err(Error::Io),
        }
        let accept_ready = poll_fds[0].revents().contains(PollFlags::IN);
        let events: [PollFlags; CONNECTION_COUNT] =
            std::array::from_fn(|index| poll_fds[index + 1].revents());
        // Operator gets a bounded turn before data admission/connection work, even at zero credits.
        self.service_operator(connections)?;
        if accept_ready && !self.draining {
            match listener.accept() {
                Ok(socket) => {
                    if let Some(connection) = connections
                        .iter_mut()
                        .find(|connection| connection.request.is_none())
                    {
                        connection.request = Some(Request::new(
                            socket,
                            self.now_ms().saturating_add(REQUEST_LIFETIME_MS),
                        ));
                    }
                }
                Err(error)
                    if matches!(
                        error.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                    ) => {}
                Err(_) => return Err(Error::Io),
            }
        }
        for index in 0..CONNECTION_COUNT {
            let Some(request) = &connections[index].request else {
                continue;
            };
            let expired = self.now_ms() >= request.deadline_ms;
            // Pending uploads and unprepared reads must notice EOF without spinning on buffered
            // input. A finite poll timeout supplies this check even when disk work emits no wake.
            let disconnected = (self.pending_incomplete_upload(request)
                || matches!(request.phase, Phase::OpeningRead(_)))
                && matches!(request.socket.peek(&mut [0; 1]), Ok(0));
            let views = if matches!(request.phase, Phase::Headers { .. }) {
                std::array::from_fn(|slot| connections[slot].view(slot))
            } else {
                [None; CONNECTION_COUNT]
            };
            let connection = &mut connections[index];
            let flags = events[index];
            let action =
                if expired || disconnected || flags.intersects(PollFlags::ERR | PollFlags::NVAL) {
                    ConnectionAction::Close
                } else {
                    match self.step_connection(connection, flags, &views) {
                        Ok(action) => action,
                        Err(Error::Core(_) | Error::State) => fatal_invariant(),
                        Err(failure) => {
                            self.record_io_failure(failure);
                            ConnectionAction::Close
                        }
                    }
                };
            if action == ConnectionAction::Close
                || flags.contains(PollFlags::HUP) && !flags.contains(PollFlags::IN)
            {
                self.close_connection(connection)?;
            }
        }
        self.progress_jobs(connections)?;
        self.maintenance()
    }

    fn record_io_failure(&mut self, failure: Error) {
        self.io_failure_count = self.io_failure_count.saturating_add(1);
        self.last_io_failure = Some(failure.tag());
    }

    fn close_connection(&mut self, connection: &mut Connection) -> Result<(), Error> {
        let Some(request) = connection.request.take() else {
            return Ok(());
        };
        if let Some(operation) = request.pending_operation() {
            self.cancel_unissued_publication(operation)?;
            self.cancel_unissued_admission(operation)?;
        }
        match request.phase.into_owner() {
            Owner::None => {}
            Owner::Admission(admission) => self
                .engine
                .cancel_admission(admission)
                .map_err(operation_error)?,
            Owner::Reservation(upload) => {
                self.engine.cancel_upload(upload)?;
            }
            Owner::Upload(upload) => {
                self.retire(Closing::Private(upload.entry, upload.file))?;
                self.engine.cancel_upload(upload.id)?;
            }
            Owner::Reader(reader) => self.engine.cancel_read(reader).map_err(operation_error)?,
            Owner::Read(read) => self.retire(Closing::Read(read))?,
        }
        Ok(())
    }

    fn cleanup_step(&mut self) -> Result<(), Error> {
        let entries_max = self.engine.config().entries_max;
        for _ in 0..CLEANUP_SCAN_MAX.min(self.cleanup_remaining) {
            let slot = self.cleanup_cursor;
            self.cleanup_cursor = (slot + 1) % entries_max;
            self.cleanup_remaining -= 1;
            let entry = self.engine.entry_at(slot).ok_or(Error::State)?;
            if entry.state() != EntryState::Garbage
                || !self.engine.can_cleanup(entry.id())
                || self.has_close_debt()
            {
                continue;
            }
            let job = match self.engine.prepare_cleanup::<std::fs::File>(entry.id()) {
                Ok(job) => job,
                Err(OperationError::OperationsFull) => continue,
                Err(error) => return Err(operation_error(error)),
            };
            self.enqueue(DiskJob::Cleanup(job), Continuation::Cleanup)?;
        }
        Ok(())
    }

    fn respond_inspection(
        &self,
        request: &mut Request,
        buffer: &mut [u8],
        slot: usize,
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
        operator: Option<OperatorView>,
    ) -> Result<(), Error> {
        let (allocation_count, allocated_bytes) = crate::allocation::counts();
        let operations = self.engine.operations();
        let capture = Capture {
            schema_version: 4,
            process_id: std::process::id(),
            adapter_event_position: self.event_position,
            readiness: Readiness::classify(
                self.draining,
                self.closing.iter().flatten().count(),
                views.iter().flatten().count(),
                &operations,
            ),
            data_admission_open: !self.draining,
            close_debt: self.closing.iter().flatten().count(),
            operator,
            core: self.engine.inspect(slot),
            engine: operations,
            connections: views,
            file_io_queue_depth: operations.queued as u32,
            io_failure_count: self.io_failure_count,
            last_io_failure: self.last_io_failure,
            application_allocations: allocation_count,
            application_allocated_bytes: allocated_bytes,
            file_io_concurrency_max: Settings::default().workers_max as u32,
        };
        let mut output = [0; CAPTURE_BYTES_MAX];
        let body = crate::diagnostic::encode(&mut output, &capture).map_err(|_| Error::Encoding)?;
        request.respond(buffer, response::inspection(body))
    }

    fn handle_request(
        &mut self,
        request: &mut Request,
        received: &[u8],
        head_bytes: usize,
        buffer: &mut [u8],
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        let head = match protocol::parse(&received[..head_bytes]) {
            Ok(head) => head,
            Err(_) => return request.respond(buffer, response::INVALID_REQUEST),
        };
        let route = match protocol::route(head.target) {
            Ok(route) => route,
            Err(_) => return request.respond(buffer, response::NOT_FOUND),
        };
        let body_bytes = head.content_length.unwrap_or(0);
        match route {
            Route::Inspection(slot) => {
                if head.method != Method::Get || body_bytes != 0 {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }
                self.respond_inspection(
                    request,
                    buffer,
                    slot,
                    views,
                    self.operator.as_ref().map(operator::Operator::view),
                )
            }
            Route::Collection => {
                if body_bytes > COLLECTION_BODY_BYTES_MAX {
                    return request.respond(buffer, response::COLLECTION_TOO_LARGE);
                }
                if body_bytes as usize > HEADER_BYTES_MAX - head_bytes {
                    return request.respond(buffer, response::HEAD_TOO_LARGE);
                }
                if received.len() - head_bytes < body_bytes as usize {
                    return Ok(());
                }
                if head.method != Method::Propfind {
                    return request.respond(buffer, response::METHOD_NOT_ALLOWED);
                }
                let mut output = [0; response::COLLECTION_BYTES_MAX];
                let message = response::collection(&mut output, head.target)?;
                request.respond(buffer, message)
            }
            Route::Object(key) => match head.method {
                Method::Put => {
                    let Some(body_bytes) = head.content_length else {
                        return request.respond(buffer, response::LENGTH_REQUIRED);
                    };
                    let initial = &received[head_bytes..];
                    if initial.len() as u64 > body_bytes {
                        return request.respond(buffer, response::INVALID_BODY);
                    }
                    self.begin_upload(request, buffer, key, body_bytes, initial)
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
        initial: &[u8],
    ) -> Result<(), Error> {
        buffer[..initial.len()].copy_from_slice(initial);
        request.phase = Phase::Admitting(Admission {
            key,
            body_bytes,
            initial_bytes: initial.len(),
            pressure: None,
        });
        self.continue_admission(request, buffer)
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
        let reserved = if let Some(owner) = admission.pressure {
            match self.engine.progress_admission(owner, ADMISSION_SCAN_MAX) {
                Ok(AdmissionProgress::Reserved(upload)) => Some(upload),
                Ok(AdmissionProgress::Evict(job)) => {
                    let Phase::Admitting(admission) =
                        std::mem::replace(&mut request.phase, Phase::Headers { used_bytes: 0 })
                    else {
                        return Err(Error::State);
                    };
                    request.wait(
                        job.id(),
                        Owner::Admission(owner),
                        0,
                        ConnectionPhase::Headers,
                    );
                    return self.enqueue(DiskJob::Evict(job), Continuation::Admission(admission));
                }
                Ok(AdmissionProgress::Continue) | Err(OperationError::OperationsFull) => {
                    return Ok(());
                }
                Err(OperationError::Core(failure)) => {
                    admission.pressure = None;
                    return request.respond(buffer, upload_rejection(failure.into())?);
                }
                Err(error) => return Err(operation_error(error)),
            }
        } else {
            if self.engine.admission_owner().is_some() {
                return Ok(());
            }
            match self
                .engine
                .begin_upload(admission.key, admission.body_bytes)
            {
                Ok(upload) => Some(upload),
                Err(Failure::Capacity | Failure::MetadataFull)
                    if self
                        .engine
                        .config()
                        .upload_fits_empty_store(admission.body_bytes) =>
                {
                    match self
                        .engine
                        .prepare_admission(admission.key, admission.body_bytes)
                    {
                        Ok(owner) => admission.pressure = Some(owner),
                        Err(failure) => {
                            return request.respond(buffer, upload_rejection(failure.into())?);
                        }
                    }
                    None
                }
                Err(failure) => return request.respond(buffer, upload_rejection(failure.into())?),
            }
        };
        if let Some(id) = reserved {
            let Phase::Admitting(admission) = &request.phase else {
                return Err(Error::State);
            };
            request.phase = Phase::CreatingUpload(UploadStart {
                id,
                entry: self.engine.upload(id).ok_or(Error::State)?.entry(),
                body_bytes: admission.body_bytes,
                written_bytes: 0,
                buffered_bytes: admission.initial_bytes,
            });
            self.create_upload(request)?;
        }
        Ok(())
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
        request.wait(
            job.id(),
            Owner::Reservation(start.id),
            0,
            ConnectionPhase::Headers,
        );
        self.enqueue(DiskJob::Setup(job), Continuation::Setup(start))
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
            Err(OperationError::Core(Failure::Busy)) => {
                // Even two startup-probe GETs can overlap a key's open fence. Keep the existing
                // slot and deadline until settlement permits preparation, without claiming a pin
                // or credit. Worker wakes and the bounded idle poll drive another attempt.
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
        request.wait(
            job.id(),
            Owner::Reader(job.reader()),
            0,
            ConnectionPhase::Headers,
        );
        self.enqueue(DiskJob::Open(job), Continuation::Open)
    }

    fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        count_bytes: usize,
    ) -> Result<(), Error> {
        let mut upload = request.take_upload()?;
        upload.buffered_bytes = count_bytes;
        let start = UploadStart {
            id: upload.id,
            entry: upload.entry,
            body_bytes: upload.body_bytes,
            written_bytes: upload.written_bytes,
            buffered_bytes: count_bytes,
        };
        let job = match self
            .engine
            .prepare_write(upload.id, upload.file, &buffer[..count_bytes])
        {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                upload.file = file;
                request.phase = Phase::Upload(upload);
                return if pressure(error) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };
        request.wait(
            job.id(),
            Owner::Reservation(start.id),
            start.written_bytes,
            ConnectionPhase::Upload,
        );
        self.enqueue(DiskJob::Write(job), Continuation::Write(start))
    }

    fn publish_upload(&mut self, request: &mut Request) -> Result<(), Error> {
        if self.has_close_debt() {
            return Ok(());
        }
        let upload = request.take_upload()?;
        let job = match self.engine.prepare_publication(upload.id, upload.file) {
            Ok(job) => job,
            Err(rejected) => {
                let (error, file) = rejected.into_parts();
                request.phase = Phase::Upload(Upload {
                    file: file.ok_or(Error::State)?,
                    ..upload
                });
                return if pressure(error) || error == OperationError::Core(Failure::Busy) {
                    Ok(())
                } else {
                    Err(operation_error(error))
                };
            }
        };
        request.wait(
            job.id(),
            Owner::None,
            upload.written_bytes,
            ConnectionPhase::Upload,
        );
        self.enqueue(
            DiskJob::PublishClosed(job),
            Continuation::Publish {
                upload: upload.id,
                entry: upload.entry,
                written_bytes: upload.written_bytes,
            },
        )
    }

    fn step_connection(
        &mut self,
        connection: &mut Connection,
        events: PollFlags,
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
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
                    self.handle_request(request, received, head_bytes, buffer, views)?;
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(buffer, response::HEAD_TOO_LARGE)?;
                }
            }
            Phase::Admitting(_) => self.continue_admission(request, buffer)?,
            Phase::OpeningRead(key) => {
                let key = *key;
                self.begin_read(request, buffer, key)?;
            }
            Phase::CreatingUpload(_) => self.create_upload(request)?,
            Phase::Upload(upload) => {
                if upload.written_bytes == upload.body_bytes {
                    self.publish_upload(request)?;
                } else if upload.buffered_bytes > 0 {
                    let count = upload.buffered_bytes;
                    self.write_upload_chunk(request, buffer, count)?;
                } else if events.contains(PollFlags::IN) {
                    let wanted = (upload.body_bytes - upload.written_bytes)
                        .min(TRANSFER_BYTES as u64) as usize;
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
                let progress = read.verified_bytes();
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
                    Owner::Reader(reader),
                    progress,
                    ConnectionPhase::Verify,
                );
                self.enqueue(DiskJob::Read(job), Continuation::Verify)?;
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
                let progress = read.streamed_bytes();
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
                    Owner::Reader(reader),
                    progress,
                    ConnectionPhase::Send,
                );
                self.enqueue(DiskJob::Read(job), Continuation::Stream)?;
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
            Phase::Pending { .. } => {}
        }
        Ok(ConnectionAction::KeepOpen)
    }
}

fn pressure(error: OperationError) -> bool {
    matches!(
        error,
        OperationError::OperationsFull | OperationError::BuffersFull
    )
}

fn receive(socket: &Socket, buffer: &mut [u8]) -> Result<Option<usize>, Error> {
    match socket.read(buffer) {
        Ok(count) => Ok(Some(count)),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
            ) =>
        {
            Ok(None)
        }
        Err(_) => Err(Error::Io),
    }
}

fn send(socket: &Socket, buffer: &[u8], output: &mut Output) -> Result<ConnectionAction, Error> {
    match socket.write(&buffer[output.sent_bytes..output.used_bytes]) {
        Ok(0) => Ok(ConnectionAction::Close),
        Ok(count) => {
            output.sent_bytes += count;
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
        Err(_) => Err(Error::Io),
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
mod native_tests;
#[cfg(test)]
#[allow(
    clippy::unwrap_used,
    reason = "Test setup and assertions fail by panicking"
)]
mod tests;
