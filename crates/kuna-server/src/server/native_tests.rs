//! Native fault tests drive the server and storage adapter against disposable files and loopback
//! sockets. Run them with `cargo xtask native`. Scenarios can hold an I/O result before the server
//! applies it, then check the descriptor, pin or charge on either side of that transition.

mod deadlines;
mod namespace;
mod reads;
mod workers;

use std::{
    fs,
    io::{Read as _, Write as _},
    net::{Ipv4Addr, Shutdown, TcpListener, TcpStream},
    os::{
        fd::{AsFd, AsRawFd as _},
        unix::fs::{FileExt as _, MetadataExt as _},
    },
    path::PathBuf,
    time::Duration,
};

use kuna_core::{Config, EntryId, Key, UploadId};
use kuna_engine::{
    AppliedWrite, Completion, Job, PinnedRead, PrivateFile, Receipt, SetupCompletion, SetupJob,
    Submission,
};

use super::*;
use crate::{
    executor::{Executor, work::DiskCompletion},
    files::{
        TRANSFER_BYTES,
        faults::{self, Faults},
    },
    inspection::ConnectionPhase,
    protocol,
    test_directory::TestDirectory,
};

/// Observes one connection across the real poll. A negative control can omit its read interest,
/// but cannot provide readiness flags or change the driver's chosen timeout.
pub(super) struct PollProbe {
    slot: usize,
    omit_read_interest: bool,
    before_first_wait: Option<Box<dyn FnOnce() + Send>>,
    /// Test clock value to install after a successful kernel wait, before processing events.
    pub(super) resume_ms: Option<u64>,
    requested: PollFlags,
    last: Option<PollSample>,
}

#[derive(Clone, Copy, Debug)]
struct PollSample {
    requested: PollFlags,
    registered: PollFlags,
    events: PollFlags,
    wake: PollFlags,
    timeout: Timespec,
    ready: usize,
}

impl PollProbe {
    /// Records the driver's interest and, for the negative control only, removes read interest.
    pub(super) fn register(&mut self, slot: usize, interest: PollFlags) -> PollFlags {
        if slot != self.slot {
            return interest;
        }
        self.requested = interest;
        self.registered()
    }

    fn registered(&self) -> PollFlags {
        if self.omit_read_interest {
            self.requested - PollFlags::IN
        } else {
            self.requested
        }
    }

    /// Releases the held operation after the final queue check, not between driver turns.
    pub(super) fn before_poll(&mut self) {
        self.last = None;
        if let Some(release) = self.before_first_wait.take() {
            release();
        }
    }

