//! Synchronous, loopback-only OS driver. One owner applies every core and namespace transition.
//!
//! Polling bounds socket turns, not disk latency. Each turn transfers at most 64 KiB. A filesystem
//! syscall can stall every connection. This adapter does not implement the selected worker design.
//! Connection phases own resources, including pins retained while sending an error response.

mod connection;

use std::{
    io::{self, Cursor, Read as _, Write as _},
    net::{Ipv4Addr, TcpListener, TcpStream},
    time::Instant,
};

use kuna_core::{Core, Digest, ENVELOPE_BYTES, EntryState, Failure, Key, UploadId};
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use sha2::{Digest as _, Sha256};

use self::connection::{
    Connection, Output, Owner, Phase, PinnedFile, Request, Response, Upload, Verification,
};
use crate::{
    configuration,
    files::{self, Files, TRANSFER_BYTES},
    inspection::{CAPTURE_BYTES_MAX, CONNECTION_COUNT, Capture, ConnectionView},
    protocol::{self, HEADER_BYTES_MAX, Method, Route},
};

const REQUEST_LIFETIME_MS: u64 = 10_000;
const CLEANUP_SCAN_MAX: usize = 16;
const COLLECTION_BODY_BYTES_MAX: u64 = 1024;
const COLLECTION_RESPONSE_BYTES_MAX: usize = 512;
const POLL_IDLE_TIMEOUT_NS: i64 = 100_000_000;

#[derive(Clone, Copy, Debug)]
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
    core: Core,
    storage: Files,
    started: Instant,
    cleanup_cursor: usize,
    event_position: u64,
    io_failure_count: u64,
    last_io_failure: Option<&'static str>,
}

