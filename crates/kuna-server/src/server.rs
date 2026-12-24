//! The HTTP driver serves loopback TCP or Unix sockets. A socket turn transfers at most 64 KiB.
//! A fixed pool of disk workers handles file I/O without borrowing connection buffers. Only Engine
//! changes cache metadata.
//!
//! A deadline or cancellation can end a request while its disk job is still running. The driver
//! uses the operation ID to apply the result through Engine even after the client disconnects.

mod connection;
mod jobs;
mod operator;
mod requests;
mod response;
mod transport;

use std::{io, sync::Arc, time::Instant};

use kuna_core::{EntryState, Failure};
use kuna_engine::{Closing, Engine, Limits, OperationError, ReadFailure};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use self::{
    connection::{
        Admission, Connection, Download, Output, Owner, Phase, Request, Response, Upload,
        UploadProgress,
    },
    jobs::{Continuation, Pending},
    transport::{Listener, Socket},
};
use crate::{
    configuration,
    executor::{DiskExecutor, DiskJob, Settings},
    files::{self, Files},
    inspection::{
        CAPTURE_BYTES_MAX, CONNECTION_COUNT, Capture, ConnectionView, OperatorView, Readiness,
    },
};

const REQUEST_LIFETIME_MS: u64 = 10_000;
const POLL_IDLE_TIMEOUT_NS: i64 = 100_000_000;

const CLEANUP_SCAN_MAX: usize = 16;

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
    Inspect { page_start: usize },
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
    #[cfg(test)]
    fixed_now_ms: Option<u64>,
    cleanup_cursor: usize,
    cleanup_remaining: usize,
    cleanup_next_ms: u64,
    event_position: u64,
    io_failure_count: u64,
    last_io_failure: Option<&'static str>,
    #[cfg(test)]
    poll_probe: Option<native_tests::PollProbe>,
}