    /// Records a successful kernel return. No sample is produced by an interrupted poll.
    pub(super) fn record(&mut self, fds: &[PollFd<'_>], timeout: Timespec, ready: usize) {
        self.last = Some(PollSample {
            requested: self.requested,
            registered: self.registered(),
            events: fds[self.slot + 1].revents(),
            wake: fds[CONNECTION_COUNT + 1].revents(),
            timeout,
            ready,
        });
    }
}

#[track_caller]
fn assert_download(reply: &[u8], body: &[u8]) {
    let head = format!(
        "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    assert_eq!(reply.get(..head.len()), Some(head.as_bytes()));
    assert_body_bytes("GET", &reply[head.len()..], body);
}

#[track_caller]
fn assert_body_bytes(label: &str, actual: &[u8], expected: &[u8]) {
    if let Some(offset) = actual.iter().zip(expected).position(|(a, b)| a != b) {
        panic!(
            "wrong {label} byte at {offset}: {} instead of {}",
            actual[offset], expected[offset]
        );
    }
    let matched = actual.len().min(expected.len());
    assert_eq!(
        actual.len(),
        expected.len(),
        "{label} length differs after {matched} matching bytes"
    );
}

struct Fixture {
    connections: [Connection; CONNECTION_COUNT],
    server: Server,
    directory: TestDirectory,
}

fn descriptor_path(fd: &impl AsFd) -> PathBuf {
    PathBuf::from(format!("/dev/fd/{}", fd.as_fd().as_raw_fd()))
}

fn descriptor_identity(path: &std::path::Path) -> Option<(u64, u64)> {
    match fs::metadata(path) {
        Ok(file) => Some((file.dev(), file.ino())),
        #[cfg(target_os = "macos")]
        Err(error) if error.raw_os_error() == Some(rustix::io::Errno::BADF.raw_os_error()) => None,
        #[cfg(target_os = "linux")]
        Err(error) if error.raw_os_error() == Some(rustix::io::Errno::NOENT.raw_os_error()) => {
            // ENOENT can also mean the descriptor directory disappeared. Check a known live
            // descriptor through the same route before accepting a vacant slot.
            let directory = path.parent().unwrap();
            let probe = fs::File::open(directory)
                .unwrap_or_else(|error| panic!("cannot observe {}: {error}", directory.display()));
            let probe_path = directory.join(probe.as_raw_fd().to_string());
            assert_same_file(&probe.metadata().unwrap(), &probe_path);
            None
        }
        Err(error) => panic!("cannot observe {}: {error}", path.display()),
    }
}

// Compare the file's own metadata, not the device reported by /dev/fd on macOS.
fn assert_same_file(original: &fs::Metadata, path: &std::path::Path) {
    let named = fs::metadata(path)
        .unwrap_or_else(|error| panic!("cannot observe {}: {error}", path.display()));
    assert_eq!((named.dev(), named.ino()), (original.dev(), original.ino()));
}

/// Observes a descriptor without retaining it. An external hard link prevents inode reuse from
/// disguising a leaked or closed descriptor, including after replacement or private unlink.
struct DescriptorObservation {
    path: PathBuf,
    identity: (u64, u64),
    _inode: TestDirectory,
}

impl DescriptorObservation {
    fn new(file: &fs::File, named_path: &std::path::Path) -> Self {
        let inode = TestDirectory::new();
        fs::hard_link(named_path, inode.0.join("observed")).unwrap();
        let path = descriptor_path(file);
        Self {
            identity: descriptor_identity(&path).unwrap(),
            path,
            _inode: inode,
        }
    }

    fn assert_open(&self) {
        assert_eq!(
            descriptor_identity(&self.path),
            Some(self.identity),
            "original descriptor must remain open"
        );
    }

    fn assert_closed(&self) {
        assert_ne!(
            descriptor_identity(&self.path),
            Some(self.identity),
            "original descriptor must be closed"
        );
    }
}

impl Fixture {
    fn new(disk_bytes_max: u64) -> Self {
        Self::in_directory(disk_bytes_max, TestDirectory::new())
    }

    fn in_directory(disk_bytes_max: u64, directory: TestDirectory) -> Self {
        Self::with_limits(disk_bytes_max, directory, Limits::default())
    }

    fn with_limits(disk_bytes_max: u64, directory: TestDirectory, limits: Limits) -> Self {
        let storage = Arc::new(Files::open(&directory.0).unwrap());
        let engine = Engine::new(
            Config {
                disk_bytes_max,
                entries_max: 4,
                uploads_max: 2,
                readers_max: 2,
            },
            limits,
        )
        .unwrap();

        let executor = DiskExecutor::controlled(Arc::clone(&storage));
        Self {
            connections: std::array::from_fn(|_| Connection::new()),
            server: Server::new(engine, storage, executor),
            directory,
        }
    }

    /// Start a PUT without executing queued work.
    fn queue_upload(
        &mut self,
        connection: &mut Connection,
        key: Key,
        body_bytes: u64,
        initial_body: &[u8],
    ) -> Result<(), Error> {
        self.server.begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key,
            body_bytes,
            initial_body,
        )
    }

    /// Begins an upload, then routes controlled results and drives available admission turns.
    fn begin_upload(
        &mut self,
        connection: &mut Connection,
        body_bytes: u64,
        initial_body: &[u8],
    ) -> Result<(), Error> {
        self.queue_upload(connection, key(), body_bytes, initial_body)?;
        self.progress_connection(connection)
    }

    /// Begins a read and routes controlled executor results before returning.
    fn begin_read(&mut self, connection: &mut Connection) {
        self.server
            .begin_read(
                connection.request.as_mut().unwrap(),
                &mut connection.buffer,
                key(),
            )
            .unwrap();
        self.progress_connection(connection).unwrap();
    }

    /// Steps the connection, then routes controlled results and drives available admission turns.
    fn step_connection(
        &mut self,
        connection: &mut Connection,
        events: PollFlags,
    ) -> Result<ConnectionAction, Error> {
        let action = self.server.step_connection(connection, events)?;
        self.progress_connection(connection)?;
        Ok(action)
    }

    /// Closes the request, then drives controlled progress for pending work.
    fn close_connection(&mut self, connection: &mut Connection) -> Result<(), Error> {
        self.server.close_connection(connection)?;
        self.progress_connection(connection)
    }

    /// Attempts to submit the upload chunk, then drives bounded controlled progress.
    /// The chunk can remain buffered when no operation credit or transfer buffer is available.
    fn write_upload_chunk(
        &mut self,
        connection: &mut Connection,
        count_bytes: usize,
    ) -> Result<(), Error> {
        self.server.write_upload_chunk(
            connection.request.as_mut().unwrap(),
            &connection.buffer[..count_bytes],
            &connection.read_ahead,
        )?;
        self.progress_connection(connection)
    }

    /// Routes controlled executor results and drives bounded admission and upload turns.
    /// Use the server methods directly when a test needs to observe queued work before routing.
    ///
    /// Slot zero must have no request. The two connections are swapped back even on `Err`.
    fn progress_connection(&mut self, connection: &mut Connection) -> Result<(), Error> {
        assert!(self.connections[0].request.is_none());
        std::mem::swap(&mut self.connections[0], connection);
        let result = (|| {
            // Allow one turn per victim, then reservation, prefix write and publication.
            for _ in 0..self.server.engine.config().entries_max + 4 {
                self.server.progress_jobs(&mut self.connections)?;
                let Some(request) = &self.connections[0].request else {
                    break;
                };
                if !matches!(request.phase, Phase::Admitting(_) | Phase::Upload(_))
                    || !self.server.engine.has_operation_credit()
                    || !self.server.request_ready(request)?
                {
                    break;
                }
                self.server
                    .step_connection(&mut self.connections[0], PollFlags::empty())?;
            }
            Ok(())
        })();
        std::mem::swap(&mut self.connections[0], connection);
        result
    }

    fn cleanup_step(&mut self) -> Result<(), Error> {
        self.server.cleanup_cursor = 0;
        self.server.cleanup_step()?;
        self.server.progress_jobs(&mut self.connections)
    }

    /// Issues and executes the job and records its completion. The caller applies the result.
    fn execute_job<P, R>(
        &mut self,
        job: Job<P>,
        execute: impl FnOnce(Job<P>, &Files) -> Completion<R>,
    ) -> Result<Completion<R>, Error> {
        let job = issue_job(&mut self.server.engine, job);
        let completion = execute(job, &self.server.storage);
        self.notify(completion.receipt());
        Ok(completion)
    }

    /// An initial notification must be accepted. Replays are checked separately.
    #[track_caller]
    fn notify(&mut self, receipt: Receipt) {
        assert!(self.server.engine.finished(receipt).unwrap());
    }

    fn visible_path(&self) -> PathBuf {
        self.directory.0.join("a".repeat(64))
    }

    fn private_path(&self, entry: EntryId) -> PathBuf {
        self.directory
            .0
            .join(format!(".upload-{}-{}", entry.slot(), entry.generation()))
    }

    #[track_caller]
    fn assert_charges(&self, reserved_bytes: u64, stored_bytes: u64) {
        let observed = self.server.engine.inspect(0);
        assert_eq!(
            (observed.reserved_bytes, observed.stored_bytes),
            (reserved_bytes, stored_bytes)
        );
    }

    #[track_caller]
    fn assert_credits(&self, available: usize, buffers_available: usize) {
        let ops = self.server.engine.operations();
        assert_eq!(
            (ops.available, ops.buffers_available),
            (available, buffers_available)
        );
    }

    fn assert_namespace_fenced(&mut self) {
        assert_eq!(
            self.server.engine.prepare_read::<fs::File>(key()).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        // These histories keep the old value pinned, so it is not even a victim candidate.
        assert!(self.server.engine.prepare_eviction(4).unwrap().is_none());
        assert_eq!(
            self.server.engine.begin_upload(key(), 1),
            Err(Failure::Busy)
        );
    }

    /// Prepares a complete body through ordinary Engine setup/write jobs, without sealing or
    /// publishing. Fault tests for those earlier phases must drive them explicitly instead.
    fn written_upload(&mut self, body: &[u8]) -> (UploadId, PrivateFile<fs::File>) {
        self.written_upload_for(key(), body)
    }

    fn private_upload_for(
        &mut self,
        key: Key,
        body_bytes: u64,
    ) -> (UploadId, PrivateFile<fs::File>) {
        let upload = self.server.engine.begin_upload(key, body_bytes).unwrap();
        let job = self.server.engine.prepare_setup(upload).unwrap();
        let job = issue_job(&mut self.server.engine, job);
        let completion = self.execute_setup(job);
        self.notify(completion.receipt());
        let setup = self.server.engine.apply_setup(completion).unwrap();
        assert!(setup.succeeded && setup.delivered);
        (upload, setup.private.unwrap())
    }

    /// Run the worker's setup path inline, leaving notification and application to the caller.
    fn execute_setup(&self, job: SetupJob<fs::File>) -> SetupCompletion<fs::File> {
        let returned = DiskJob::Setup(job)
            .execute(Arc::clone(&self.server.storage))
            .unwrap();
        let (DiskCompletion::Setup(completion), _store) = returned.into_parts() else {
            panic!("expected a setup result");
        };
        completion
    }

    fn write_private(
        &mut self,
        upload: UploadId,
        file: PrivateFile<fs::File>,
        body: &[u8],
    ) -> AppliedWrite<fs::File> {
        let job = self
            .server
            .engine
            .prepare_write(upload, file, body)
            .unwrap();
        let completion = self
            .execute_job(job, |job, _| job.execute(files::write_private))
            .unwrap();
        let written = self.server.engine.apply_write(completion).unwrap();
        assert!(written.delivered);
        written
    }

    fn written_upload_for(&mut self, key: Key, body: &[u8]) -> (UploadId, PrivateFile<fs::File>) {
        let (upload, file) = self.private_upload_for(key, body.len() as u64);
        let written = self.write_private(upload, file, body);
        assert_eq!(written.outcome.written_bytes(), body.len());
        assert_eq!(written.outcome.failure(), None);
        (upload, written.private)
    }

    fn open_read(&mut self) -> PinnedRead<fs::File> {
        let job = self.server.engine.prepare_read(key()).unwrap().unwrap();

        let completion = self
            .execute_job(job, |job, storage| {
                job.open(|value| storage.open_value(value))
            })
            .unwrap();
        self.server
            .engine
            .apply_read(completion, &mut [])
            .unwrap()
            .read
    }

    fn finish_read(&mut self, read: PinnedRead<fs::File>) {
        if let Some(job) = self
            .server
            .engine
            .prepare_close(Closing::Read(read))
            .unwrap()
        {
            let completion = self.execute_job(job, |job, _| job.close()).unwrap();
            self.server.engine.apply_close(completion).unwrap();
        }
    }

    #[track_caller]
    fn assert_read_body(&mut self, expected: &[u8]) {
        let read = self.open_read();
        let file = read.file().unwrap();
        assert_eq!(file.metadata().unwrap().len(), 48 + expected.len() as u64);
        let mut bytes = vec![0; expected.len()];
        file.read_exact_at(&mut bytes, 48).unwrap();
        assert_eq!(bytes, expected);
        self.finish_read(read);
    }

    /// Retry after a failed first PUT. Only the marker may remain before fresh admission.
    fn cleanup_and_retry_first_put(&mut self) {
        self.cleanup_step().unwrap();
        self.assert_charges(0, 0);
        assert!(!self.directory.0.join(".upload-0-1").try_exists().unwrap());
        assert_eq!(fs::read_dir(&self.directory.0).unwrap().count(), 1);
        assert!(self.directory.0.join(".kuna").is_file());
        self.put(b"new");
        self.assert_charges(0, 51);
    }

    fn put(&mut self, body: &[u8]) -> EntryId {
        self.put_with_prefix(body, body.len().min(TRANSFER_BYTES))
    }

    fn put_with_prefix(&mut self, body: &[u8], prefix_bytes: usize) -> EntryId {
        let (mut connection, _peer) = connected_pair();
        let (initial, remaining) = body.split_at(prefix_bytes);
        self.begin_upload(&mut connection, body.len() as u64, initial)
            .unwrap();
        for chunk in remaining.chunks(TRANSFER_BYTES) {
            connection.buffer[..chunk.len()].copy_from_slice(chunk);
            self.write_upload_chunk(&mut connection, chunk.len())
                .unwrap();
        }

        let view = self.server.connection_view(0, &connection).unwrap();
        assert_eq!(view.transferred_bytes, body.len() as u64);
        assert!(connection.buffer.starts_with(b"HTTP/1.1 201 "));
        let entry = self.server.engine.lookup(key()).unwrap();
        let stored = fs::read(self.visible_path()).unwrap();
        assert_eq!(stored.len(), 48 + body.len());
        assert_eq!(&stored[48..], body);
        self.close_connection(&mut connection).unwrap();
        entry
    }
}

/// Submits the job and records its start without executing it. The caller controls execution,
/// completion notification and application so the scenario can observe each boundary.
fn issue_job<P>(engine: &mut Engine, job: Job<P>) -> Job<P> {
    let mut queued = None;
    let id = engine
        .submit(job, |job| {
            queued = Some(job);
            Submission::Accepted
        })
        .unwrap();
    engine.executing(id).unwrap();
    queued.unwrap()
}

fn key() -> Key {
    Key::object(&[b'a'; 64]).unwrap()
}

fn connected_pair() -> (Connection, TcpStream) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    let peer = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
    let (socket, _) = listener.accept().unwrap();
    socket.set_nonblocking(true).unwrap();
    let mut connection = Connection::new();
    connection.request = Some(Request::new(socket, REQUEST_LIFETIME_MS));
    (connection, peer)
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_controlled_execution_routes_queued_results_after_request_and_upload_slot_reuse() {
    let mut fixture = Fixture::new(4096);
    let (a, _a_peer) = connected_pair();
    let (b, _b_peer) = connected_pair();
    let mut connections: [Connection; CONNECTION_COUNT] =
        std::array::from_fn(|_| Connection::new());
    connections[0] = a;
    connections[1] = b;

    let b_key = Key::object(&[b'b'; 64]).unwrap();
    let c_key = Key::object(&[b'c'; 64]).unwrap();
    fixture
        .queue_upload(&mut connections[0], key(), 100, b"part")
        .unwrap();
    fixture
        .queue_upload(&mut connections[1], b_key, 5, b"bravo")
        .unwrap();

    let active_upload = |server: &Server, connection: &Connection| {
        let view = server.connection_view(0, connection).unwrap();
        view.upload.unwrap()
    };
    let old = active_upload(&fixture.server, &connections[0]);
    assert!(connections[..2].iter().all(|connection| matches!(
        connection.request.as_ref().unwrap().phase,
        Phase::Pending { .. }
    )));
    assert_eq!(fixture.server.engine.operations().queued, 2);
    assert_eq!(fixture.server.engine.operations().available, 6);
    assert_eq!(
        fs::read_dir(&fixture.directory.0).unwrap().count(),
        1,
        "submission must not execute setup inline"
    );

    fixture
        .server
        .close_connection(&mut connections[0])
        .unwrap();
    assert_eq!(fixture.server.engine.operations().queued, 2);
    let (mut c, _c_peer) = connected_pair();
    connections[0].request = c.request.take();
    fixture
        .queue_upload(&mut connections[0], c_key, 7, b"charlie")
        .unwrap();
    let replacement = active_upload(&fixture.server, &connections[0]);
    assert_eq!(old.slot(), replacement.slot());
    assert_ne!(old.generation(), replacement.generation());
    assert_eq!(fixture.server.engine.operations().queued, 3);

    // The router applies setup and schedules closure for the obsolete file. The two live
    // connections each take a write turn and a publication turn.
    fixture.server.progress_jobs(&mut connections).unwrap();
    for _ in 0..2 {
        for connection in &mut connections[..2] {
            fixture
                .server
                .step_connection(connection, PollFlags::empty())
                .unwrap();
        }
        fixture.server.progress_jobs(&mut connections).unwrap();
    }

    for (connection, (name, body)) in connections
        .iter()
        .zip([("c", b"charlie".as_slice()), ("b", b"bravo")])
    {
        assert!(connection.buffer.starts_with(b"HTTP/1.1 201 "));
        assert!(matches!(
            connection.request.as_ref().unwrap().phase,
            Phase::Response(_)
        ));
        let view = fixture.server.connection_view(0, connection).unwrap();
        assert_eq!(view.transferred_bytes, body.len() as u64);
        let stored = fs::read(fixture.directory.0.join(name.repeat(64))).unwrap();
        assert_eq!(&stored[48..], body);
    }
    assert!(fixture.server.engine.lookup(key()).is_none());
    fixture.assert_charges(0, 256);
    fixture.assert_credits(8, 8);

    for connection in &mut connections {
        fixture.close_connection(connection).unwrap();
    }
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 108);
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 3);
    assert_eq!(fixture.server.engine.uploads().count(), 0);
    assert!(fixture.server.pending.iter().all(Option::is_none));
}