/// Recovers owned storage before opening a loopback listener. One turn bounds socket work, not
/// syscall latency. A broken metadata relationship stops execution rather than authorizing new I/O.
pub(super) fn execute(arguments: &[String]) -> Result<(), Box<dyn std::error::Error>> {
    let config = configuration::parse(arguments)?;

    let mut core = Core::new(config.core)?;
    let storage = Files::open(&config.storage_directory)?;
    storage.recover(&mut core)?;

    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, config.port))?;
    listener.set_nonblocking(true)?;
    let mut server = Server {
        core,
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

            // Capturing earlier could mix connection observations with a later core transition.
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

                    // These failures invalidate metadata authority, not merely the socket.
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
                self.core.cancel_upload(upload)?;
            }
            Owner::Upload(upload) => {
                drop(upload.file);
                self.core.cancel_upload(upload.id)?;
            }
            Owner::Reader(reader) => self.core.end_read(reader)?,
            Owner::Read(read) => {
                drop(read.file);
                self.core.end_read(read.reader)?;
            }
        }

        Ok(())
    }

    fn cleanup_step(&mut self) -> Result<(), Error> {
        let entries_max = self.core.config().entries_max;
        for _ in 0..CLEANUP_SCAN_MAX.min(entries_max) {
            let slot = self.cleanup_cursor;
            self.cleanup_cursor = (slot + 1) % entries_max;
            let entry = self.core.entry_at(slot).ok_or(Error::State)?;
            if entry.state() != EntryState::Garbage {
                continue;
            }

            let entry_id = entry.id();
            if let Err(failure) = self.storage.remove_private(entry_id) {
                self.record_io_failure(failure.into());
                return Ok(());
            }

            self.core.reaped(entry_id)?;
            return Ok(());
        }
        Ok(())
    }

    fn admit_upload(&mut self, key: Key, body_bytes: u64) -> Result<UploadId, Error> {
        match self.core.begin_upload(key, body_bytes) {
            Ok(upload) => return Ok(upload),
            Err(Failure::Capacity | Failure::MetadataFull) => {}
            Err(failure) => return Err(failure.into()),
        }

        // A partial scan could hide an eligible victim when the pool is sparsely occupied.
        if let Some(victim) = self.core.eviction_candidate(self.core.config().entries_max) {
            let value = self.core.entry(victim).ok_or(Error::State)?.value();
            if let Err(failure) = self.storage.evict(value.key()) {
                self.record_io_failure(failure.into());
                return Err(failure.into());
            }
            self.core.evicted(victim)?;
        }

        Ok(self.core.begin_upload(key, body_bytes)?)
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
            schema_version: 1,
            process_id: std::process::id(),
            adapter_event_position: self.event_position,
            core: self.core.inspect(slot),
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
        request.respond(buffer, 200, body, "application/json")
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
            Err(_) => return request.respond(buffer, 400, b"invalid request\n", "text/plain"),
        };
        let route = match protocol::route(request_head.target) {
            Ok(route) => route,
            Err(_) => return request.respond(buffer, 404, b"not found\n", "text/plain"),
        };
        let body_bytes = request_head.content_length.unwrap_or(0);

        match route {
            Route::Inspection(slot) => {
                if request_head.method != Method::Get || body_bytes != 0 {
                    return request.respond(buffer, 405, b"", "text/plain");
                }
                self.respond_inspection(request, buffer, slot, connection_views)
            }

            Route::Collection => {
                if body_bytes > COLLECTION_BODY_BYTES_MAX {
                    return request.respond(buffer, 413, b"", "text/plain");
                }
                if body_bytes as usize > HEADER_BYTES_MAX - head_bytes {
                    return request.respond(buffer, 431, b"", "text/plain");
                }
                // The body can arrive later. Keep collecting in the header phase until complete.
                if received_bytes.len() - head_bytes < body_bytes as usize {
                    return Ok(());
                }
                if request_head.method != Method::Propfind {
                    return request.respond(buffer, 405, b"", "text/plain");
                }

                respond_collection(request, buffer, request_head.target)
            }

            Route::Object(key) => match request_head.method {
                Method::Put => {
                    let Some(body_bytes) = request_head.content_length else {
                        return request.respond(buffer, 411, b"", "text/plain");
                    };
                    let initial_body = &received_bytes[head_bytes..];
                    if initial_body.len() as u64 > body_bytes {
                        return request.respond(buffer, 400, b"", "text/plain");
                    }

                    self.begin_upload(request, buffer, key, body_bytes, initial_body)
                }
                Method::Get => {
                    if body_bytes != 0 {
                        return request.respond(buffer, 400, b"", "text/plain");
                    }
                    self.begin_read(request, buffer, key)
                }
                _ => request.respond(buffer, 405, b"", "text/plain"),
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
                // Before ownership transfers, all admission errors become HTTP rejections.
                let status = match failure {
                    Error::Core(Failure::Oversize) => 413,
                    Error::Core(Failure::Busy) => 409,
                    _ => 507,
                };
                return request.respond(buffer, status, b"upload rejected\n", "text/plain");
            }
        };
        request.phase = Phase::CreatingUpload(upload_id);
        let entry_id = self.core.upload(upload_id).ok_or(Error::State)?.entry();

        let file = match self.storage.create(entry_id) {
            Ok(file) => file,
            Err(failure) => {
                self.record_io_failure(failure.into());
                self.core.cancel_upload(upload_id)?;
                request.phase = Phase::Headers { used_bytes: 0 };
                return request.respond(buffer, 507, b"file creation failed\n", "text/plain");
            }
        };
        request.phase = Phase::Upload(Upload {
            id: upload_id,
            entry: entry_id,
            file,
            body_bytes,
            written_bytes: 0,
            hasher: Sha256::new(),
        });

        let Phase::Upload(upload) = &mut request.phase else {
            return Err(Error::State);
        };
        files::write_initial_envelope(&mut upload.file)?;

        buffer[..initial_body.len()].copy_from_slice(initial_body);
        self.write_upload_chunk(request, buffer, initial_body.len())
    }

    fn begin_read(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        key: Key,
    ) -> Result<(), Error> {
        let reader_id = match self.core.begin_read(key) {
            Ok(Some(reader_id)) => reader_id,
            Ok(None) => return request.respond(buffer, 404, b"", "text/plain"),

            // Failed admission owns no pin. Every admission failure receives 503.
            Err(_) => return request.respond(buffer, 503, b"", "text/plain"),
        };
        request.phase = Phase::OpeningRead(reader_id);

        let file = match self.storage.open_read(key) {
            Ok(file) => file,
            Err(failure) => {
                self.record_io_failure(failure.into());
                return request.respond(buffer, 500, b"read failed\n", "text/plain");
            }
        };

        let entry_id = self.core.reader(reader_id).ok_or(Error::State)?.entry();
        let value = self.core.entry(entry_id).ok_or(Error::State)?.value();
        let envelope_result = files::read_envelope(&file);

        // Transfer the file and pin before handling failure so an error response retains both.
        request.phase = Phase::Verify(Verification {
            read: PinnedFile {
                reader: reader_id,
                file,
                body_bytes: value.body_bytes(),
            },
            expected_digest: value.digest(),
            verified_bytes: 0,
            hasher: Sha256::new(),
        });

        let envelope = match envelope_result {
            Ok(envelope) => envelope,
            Err(failure) => {
                self.record_io_failure(failure.into());
                return request.respond(buffer, 500, b"corrupt object\n", "text/plain");
            }
        };
        if envelope.body_bytes != value.body_bytes() || envelope.digest != value.digest() {
            self.record_io_failure(Error::MetadataMismatch);
            return request.respond(buffer, 500, b"corrupt metadata\n", "text/plain");
        }
        Ok(())
    }

    fn write_upload_chunk(
        &mut self,
        request: &mut Request,
        buffer: &mut [u8],
        count_bytes: usize,
    ) -> Result<(), Error> {
        let Phase::Upload(upload) = &mut request.phase else {
            return Err(Error::State);
        };

        let bytes = &buffer[..count_bytes];
        upload.file.write_all(bytes)?;
        upload.hasher.update(bytes);

        let did_acknowledge_write =
            self.core
                .wrote(upload.id, upload.written_bytes, count_bytes as u64)?;
        if !did_acknowledge_write {
            return Err(Error::State);
        }
        upload.written_bytes += count_bytes as u64;
        if upload.written_bytes != upload.body_bytes {
            return Ok(());
        }

        self.publish_upload(request, buffer)
    }

    fn publish_upload(&mut self, request: &mut Request, buffer: &mut [u8]) -> Result<(), Error> {
        let Phase::Upload(upload) = &mut request.phase else {
            return Err(Error::State);
        };

        let digest: Digest = upload.hasher.clone().finalize().into();
        self.core.seal(upload.id, digest)?;
        self.core.start_publish(upload.id)?;
        let value = self.core.entry(upload.entry).ok_or(Error::State)?.value();

        let mut upload = request.take_upload()?;
        let publication_result = self.storage.publish(&mut upload.file, upload.entry, value);
        drop(upload.file);

        // Nothing else may open, evict or publish a name between rename and metadata application.
        let mut response = match publication_result {
            Ok(()) => {
                self.core.published(upload.id)?;
                Response::encode(buffer, 201, b"", "text/plain")?
            }
            Err(failure) => {
                self.record_io_failure(failure.into());
                self.core.publication_failed(upload.id)?;
                Response::encode(buffer, 507, b"publication failed\n", "text/plain")?
            }
        };
        response.transferred_bytes = upload.written_bytes;
        request.phase = Phase::Response(response);
        Ok(())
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
                let Some(count_bytes) =
                    receive(&request.socket, &mut connection.header[*used_bytes..])?
                else {
                    return Ok(ConnectionAction::KeepOpen);
                };
                if count_bytes == 0 {
                    return Ok(ConnectionAction::Close);
                }

                *used_bytes += count_bytes;
                let received_bytes = &connection.header[..*used_bytes];
                let terminator_offset = received_bytes
                    .windows(4)
                    .position(|bytes| bytes == b"\r\n\r\n");
                if let Some(terminator_offset) = terminator_offset {
                    self.handle_request(
                        request,
                        received_bytes,
                        terminator_offset + 4,
                        buffer,
                        connection_views,
                    )?;
                } else if *used_bytes == HEADER_BYTES_MAX {
                    request.respond(buffer, 431, b"", "text/plain")?;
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

            Phase::Verify(verification) => {
                let remaining_bytes = verification.read.body_bytes - verification.verified_bytes;
                let wanted_bytes = TRANSFER_BYTES.min(remaining_bytes as usize);
                if wanted_bytes != 0 {
                    let count_bytes = files::read_at(
                        &verification.read.file,
                        &mut buffer[..wanted_bytes],
                        ENVELOPE_BYTES + verification.verified_bytes,
                    )?;
                    if count_bytes == 0 {
                        return Err(Error::UnexpectedEof);
                    }
                    verification.hasher.update(&buffer[..count_bytes]);
                    verification.verified_bytes += count_bytes as u64;
                }

                if verification.verified_bytes == verification.read.body_bytes {
                    let digest: Digest = verification.hasher.clone().finalize().into();
                    if digest != verification.expected_digest {
                        self.record_io_failure(Error::ChecksumMismatch);
                        request.respond(buffer, 500, b"checksum mismatch\n", "text/plain")?;
                        return Ok(ConnectionAction::KeepOpen);
                    }

                    let mut output = Cursor::new(&mut buffer[..]);
                    write!(
                        output,
                        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        verification.read.body_bytes,
                    )?;
                    let used_bytes = output.position() as usize;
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
                if download.read_bytes == download.read.body_bytes {
                    return Ok(ConnectionAction::Close);
                }

                let remaining_bytes = download.read.body_bytes - download.read_bytes;
                let wanted_bytes = TRANSFER_BYTES.min(remaining_bytes as usize);
                let count_bytes = files::read_at(
                    &download.read.file,
                    &mut buffer[..wanted_bytes],
                    ENVELOPE_BYTES + download.read_bytes,
                )?;
                if count_bytes == 0 {
                    return Err(Error::UnexpectedEof);
                }

                download.output = Output {
                    used_bytes: count_bytes,
                    sent_bytes: 0,
                };
                download.read_bytes += count_bytes as u64;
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

            // Setup has no suspension point. Reaching the poll loop here loses an applied outcome.
            Phase::CreatingUpload(_) | Phase::OpeningRead(_) => return Err(Error::State),
        }
        Ok(ConnectionAction::KeepOpen)
    }
}

fn respond_collection(request: &mut Request, buffer: &mut [u8], target: &str) -> Result<(), Error> {
    let mut output = [0; COLLECTION_RESPONSE_BYTES_MAX];
    let mut xml = Cursor::new(&mut output[..]);
    write!(
        xml,
        concat!(
            "<?xml version=\"1.0\"?><d:multistatus xmlns:d=\"DAV:\"><d:response>",
            "<d:href>{}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/>",
            "</d:resourcetype><d:getlastmodified>Thu, 01 Jan 1970 00:00:00 GMT",
            "</d:getlastmodified></d:prop><d:status>HTTP/1.1 200 OK</d:status>",
            "</d:propstat></d:response></d:multistatus>",
        ),
        target,
    )?;
    let used_bytes = xml.position() as usize;
    request.respond(buffer, 207, &output[..used_bytes], "application/xml")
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