/// Recovers owned storage, starts bounded workers, then opens the selected local listener.
/// Broken metadata relationships stop the process. Syscalls have no cancellation or wall-clock
/// completion bound.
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
    Ok(server.serve(&listener, &mut connections)?)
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
            #[cfg(test)]
            fixed_now_ms: None,
            cleanup_cursor: 0,
            cleanup_remaining,
            cleanup_next_ms: 0,
            event_position: 0,
            io_failure_count: 0,
            last_io_failure: None,
            #[cfg(test)]
            poll_probe: None,
        }
    }

    fn now_ms(&self) -> u64 {
        #[cfg(test)]
        if let Some(now_ms) = self.fixed_now_ms {
            return now_ms;
        }
        u64::try_from(self.started.elapsed().as_millis()).unwrap_or(u64::MAX)
    }

    fn serve(
        &mut self,
        listener: &Listener,
        connections: &mut [Connection; CONNECTION_COUNT],
    ) -> Result<(), Error> {
        loop {
            if let Err(error) = self.poll_turn(listener, connections) {
                self.drain(connections);
                eprintln!("drained: {}", error.tag());
                return Err(error);
            }
        }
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
        let has_operation_credit = self.engine.has_operation_credit();
        let now_ms = self.now_ms();
        let mut has_ready_work = self.cleanup_remaining > 0;
        for (index, connection) in connections.iter().enumerate() {
            if let Some(request) = &connection.request {
                let interest = match &request.phase {
                    Phase::Response(_) => PollFlags::OUT,
                    Phase::Send(download)
                        if download.output.sent_bytes < download.output.used_bytes
                            || has_operation_credit =>
                    {
                        PollFlags::OUT
                    }
                    Phase::Headers { .. } => PollFlags::IN,
                    Phase::Pending { .. } | Phase::Admitting(_)
                        if self.read_ahead_range(request).is_some() =>
                    {
                        PollFlags::IN
                    }
                    Phase::Upload(Upload { progress, .. })
                        if progress.buffered_bytes == 0
                            && request.suffix.is_empty()
                            && progress.written_bytes < progress.body_bytes =>
                    {
                        PollFlags::IN
                    }
                    _ => PollFlags::empty(),
                };
                #[cfg(test)]
                let interest = self
                    .poll_probe
                    .as_mut()
                    .map_or(interest, |probe| probe.register(index, interest));
                poll_fds[index + 1] = PollFd::new(&request.socket, interest);
                has_ready_work |= now_ms >= request.deadline_ms
                    || has_operation_credit && self.request_ready(request)?;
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

        #[cfg(test)]
        if let Some(probe) = &mut self.poll_probe {
            probe.before_poll();
        }
        match poll(&mut poll_fds, Some(&timeout)) {
            Ok(_ready) =>
            {
                #[cfg(test)]
                if let Some(probe) = &mut self.poll_probe {
                    probe.record(&poll_fds, timeout, _ready);
                    if let Some(resume) = probe.resume_ms.take() {
                        self.fixed_now_ms = Some(resume);
                    }
                }
            }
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

            // EOF prevents an incomplete upload from finishing. A complete GET can still send
            // its response after the peer closes its write half, even if the key is fenced.
            let upload_eof = self.pending_incomplete_upload(request)
                && matches!(request.socket.peek(&mut [0; 1]), Ok(0));
            let flags = events[index];
            let action =
                if expired || upload_eof || flags.intersects(PollFlags::ERR | PollFlags::NVAL) {
                    ConnectionAction::Close
                } else {
                    match self.serve_connection(connections, index, flags) {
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
                self.close_connection(&mut connections[index])?;
            }
        }

        self.progress_jobs(connections)?;
        self.maintenance()
    }

    // A worker wake may already have been drained by the time a fence or credit clears.
    fn request_ready(&self, request: &Request) -> Result<bool, Error> {
        Ok(match &request.phase {
            Phase::Verify(_) | Phase::CreatingUpload(_) => true,
            Phase::Admitting(admission) => self.admission_ready(admission),
            Phase::OpeningRead(key) => !self.engine.has_namespace_conflict(*key),
            Phase::Upload(Upload { progress, .. })
                if progress.written_bytes == progress.body_bytes =>
            {
                let entry = self.engine.entry(progress.entry).ok_or(Error::State)?;
                !self.has_close_debt() && !self.engine.has_namespace_conflict(entry.value().key())
            }
            Phase::Upload(upload) => {
                upload.progress.buffered_bytes > 0 || !request.suffix.is_empty()
            }
            _ => false,
        })
    }

    fn record_io_failure(&mut self, failure: Error) {
        self.io_failure_count = self.io_failure_count.saturating_add(1);
        self.last_io_failure = Some(failure.tag());
    }

    fn close_connection(&mut self, connection: &mut Connection) -> Result<(), Error> {
        let Some(request) = connection.request.take() else {
            return Ok(());
        };

        // An accepted publication has no cancellation owner. Only its reply can be suppressed.
        let owner = match request.pending_operation() {
            Some(id) => {
                let (_, owner, _) = self.waiter(id);
                owner
            }
            None => request.phase.into_owner(),
        };
        match owner {
            Owner::None => {}
            Owner::Admission(admission) => self
                .engine
                .cancel_admission(admission)
                .map_err(operation_error)?,
            Owner::Reservation(upload) => {
                self.engine.cancel_upload(upload)?;
            }
            Owner::Upload(Upload { progress, file }) => {
                self.retire(Closing::Private(progress.entry, file))?;
                self.engine.cancel_upload(progress.id)?;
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
            if !matches!(entry.state(), EntryState::Garbage | EntryState::Corrupt)
                || self.has_close_debt()
            {
                continue;
            }
            if entry.state() == EntryState::Corrupt {
                match self.engine.prepare_corrupt_eviction(entry.id()) {
                    Ok(Some(job)) => {
                        self.enqueue(DiskJob::Evict(job), Continuation::Cleanup);
                    }
                    Ok(None)
                    | Err(OperationError::OperationsFull | OperationError::Core(Failure::Busy)) => {
                    }
                    Err(error) => return Err(operation_error(error)),
                }
                continue;
            }
            if !self.engine.can_cleanup(entry.id()) {
                continue;
            }
            let job = match self.engine.prepare_cleanup(entry.id()) {
                Ok(job) => job,
                Err(OperationError::OperationsFull) => continue,
                Err(error) => return Err(operation_error(error)),
            };
            self.enqueue(DiskJob::Cleanup(job), Continuation::Cleanup);
        }
        Ok(())
    }

    /// Advances a data request. For inspection, captures the applied connection and metadata
    /// views together before changing the request to its response phase.
    fn serve_connection(
        &mut self,
        connections: &mut [Connection; CONNECTION_COUNT],
        index: usize,
        events: PollFlags,
    ) -> Result<ConnectionAction, Error> {
        let action = self.step_connection(&mut connections[index], events)?;
        let ConnectionAction::Inspect { page_start } = action else {
            return Ok(action);
        };

        let views = std::array::from_fn(|slot| self.connection_view(slot, &connections[slot]));
        let mut output = [0; CAPTURE_BYTES_MAX];
        let body = self.encode_inspection(
            &mut output,
            page_start,
            &views,
            self.operator.as_ref().map(operator::Operator::view),
        )?;
        let connection = &mut connections[index];
        connection
            .request
            .as_mut()
            .ok_or(Error::State)?
            .respond(&mut connection.buffer, response::inspection(body))?;
        Ok(ConnectionAction::KeepOpen)
    }

    /// Encodes applied facts without changing request phases or acquiring resource ownership.
    fn encode_inspection<'a>(
        &self,
        output: &'a mut [u8; CAPTURE_BYTES_MAX],
        slot: usize,
        views: &[Option<ConnectionView>; CONNECTION_COUNT],
        operator: Option<OperatorView>,
    ) -> Result<&'a [u8], Error> {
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
            file_io_queue_depth: u32::try_from(operations.queued)
                .expect("queued work is bounded by at most 16 Engine operation slots"),
            io_failure_count: self.io_failure_count,
            last_io_failure: self.last_io_failure,
            application_allocations: allocation_count,
            application_allocated_bytes: allocated_bytes,
            file_io_concurrency_max: u32::try_from(Settings::default().workers_max)
                .expect("default worker count fits the inspection schema"),
        };
        crate::diagnostic::encode(output, &capture).map_err(|_| Error::Encoding)
    }
}