#[test]
#[ignore = "real filesystem: cargo xtask native"]
fn native_descriptor_observer_rejects_false_closure_and_wrong_file() {
    let directory = TestDirectory::new();
    let path = directory.0.join("original");
    let other_path = directory.0.join("other");
    fs::write(&path, b"same").unwrap();
    fs::write(&other_path, b"same").unwrap();
    let file = fs::File::open(&path).unwrap();
    let other = fs::File::open(other_path).unwrap();
    let mut observation = DescriptorObservation::new(&file, &path);
    observation.assert_open();
    assert!(std::panic::catch_unwind(|| observation.assert_closed()).is_err());

    // Existence, length and bytes all agree. Only descriptor identity exposes this substitution.
    let original_path = observation.path.clone();
    observation.path = descriptor_path(&other);
    let other_identity = descriptor_identity(&observation.path).unwrap();
    assert!(std::panic::catch_unwind(|| observation.assert_open()).is_err());

    // An observation error such as ENOTDIR is not evidence that the descriptor closed.
    observation.path = path.join("not-a-directory");
    assert!(std::panic::catch_unwind(|| observation.assert_closed()).is_err());

    // Lose only the observation route, not the descriptor or its backing file.
    let route = directory.0.join("descriptors");
    std::os::unix::fs::symlink("/dev/fd", &route).unwrap();
    observation.path = route.join(file.as_raw_fd().to_string());
    observation.assert_open();
    fs::remove_file(&route).unwrap();
    let unavailable = std::panic::catch_unwind(|| observation.assert_closed());
    fs::create_dir(&route).unwrap();
    let empty = std::panic::catch_unwind(|| observation.assert_closed());
    fs::remove_dir(&route).unwrap();
    std::os::unix::fs::symlink("/dev/fd", &route).unwrap();
    observation.assert_open();
    assert!(
        unavailable.is_err(),
        "missing descriptor route passed as closure"
    );
    assert!(empty.is_err(), "empty directory passed as closure");

    observation.path = original_path;
    drop(file);
    observation.assert_closed();

    // Replace an owned slot atomically. Another test could claim it between close and open.
    let file = fs::File::open(&path).unwrap();
    let reused = DescriptorObservation::new(&file, &path);
    fs::remove_file(path).unwrap();
    let mut slot = file.into();
    rustix::io::dup2(&other, &mut slot).unwrap();
    assert_eq!(descriptor_identity(&reused.path), Some(other_identity));
    reused.assert_closed();
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_connection_actions_keep_waiting_open_and_close_on_the_last_write() {
    let mut fixture = Fixture::new(4096);
    let (mut connection, peer) = connected_pair();
    for events in [PollFlags::empty(), PollFlags::IN] {
        assert_eq!(
            fixture.step_connection(&mut connection, events).unwrap(),
            ConnectionAction::KeepOpen,
        );
    }
    peer.shutdown(Shutdown::Write).unwrap();
    input_events(&connection);
    assert_eq!(
        fixture
            .step_connection(&mut connection, PollFlags::IN)
            .unwrap(),
        ConnectionAction::Close,
    );
    fixture.close_connection(&mut connection).unwrap();

    let (mut connection, mut peer) = connected_pair();
    connection
        .request
        .as_mut()
        .unwrap()
        .respond(&mut connection.buffer, response::INVALID_REQUEST)
        .unwrap();
    assert_eq!(
        fixture
            .step_connection(&mut connection, PollFlags::empty())
            .unwrap(),
        ConnectionAction::KeepOpen,
    );

    // Limit the actual write, not the output range. The rest of the response is still pending.
    let request = connection.request.as_mut().unwrap();
    let Phase::Response(response) = &mut request.phase else {
        panic!("expected a buffered reply");
    };
    let output = &mut response.output;
    let write_one = |bytes: &[u8]| request.socket.write(&bytes[..1]);
    assert_eq!(
        send(
            &connection.buffer,
            output,
            ConnectionAction::Close,
            write_one
        ),
        Ok(ConnectionAction::KeepOpen)
    );
    assert_eq!(output.sent_bytes, 1);
    assert!(output.sent_bytes < output.used_bytes);
    for kind in [io::ErrorKind::WouldBlock, io::ErrorKind::Interrupted] {
        assert_eq!(
            send(
                &connection.buffer,
                output,
                ConnectionAction::Close,
                |_| Err(kind.into())
            ),
            Ok(ConnectionAction::KeepOpen)
        );
        assert_eq!(output.sent_bytes, 1);
    }

    fixture.server.fixed_now_ms = Some(0);
    fixture.connections[0] = connection;
    let mut received = Vec::new();
    peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
    let deadline = Instant::now() + Duration::from_secs(2);
    while let Some(request) = &fixture.connections[0].request {
        let Phase::Response(response) = &request.phase else {
            panic!("a short write must retain the response");
        };
        let output = &response.output;
        assert!(output.sent_bytes < output.used_bytes);
        let start = received.len();
        received.resize(output.sent_bytes, 0);
        peer.read_exact(&mut received[start..]).unwrap();
        assert!(Instant::now() < deadline);
        poll_once(&mut fixture);
    }
    peer.read_to_end(&mut received).unwrap();
    assert_eq!(received, b"HTTP/1.1 400 Result\r\nContent-Length: 16\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\ninvalid request\n");
}

fn poll_once(fixture: &mut Fixture) -> PollSample {
    poll_resuming(fixture, None)
}

fn poll_resuming(fixture: &mut Fixture, resume_ms: Option<u64>) -> PollSample {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    fixture.server.poll_probe = Some(PollProbe {
        slot: 0,
        omit_read_interest: false,
        before_first_wait: None,
        resume_ms,
        requested: PollFlags::empty(),
        last: None,
    });
    fixture
        .server
        .poll_turn(&Listener::Tcp(listener), &mut fixture.connections)
        .unwrap();
    fixture.server.poll_probe.take().unwrap().last.unwrap()
}

fn input_events(connection: &Connection) -> PollFlags {
    let socket = &connection.request.as_ref().unwrap().socket;
    let mut fds = [PollFd::new(socket, PollFlags::IN)];
    assert_eq!(
        poll(&mut fds, Some(&Timespec { tv_sec: 1, tv_nsec: 0 })).unwrap(),
        1
    );
    let events = fds[0].revents();
    assert!(events.contains(PollFlags::IN));
    events
}

#[test]
#[ignore = "real sockets and request dispatch: cargo xtask native"]
fn native_inspection_action_requires_complete_valid_inspection_headers() {
    fn receive(server: &mut Server, connection: &mut Connection) -> ConnectionAction {
        let events = input_events(connection);
        server.step_connection(connection, events).unwrap()
    }

    let mut fixture = Fixture::new(4096);
    let (mut connection, mut peer) = connected_pair();
    peer.write_all(b"GET /_inspect HTTP/1.1\r\nContent-Length: 1\r\n\r\nx")
        .unwrap();
    assert_eq!(
        receive(&mut fixture.server, &mut connection),
        ConnectionAction::KeepOpen
    );
    assert!(connection.buffer.starts_with(b"HTTP/1.1 405 "));
    fixture.close_connection(&mut connection).unwrap();

    let (mut connection, mut peer) = connected_pair();
    for (bytes, action) in [
        (
            b"GET /_inspect?slot=2".as_slice(),
            ConnectionAction::KeepOpen,
        ),
        (
            b" HTTP/1.1\r\n\r\n",
            ConnectionAction::Inspect { page_start: 2 },
        ),
    ] {
        peer.write_all(bytes).unwrap();
        assert_eq!(receive(&mut fixture.server, &mut connection), action);
        assert!(matches!(
            connection.request.as_ref().unwrap().phase,
            Phase::Headers { .. }
        ));
    }
    fixture.close_connection(&mut connection).unwrap();
}

#[test]
#[ignore = "real server and workers: cargo xtask native"]
fn native_inspection_counts_a_known_allocation() {
    let fixture = Fixture::new(4096);
    let sample = || {
        let mut output = [0; CAPTURE_BYTES_MAX];
        let bytes = fixture
            .server
            .encode_inspection(&mut output, 0, &[None; CONNECTION_COUNT], None)
            .unwrap();
        let report: serde_json::Value = serde_json::from_slice(bytes).unwrap();
        (
            report["application_allocations"].as_u64().unwrap(),
            report["application_allocated_bytes"].as_u64().unwrap(),
        )
    };

    // A flat meter would pass the executable's upper bounds. Other tests and JSON parsing
    // share this allocator, so only a lower bound is meaningful here.
    let (calls, bytes) = sample();
    let probe = std::hint::black_box(vec![0_u8; 65536]);
    let (calls_after, bytes_after) = sample();
    assert!(calls_after > calls);
    assert!(bytes_after >= bytes + probe.len() as u64);
}

#[test]
#[ignore = "real sockets and applied-state capture: cargo xtask native"]
fn native_on_demand_inspection_captures_all_current_slots_before_responding() {
    let mut fixture = Fixture::new(4096);
    let mut peers = Vec::new();
    for connection in &mut fixture.connections {
        let (accepted, peer) = connected_pair();
        *connection = accepted;
        peers.push(peer);
    }

    let core_before = fixture.server.engine.inspect(0);
    let operations_before = fixture.server.engine.operations();
    let mut expected_connections: Vec<_> = (0..16)
        .map(|slot| {
            serde_json::json!({
                "slot": slot,
                "phase": "headers",
                "upload": null,
                "reader": null,
                "transferred_bytes": 0,
                "deadline_ms": 10_000,
            })
        })
        .collect();

    for (index, readiness) in [(5, "saturated"), (6, "ready")] {
        peers[index]
            .write_all(b"GET /_inspect HTTP/1.1\r\n\r\n")
            .unwrap();
        let event_before = fixture.server.event_position;
        let events = input_events(&fixture.connections[index]);
        assert_eq!(
            fixture
                .server
                .serve_connection(&mut fixture.connections, index, events)
                .unwrap(),
            ConnectionAction::KeepOpen,
        );
        let connection = &fixture.connections[index];
        let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
            panic!("inspection must finish capture before starting its response");
        };
        let bytes = &connection.buffer[..response.output.used_bytes];
        assert!(bytes.starts_with(b"HTTP/1.1 200 "));
        let head_bytes = protocol::complete_head_bytes(bytes).unwrap();
        let capture: serde_json::Value = serde_json::from_slice(&bytes[head_bytes..]).unwrap();
        assert_eq!(
            capture["connections"],
            serde_json::json!(expected_connections)
        );
        assert_eq!(capture["adapter_event_position"], event_before + 1);
        assert_eq!(capture["readiness"], readiness);
        assert_eq!(capture["engine"]["available"], 8);
        assert_eq!(fixture.server.engine.inspect(0), core_before);
        assert_eq!(fixture.server.engine.operations(), operations_before);

        // The next request must see both retirement and the first request's new response phase.
        fixture
            .server
            .close_connection(&mut fixture.connections[1])
            .unwrap();
        expected_connections[1] = serde_json::Value::Null;
        expected_connections[index]["phase"] = serde_json::json!("response");
    }

    for connection in &mut fixture.connections {
        fixture.server.close_connection(connection).unwrap();
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_store_io_errors_stop_startup_without_claiming_or_discarding_files() {
    let directory = TestDirectory::new();
    {
        let _fault = faults::install(Faults {
            enumeration_calls_before_failure: Some(0),
            ..Faults::default()
        });
        assert!(matches!(Files::open(&directory.0), Err(files::Error::Io)));
        assert_eq!(fs::read_dir(&directory.0).unwrap().count(), 0);
    }

    let storage = Files::open(&directory.0).unwrap();

    // Independent KUNA0001 bytes for "abc", including its literal SHA-256 digest.
    let abc_digest = [
        0xba, 0x78, 0x16, 0xbf, 0x8f, 0x01, 0xcf, 0xea, 0x41, 0x41, 0x40, 0xde, 0x5d, 0xae, 0x22,
        0x23, 0xb0, 0x03, 0x61, 0xa3, 0x96, 0x17, 0x7a, 0x9c, 0xb4, 0x10, 0xff, 0x61, 0xf2, 0x00,
        0x15, 0xad,
    ];
    let mut retained = b"KUNA0001".to_vec();
    retained.extend_from_slice(&3_u64.to_le_bytes());
    retained.extend_from_slice(&abc_digest);
    retained.extend_from_slice(b"abc");
    let path = directory.0.join("a".repeat(64));
    fs::write(&path, &retained).unwrap();

    for fault in [
        Faults {
            enumeration_calls_before_failure: Some(1),
            ..Faults::default()
        },
        Faults {
            should_fail_envelope_read: true,
            ..Faults::default()
        },
    ] {
        let mut state = Engine::new(Config::standard(1024), Limits::default()).unwrap();
        let _fault = faults::install(fault);
        assert!(matches!(storage.recover(&mut state), Err(files::Error::Io)));
        assert!(directory.0.join(".kuna").is_file());
        assert_eq!(fs::read(&path).unwrap(), retained);
    }

    // Recovery starts with fresh metadata after failure, but keeps the same owned store.
    let mut restarted = Engine::new(Config::standard(1024), Limits::default()).unwrap();
    storage.recover(&mut restarted).unwrap();
    assert_eq!(restarted.inspect(0).stored_bytes, 51);
    let entry = restarted.lookup(key()).unwrap();
    assert_eq!(restarted.entry(entry).unwrap().value().digest(), abc_digest);
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_creation_failure_keeps_charge_until_cleanup_and_allows_retry() {
    let mut fixture = Fixture::new(148);
    let (mut connection, _peer) = connected_pair();

    // Block the first entry's private name before creation, even when tests run as root.
    // The literal name makes a lost fault schedule fail at the response assertion below.
    let blocker = fixture.directory.0.join(".upload-0-1");
    fs::create_dir(&blocker).unwrap();
    fixture.begin_upload(&mut connection, 100, b"").unwrap();

    let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
        panic!("creation failure must produce an HTTP response");
    };
    assert_eq!(
        &connection.buffer[..response.output.used_bytes],
        b"HTTP/1.1 507 Result\r\nContent-Length: 21\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nfile creation failed\n"
    );
    assert!(matches!(&response.retained, Owner::None));
    assert_eq!(fixture.server.io_failure_count, 1);
    assert_eq!(fixture.server.last_io_failure, Some("Io"));
    assert!(fixture.server.engine.lookup(key()).is_none());

    // A 100-byte reservation plus the independently specified 48-byte envelope remains charged.
    fixture.assert_charges(0, 148);
    assert!(blocker.is_dir());
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 2);

    fixture.close_connection(&mut connection).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 148);
    assert_eq!(fixture.server.io_failure_count, 2);
    assert!(blocker.is_dir());

    fs::remove_dir(&blocker).unwrap();
    fixture.cleanup_and_retry_first_put();
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_initial_envelope_failure_keeps_file_and_charge_until_cleanup() {
    for prefix_bytes in [0, 7] {
        let mut fixture = Fixture::new(148);
        let (mut connection, _peer) = connected_pair();
        let request_prefix_pointer = connection.request_prefix.as_ptr();
        let transfer_buffer_pointer = connection.buffer.as_ptr();
        let _fault = faults::install(Faults {
            initial_envelope_prefix_bytes: Some(prefix_bytes),
            ..Faults::default()
        });

        fixture.begin_upload(&mut connection, 100, b"").unwrap();

        // The real completion router handles ordinary I/O failure by closing the request. Queue
        // submission itself succeeds and cannot report an outcome that has not executed yet.
        assert!(connection.request.is_none());
        assert_eq!(fixture.server.io_failure_count, 1);
        assert_eq!(fixture.server.last_io_failure, Some("Io"));
        let private = fixture.directory.0.join(".upload-0-1");
        let entries = fs::read_dir(&fixture.directory.0)
            .unwrap()
            .collect::<io::Result<Vec<_>>>()
            .unwrap();
        assert_eq!(entries.len(), 2);
        assert!(fixture.directory.0.join(".kuna").is_file());
        assert_eq!(fs::metadata(&private).unwrap().len(), prefix_bytes as u64);
        fixture.assert_charges(0, 148);

        fixture.close_connection(&mut connection).unwrap();
        fixture.assert_charges(0, 148);
        assert!(private.exists());
        assert_eq!(connection.request_prefix.as_ptr(), request_prefix_pointer);
        assert_eq!(connection.buffer.as_ptr(), transfer_buffer_pointer);

        fixture.cleanup_and_retry_first_put();
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_private_body_partial_error_applies_progress_before_cancel_and_cleanup() {
    for prefix_bytes in [0, 3] {
        let mut fixture = Fixture::new(1024);
        let (upload, file) = fixture.private_upload_for(key(), 8);
        let entry = fixture.server.engine.upload(upload).unwrap().entry();
        {
            let _fault = faults::install(Faults {
                private_write_bytes_before_failure: Some(prefix_bytes),
                ..Faults::default()
            });

            // Observe Engine's actual applied progress before cancellation. The HTTP router closes
            // a failed request in that same turn, so this observation belongs at the Engine boundary.
            let applied = fixture.write_private(upload, file, b"abcdefgh");
            assert_eq!(applied.outcome.written_bytes(), prefix_bytes);
            assert!(applied.outcome.failure().is_some());
            let progress = fixture.server.engine.upload(upload).unwrap();
            assert_eq!(progress.written_bytes(), prefix_bytes as u64);
            assert_eq!(
                applied.private.file().metadata().unwrap().len(),
                48 + prefix_bytes as u64
            );
            let private = fixture.private_path(entry);
            let descriptor = DescriptorObservation::new(applied.private.file(), &private);
            assert_eq!(
                &fs::read(&private).unwrap()[48..],
                &b"abcdefgh"[..prefix_bytes]
            );
            fixture.assert_charges(56, 0);
            assert_eq!(fixture.server.engine.operations().available, 8);
            fixture
                .server
                .retire(Closing::Private(entry, applied.private))
                .unwrap();
            fixture.server.engine.cancel_upload(upload).unwrap();
            descriptor.assert_open();
            fixture
                .server
                .progress_jobs(&mut fixture.connections)
                .unwrap();
            descriptor.assert_closed();
            fixture.assert_charges(0, 56);
        }
        fixture.cleanup_step().unwrap();
        fixture.assert_charges(0, 0);
        fixture.put(b"healthy");
    }
}

// Independently specified KUNA0001 envelope for b"abcdefgh", including its SHA-256 vector.
// Do not derive this expectation from the production encoder or upload hash state.
const COMPLETE_ENVELOPE: [u8; 48] = [
    75, 85, 78, 65, 48, 48, 48, 49, 8, 0, 0, 0, 0, 0, 0, 0, 156, 86, 204, 81, 179, 116, 195, 186,
    24, 146, 16, 213, 182, 212, 191, 87, 121, 13, 53, 28, 150, 196, 124, 2, 25, 14, 207, 30, 67, 6,
    53, 171,
];

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_publication_errors_preserve_old_value_and_charge_until_cleanup_retry() {
    for final_prefix in [Some(0), Some(17), Some(47), None] {
        let mut fixture = Fixture::new(4096);
        let old = fixture.put(b"old");
        let visible = fixture.visible_path();
        let old_bytes = fs::read(&visible).unwrap();
        let old_metadata = fs::metadata(&visible).unwrap();
        let (mut connection, _peer) = connected_pair();
        fixture.begin_upload(&mut connection, 8, b"abc").unwrap();
        let Phase::Upload(upload) = &connection.request.as_ref().unwrap().phase else {
            panic!("the incomplete upload must own its private descriptor");
        };
        let entry = upload.progress.entry;
        let upload_id = upload.progress.id;
        let private = fixture.private_path(entry);
        let descriptor = DescriptorObservation::new(upload.file.file(), &private);
        let original = upload.file.file().metadata().unwrap();
        let mut expected = vec![0; 48];
        expected[..8].copy_from_slice(b"KUNA0001");
        expected.extend_from_slice(b"abcdefgh");
        let prefix_bytes = final_prefix.unwrap_or(48);
        expected[..prefix_bytes].copy_from_slice(&COMPLETE_ENVELOPE[..prefix_bytes]);

        {
            let _fault = faults::install(Faults {
                final_envelope_prefix_bytes: final_prefix,
                should_fail_rename: final_prefix.is_none(),
                should_fail_private_unlink: true,
                ..Faults::default()
            });
            connection.buffer[..5].copy_from_slice(b"defgh");
            fixture.write_upload_chunk(&mut connection, 5).unwrap();
            let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
                panic!("publication failure must produce an HTTP response");
            };
            assert_eq!(
                &connection.buffer[..response.output.used_bytes],
                b"HTTP/1.1 507 Result\r\nContent-Length: 19\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\npublication failed\n"
            );
            assert!(matches!(response.retained, Owner::None));
            assert_eq!(response.transferred_bytes, 8);
            assert!(fixture.server.engine.upload(upload_id).is_none());
            assert_eq!(
                fixture.server.engine.entry(entry).unwrap().state(),
                EntryState::Garbage
            );

            // Old value (3 + 48) and failed full replacement (8 + 48), not just its prefix.
            fixture.assert_charges(0, 107);
            assert_eq!(fixture.server.engine.lookup(key()), Some(old));
            assert_eq!(fs::read(&visible).unwrap(), old_bytes);
            assert_eq!(fs::metadata(&visible).unwrap().ino(), old_metadata.ino());
            assert_eq!(fs::read(&private).unwrap(), expected);
            assert_same_file(&original, &private);
            descriptor.assert_closed();
            assert_eq!(fixture.server.io_failure_count, 1);
            assert_eq!(fixture.server.engine.operations().available, 8);
            fixture.assert_read_body(b"old");

            fixture.close_connection(&mut connection).unwrap();
            fixture.cleanup_step().unwrap();
            assert_eq!(fixture.server.io_failure_count, 2);
            fixture.assert_charges(0, 107);
            assert_eq!(fs::read(&private).unwrap(), expected);
            assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 3);
        }

        fixture.cleanup_step().unwrap();
        assert!(!private.exists());
        fixture.assert_charges(0, 51);
        assert_eq!(fixture.server.engine.lookup(key()), Some(old));
        fixture.put(b"healthy");
        fixture.assert_charges(0, 55);
        assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 2);
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_cancelled_owned_write_settles_before_cleanup_after_slot_reuse() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.server.engine.begin_upload(key(), 4).unwrap();
    let entry = fixture.server.engine.upload(old).unwrap().entry();
    let mut file = fixture.server.storage.create(entry).unwrap();
    files::write_initial_envelope(&mut file).unwrap();
    let job = fixture
        .server
        .engine
        .prepare_write(old, PrivateFile::new(file), b"body")
        .unwrap();
    let job = issue_job(&mut fixture.server.engine, job);
    fixture.server.engine.cancel_upload(old).unwrap();
    let replacement = fixture.server.engine.begin_upload(Key::Probe, 4).unwrap();
    assert_eq!(old.slot(), replacement.slot());
    assert_ne!(old.generation(), replacement.generation());
    let path = fixture.private_path(entry);
    fixture.cleanup_step().unwrap();
    assert!(path.is_file());
    assert_eq!(
        fixture.server.engine.prepare_cleanup(entry).err(),
        Some(kuna_engine::OperationError::State)
    );
    fixture.assert_charges(52, 52);

    let completion = job.execute(files::write_private);
    let receipt = completion.receipt();
    fixture.notify(receipt);
    fixture.cleanup_step().unwrap();
    assert!(path.is_file());
    assert_eq!(fixture.server.engine.operations().awaiting_application, 1);
    let AppliedWrite { private: file, outcome, delivered } =
        fixture.server.engine.apply_write(completion).unwrap();
    assert!(!delivered);
    assert_eq!(outcome.written_bytes(), 4);
    assert_eq!(outcome.failure(), None);
    assert_eq!(&fs::read(&path).unwrap()[48..], b"body");
    let progress = fixture.server.engine.upload(replacement).unwrap();
    assert_eq!(progress.written_bytes(), 0);
    fixture.assert_charges(52, 52);
    assert!(!fixture.server.engine.finished(receipt).unwrap());
    drop(file);
    fixture.cleanup_step().unwrap();
    assert!(!path.exists());
    fixture.assert_charges(52, 0);
    assert_eq!(fixture.server.engine.operations().available, 8);
    fixture.server.engine.cancel_upload(replacement).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_owned_setup_and_unlink_retain_descriptors_and_charges_until_application() {
    let mut fixture = Fixture::new(4096);
    let upload = fixture.server.engine.begin_upload(key(), 8).unwrap();
    let entry = fixture.server.engine.upload(upload).unwrap().entry();
    let setup_job = fixture.server.engine.prepare_setup(upload).unwrap();
    let setup_job = issue_job(&mut fixture.server.engine, setup_job);

    let _fault = faults::install(Faults {
        initial_envelope_prefix_bytes: Some(7),
        ..Faults::default()
    });
    let setup_completion = fixture.execute_setup(setup_job);
    let path = fixture.private_path(entry);
    assert_eq!(fs::metadata(&path).unwrap().len(), 7);

    fixture.server.engine.cancel_upload(upload).unwrap();
    let replacement = fixture.server.engine.begin_upload(Key::Probe, 4).unwrap();
    assert_eq!(replacement.slot(), upload.slot());
    fixture.cleanup_step().unwrap();
    assert!(path.exists());

    fixture.notify(setup_completion.receipt());
    assert_eq!(fixture.server.engine.operations().awaiting_application, 1);

    let setup = fixture.server.engine.apply_setup(setup_completion).unwrap();
    assert!(!setup.succeeded && !setup.delivered);
    let file = setup.private.unwrap();
    let held = file.file().metadata().unwrap();
    let named = fs::metadata(&path).unwrap();
    assert_eq!((held.dev(), held.ino()), (named.dev(), named.ino()));
    assert_eq!(held.len(), 7);
    drop(file);

    let unlink_job = fixture.server.engine.prepare_cleanup(entry).unwrap();
    let unlink_job = issue_job(&mut fixture.server.engine, unlink_job);
    let unlink_completion =
        unlink_job.cleanup(|entry| fixture.server.storage.remove_private(entry).is_ok());
    assert!(!path.exists());
    fixture.assert_charges(52, 56);

    fixture.notify(unlink_completion.receipt());
    fixture.assert_charges(52, 56);
    let removed = fixture
        .server
        .engine
        .apply_cleanup(unlink_completion)
        .unwrap();
    assert!(removed);
    fixture.assert_charges(52, 0);

    fixture.server.engine.cancel_upload(replacement).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.put(b"healthy");
}

#[test]
#[ignore = "controlled unlink results and real idle polls: cargo xtask native"]
fn native_idle_cleanup_visits_the_seventeenth_slot_before_starting_the_retry_delay() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        Config {
            entries_max: 17,
            ..fixture.server.engine.config()
        },
        Limits { operations_max: 16, buffers_max: 1 },
    )
    .unwrap();
    fixture.server.fixed_now_ms = Some(0);
    for _ in 0..17 {
        let (mut connection, _peer) = connected_pair();
        fixture.begin_upload(&mut connection, 1, b"").unwrap();
        fixture.close_connection(&mut connection).unwrap();
    }
    fixture.assert_charges(0, 17 * 49);

    // The driver applies the first 16 unlinks before poll and queues the last one after it.
    let sample = poll_resuming(&mut fixture, Some(20));
    assert_eq!(sample.timeout.tv_nsec, 0);
    fixture.assert_charges(0, 49);
    assert_eq!(fixture.server.engine.operations().queued, 1);
    let last = fixture.directory.0.join(".upload-16-1");
    assert!(last.is_file());

    // Fail that last unlink. The 100 ms delay runs from sweep completion, not the first chunk.
    let fault = faults::install(Faults {
        should_fail_private_unlink: true,
        ..Faults::default()
    });
    fixture.server.fixed_now_ms = Some(119);
    assert_eq!(
        poll_once(&mut fixture).timeout.tv_nsec,
        POLL_IDLE_TIMEOUT_NS
    );
    assert_eq!(fixture.server.io_failure_count, 1);
    assert!(last.is_file());
    fixture.assert_charges(0, 49);
    fixture.assert_credits(16, 1);
    drop(fault);

    fixture.server.fixed_now_ms = Some(120);
    assert_eq!(poll_once(&mut fixture).timeout.tv_nsec, 0);
    fixture
        .server
        .progress_jobs(&mut fixture.connections)
        .unwrap();
    assert!(!last.try_exists().unwrap());
    assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 1);
    fixture.assert_charges(0, 0);
    fixture.assert_credits(16, 1);
}