fn receive(socket: &Socket, buffer: &mut [u8]) -> Result<Option<usize>, Error> {
    nonblocking_read(socket.read(buffer))
}

fn nonblocking_read(result: io::Result<usize>) -> Result<Option<usize>, Error> {
    match result {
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

fn send(
    buffer: &[u8],
    output: &mut Output,
    on_drain: ConnectionAction,
    write: impl FnOnce(&[u8]) -> io::Result<usize>,
) -> Result<ConnectionAction, Error> {
    match write(&buffer[output.sent_bytes..output.used_bytes]) {
        Ok(0) => Ok(ConnectionAction::Close),
        Ok(count) => {
            output.sent_bytes += count;
            if output.sent_bytes == output.used_bytes {
                Ok(on_drain)
            } else {
                Ok(ConnectionAction::KeepOpen)
            }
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
mod native_tests;
#[cfg(test)]
mod tests {
    //! Admission classification at the HTTP boundary.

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
                "upload admission: {failure:?}"
            );
            assert_eq!(
                rejection_status(read_rejection(failure)),
                read_status.ok_or(Error::Core(failure)),
                "read admission: {failure:?}"
            );
        }
        assert_eq!(rejection_status(upload_rejection(Error::Io)), Ok(507));
        assert_eq!(
            rejection_status(upload_rejection(Error::State)),
            Err(Error::State)
        );
    }
}