#[test]
#[ignore = "real private files and idle polls: cargo xtask native"]
fn native_idle_cleanup_reaches_the_next_file_despite_repeated_unlink_failure() {
    let mut fixture = Fixture::with_limits(
        4096,
        TestDirectory::new(),
        Limits { operations_max: 1, buffers_max: 1 },
    );
    for body_bytes in [10, 20] {
        let (mut connection, _peer) = connected_pair();
        fixture
            .begin_upload(&mut connection, body_bytes, b"part")
            .unwrap();
        fixture.close_connection(&mut connection).unwrap();
    }
    fixture.assert_charges(0, 58 + 68);
    let first = fixture.directory.0.join(".upload-0-1");
    let second = fixture.directory.0.join(".upload-1-1");
    assert!(second.is_file());

    // Only the first private name refuses unlink. Leave it obstructed across retries.
    let saved = first.with_extension("saved");
    fs::rename(&first, &saved).unwrap();
    fs::create_dir(&first).unwrap();
    fixture.server.fixed_now_ms = Some(0);
    let first_poll = poll_once(&mut fixture);
    assert_eq!(fixture.server.io_failure_count, 1);
    fixture.assert_charges(0, 58 + 68);

    fixture.server.fixed_now_ms = Some(100);
    poll_once(&mut fixture);
    assert_eq!(fixture.server.io_failure_count, 2);
    assert!(first.is_dir());
    assert!(!second.try_exists().unwrap());
    fixture.assert_charges(0, 58);
    assert_eq!(first_poll.timeout.tv_nsec, 0);

    fs::remove_dir(&first).unwrap();
    fs::rename(&saved, &first).unwrap();
    fixture.server.fixed_now_ms = Some(200);
    poll_once(&mut fixture);
    assert!(!first.try_exists().unwrap());
    fixture.assert_charges(0, 0);
    fixture.assert_credits(1, 1);
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_failed_private_unlink_retains_charge_and_blocks_admission_until_retry() {
    let mut fixture = Fixture::new(148);
    let (mut connection, _peer) = connected_pair();
    fixture.begin_upload(&mut connection, 100, b"part").unwrap();
    fixture.close_connection(&mut connection).unwrap();

    {
        let _fault = faults::install(Faults {
            should_fail_private_unlink: true,
            ..Faults::default()
        });
        fixture.cleanup_step().unwrap();
        fixture.assert_charges(0, 148);
        assert_eq!(fixture.server.io_failure_count, 1);
        assert_eq!(fixture.server.last_io_failure, Some("Io"));
        assert_eq!(fs::read_dir(&fixture.directory.0).unwrap().count(), 2);

        let (mut rejected, _peer) = connected_pair();
        fixture.begin_upload(&mut rejected, 1, b"x").unwrap();
        assert!(rejected.buffer.starts_with(b"HTTP/1.1 507 "));
        fixture.assert_charges(0, 148);
        fixture.close_connection(&mut rejected).unwrap();
    }

    fixture.cleanup_and_retry_first_put();
}

#[test]
#[ignore = "real resources across response transitions: cargo xtask native"]
fn native_response_changes_preserve_nonzero_upload_verification_and_stream_progress() {
    fn assert_response_progress(
        server: &Server,
        connection: &mut Connection,
        message: response::Message<'_>,
        transferred_bytes: u64,
        descriptor: Option<&DescriptorObservation>,
    ) {
        let before = server.connection_view(0, connection).unwrap();
        assert_eq!(before.transferred_bytes, transferred_bytes);
        for _ in 0..2 {
            let request = connection.request.as_mut().unwrap();
            request.respond(&mut connection.buffer, message).unwrap();
            let view = server.connection_view(0, connection).unwrap();
            assert_eq!(view.upload, before.upload);
            assert_eq!(view.reader, before.reader);
            assert_eq!(view.transferred_bytes, transferred_bytes);
            if let Some(descriptor) = descriptor {
                descriptor.assert_open();
            }
        }
        assert_failed_encoding_retains_owner(server, connection, message);
    }

    let mut fixture = Fixture::new(1024 * 1024);
    let (mut connection, _peer) = connected_pair();
    fixture.begin_upload(&mut connection, 8, b"abc").unwrap();
    assert_response_progress(
        &fixture.server,
        &mut connection,
        response::INVALID_BODY,
        3,
        None,
    );
    fixture.close_connection(&mut connection).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 0);

    let body = vec![b'x'; TRANSFER_BYTES + 7];
    fixture.put_with_prefix(&body, 1);
    for streaming in [false, true] {
        let (mut connection, _peer) = connected_pair();
        fixture.begin_read(&mut connection);
        fixture
            .step_connection(&mut connection, PollFlags::empty())
            .unwrap();
        if streaming {
            for events in [PollFlags::empty(), PollFlags::OUT, PollFlags::OUT] {
                fixture.step_connection(&mut connection, events).unwrap();
            }
        }
        let file = match &connection.request.as_ref().unwrap().phase {
            Phase::Verify(read) if !streaming => read.file().unwrap(),
            Phase::Send(download) if streaming => download.read.file().unwrap(),
            _ => panic!("expected the production read owner"),
        };
        let descriptor = DescriptorObservation::new(file, &fixture.visible_path());
        assert_response_progress(
            &fixture.server,
            &mut connection,
            response::READ_FAILED,
            65536,
            Some(&descriptor),
        );
        descriptor.assert_open();
        fixture.close_connection(&mut connection).unwrap();
        descriptor.assert_closed();
        assert_eq!(fixture.server.engine.readers().count(), 0);
    }
}

fn assert_failed_encoding_retains_owner(
    server: &Server,
    connection: &mut Connection,
    message: response::Message<'_>,
) {
    let before = server.connection_view(0, connection).unwrap();
    let request = connection.request.as_mut().unwrap();
    assert_eq!(
        request.respond(&mut [0; 1], message),
        Err(Error::ResponseTooLarge)
    );
    let after = server.connection_view(0, connection).unwrap();
    assert_eq!(after.upload, before.upload);
    assert_eq!(after.reader, before.reader);
    assert_eq!(after.transferred_bytes, before.transferred_bytes);
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_error_responses_retain_reader_ownership_through_replacement_and_close() {
    #[derive(Debug)]
    enum Damage {
        Missing,
        EnvelopeIo,
        Envelope,
        LengthOverflow,
        Metadata,
        Body,
    }

    for (damage, expected_body) in [
        (Damage::Missing, b"read failed\n".as_slice()),
        (Damage::EnvelopeIo, b"read failed\n"),
        (Damage::Envelope, b"corrupt object\n"),
        (Damage::LengthOverflow, b"corrupt object\n"),
        (Damage::Metadata, b"corrupt metadata\n"),
        (Damage::Body, b"checksum mismatch\n"),
    ] {
        let mut fixture = Fixture::new(4096);
        let old = fixture.put(b"old");
        let path = fixture.visible_path();
        let mut bytes = fs::read(&path).unwrap();
        match damage {
            Damage::Missing => fs::remove_file(&path).unwrap(),
            Damage::EnvelopeIo => {}
            Damage::Envelope => bytes = b"broken".to_vec(),
            Damage::LengthOverflow => bytes[8..16].copy_from_slice(&u64::MAX.to_le_bytes()),
            Damage::Metadata => bytes[16] ^= 1,
            Damage::Body => bytes[48..].copy_from_slice(b"bad"),
        }
        if !matches!(damage, Damage::Missing | Damage::EnvelopeIo) {
            fs::write(&path, bytes).unwrap();
        }

        let original = match damage {
            Damage::Missing => None,
            _ => Some((fs::metadata(&path).unwrap(), fs::read(&path).unwrap())),
        };
        let (mut connection, _peer) = connected_pair();
        let fault = faults::install(Faults {
            should_fail_envelope_read: matches!(damage, Damage::EnvelopeIo),
            ..Faults::default()
        });
        fixture.begin_read(&mut connection);
        drop(fault);
        if matches!(connection.request.as_ref().unwrap().phase, Phase::Verify(_)) {
            fixture
                .step_connection(&mut connection, PollFlags::empty())
                .unwrap();
        }
        assert!(
            connection.buffer.starts_with(b"HTTP/1.1 500 "),
            "{damage:?}"
        );
        let head_bytes = protocol::complete_head_bytes(&connection.buffer).unwrap();
        assert_eq!(
            &connection.buffer[head_bytes..head_bytes + expected_body.len()],
            expected_body,
            "{damage:?}"
        );
        let view = fixture.server.connection_view(0, &connection).unwrap();
        assert_eq!(view.phase, ConnectionPhase::Response);
        assert!(view.reader.is_some());
        assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);

        assert_failed_encoding_retains_owner(
            &fixture.server,
            &mut connection,
            response::READ_FAILED,
        );

        fixture.put(b"newer");
        let Phase::Response(response) = &connection.request.as_ref().unwrap().phase else {
            panic!("the error response must still own the old reader");
        };
        match (&damage, &response.retained) {
            (Damage::Missing, Owner::Read(read)) => assert!(read.file().is_none()),
            (_, Owner::Read(read)) => {
                let (metadata, bytes) = original.as_ref().unwrap();
                let file = read.file().unwrap();
                let held = file.metadata().unwrap();
                assert_eq!((held.dev(), held.ino()), (metadata.dev(), metadata.ino()));
                assert_ne!(held.ino(), fs::metadata(&path).unwrap().ino());
                let mut observed = vec![0; bytes.len()];
                file.read_exact_at(&mut observed, 0).unwrap();
                assert_eq!(&observed, bytes);
            }
            _ => panic!("the response lost its descriptor or pin: {damage:?}"),
        }
        fixture.assert_charges(0, 104);
        assert_eq!(
            fixture.server.engine.entry(old).unwrap().state(),
            EntryState::Retired
        );
        fixture.close_connection(&mut connection).unwrap();
        assert!(fixture.server.engine.entry(old).is_none());
        fixture.assert_charges(0, 53);
        assert_eq!(fs::read(path).unwrap()[48..], *b"newer");
    }
}
