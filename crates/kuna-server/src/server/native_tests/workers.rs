//! Pause disk workers while the production poll loop continues to serve HTTP clients. This lets
//! tests compare the files and descriptors on the host with the state the server reports before
//! and after it applies a result.

mod admission;
mod operator;
mod replacement;
mod upload;

use std::{
    sync::{
        Condvar, Mutex, OnceLock,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use kuna_engine::{
    OperationId,
    inspection::{OperationKind, OperationView},
};

use super::*;
use crate::executor::Controls;

const WAIT: Duration = Duration::from_secs(5);

#[derive(Default)]
struct Gate {
    entered: std::sync::atomic::AtomicBool,
    released: Mutex<bool>,
    wake: Condvar,
}

impl Gate {
    fn hold(&self) {
        self.hold_for(WAIT);
    }

    fn hold_for(&self, timeout: Duration) {
        self.entered.store(true, Ordering::Release);
        let released = self.released.lock().unwrap();
        let (released, _) = self
            .wake
            .wait_timeout_while(released, timeout, |released| !*released)
            .unwrap();
        assert!(*released, "test must release held native I/O");
    }

    fn release(&self) {
        *self.released.lock().unwrap() = true;
        self.wake.notify_all();
    }

    fn entered(&self) -> bool {
        self.entered.load(Ordering::Acquire)
    }
}

/// Releases the gate on drop so an assertion failure does not leave a worker held during join.
struct Release(Arc<Gate>);

impl Drop for Release {
    fn drop(&mut self) {
        self.0.release();
    }
}

/// Latch one matching offer before enqueue. Both worker phases compare the same incarnation,
/// even if another job of the same kind starts while the target is held.
#[derive(Default)]
struct OperationTarget {
    id: Arc<OnceLock<OperationId>>,
}

impl OperationTarget {
    fn select(
        &self,
        poller: &mut PollFixture,
        matches: impl Fn(OperationView, Key) -> bool + Send + 'static,
    ) {
        let target = Arc::clone(&self.id);
        poller.fixture.server.executor.observe_offer = Some(Box::new(move |engine, id| {
            if target.get().is_some() {
                return;
            }
            let op = engine
                .operations()
                .operations
                .into_iter()
                .flatten()
                .find(|op| op.operation == id)
                .expect("offered job must be prepared");
            if matches(op, engine.entry(op.entry).unwrap().value().key()) {
                target.set(id).unwrap();
            }
        }));
    }

    fn select_key(&self, poller: &mut PollFixture, kind: OperationKind, key: Key) {
        self.select(poller, move |op, name| op.kind == Some(kind) && name == key);
    }

    fn select_write(&self, poller: &mut PollFixture, upload: UploadId, offset_bytes: u64) {
        self.select(poller, move |op, _| {
            op.kind.is_none() && op.upload == Some(upload) && op.offset_bytes == offset_bytes
        });
    }

    fn on_match(
        &self,
        action: impl Fn(OperationId) + Send + Sync + 'static,
    ) -> Arc<dyn Fn(OperationId) + Send + Sync> {
        let target = Arc::clone(&self.id);
        Arc::new(move |id| {
            if target.get() == Some(&id) {
                action(id);
            }
        })
    }

    fn hold(&self, gate: &Arc<Gate>) -> Arc<dyn Fn(OperationId) + Send + Sync> {
        let gate = Arc::clone(gate);
        self.on_match(move |_| gate.hold())
    }
}

enum Pause {
    BeforeIo,
    BeforeReturn,
}

struct PollFixture {
    fixture: Fixture,
    listener: Listener,
    address: std::net::SocketAddr,
    connections: [Connection; CONNECTION_COUNT],
}

impl PollFixture {
    fn new(controls: Controls) -> Self {
        Self::start(Fixture::new(4096), controls)
    }

    fn start(fixture: Fixture, controls: Controls) -> Self {
        Self::start_settings(fixture, Settings::default(), controls)
    }

    fn start_settings(mut fixture: Fixture, settings: Settings, controls: Controls) -> Self {
        let executor = Executor::start_controlled(
            &fixture.server.engine,
            Arc::clone(&fixture.server.storage),
            settings,
            controls,
        )
        .unwrap();
        fixture.server.executor = executor.into();

        let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let address = listener.local_addr().unwrap();
        Self {
            fixture,
            listener: Listener::Tcp(listener),
            address,
            connections: std::array::from_fn(|_| Connection::new()),
        }
    }

    // Select the operation before offering it. Drop the returned guard to resume the worker.
    fn paused(fixture: Fixture, at: Pause) -> (Self, OperationTarget, Release) {
        let target = OperationTarget::default();
        let gate = Arc::new(Gate::default());
        let mut controls = Controls::default();
        match at {
            Pause::BeforeIo => controls.after_started = Some(target.hold(&gate)),
            Pause::BeforeReturn => controls.after_execute = Some(target.hold(&gate)),
        }
        (Self::start(fixture, controls), target, Release(gate))
    }

    fn turn(&mut self) {
        self.fixture
            .server
            .poll_turn(&self.listener, &mut self.connections)
            .unwrap();
    }

    #[track_caller]
    fn until(&mut self, mut check: impl FnMut(&Self) -> bool) {
        let deadline = Instant::now() + WAIT;
        while !check(self) {
            assert!(
                Instant::now() < deadline,
                "poll-loop history did not make progress"
            );
            self.turn();
        }
    }

    fn active(&self, slot: usize) -> &Request {
        self.connections[slot].request.as_ref().unwrap()
    }

    fn view(&self, slot: usize) -> ConnectionView {
        self.fixture
            .server
            .connection_view(slot, &self.connections[slot])
            .unwrap()
    }

    fn wait_for_phase(&mut self, matches: impl Fn(&Phase) -> bool) -> usize {
        let position = |p: &Self| {
            p.connections
                .iter()
                .position(|c| phase(c).is_some_and(&matches))
        };
        self.until(|p| position(p).is_some());
        position(self).unwrap()
    }

    fn request(&self, method: &str, key: u8, declared: usize, body: &[u8]) -> TcpStream {
        let mut peer = TcpStream::connect(self.address).unwrap();
        let path = if key == 0 {
            "/_inspect".to_owned()
        } else {
            format!(
                "/rust-ci/v1/{0}/{0}/{0}/{1}",
                key as char,
                (key as char).to_string().repeat(64)
            )
        };
        write!(
            peer,
            "{method} {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {declared}\r\n\r\n"
        )
        .unwrap();
        peer.write_all(body).unwrap();
        peer.set_nonblocking(true).unwrap();
        peer
    }

    fn response(&mut self, mut peer: TcpStream) -> Vec<u8> {
        let mut result = Vec::new();
        self.until(|_| {
            loop {
                let mut bytes = [0; 65536];
                match peer.read(&mut bytes) {
                    Ok(0) => return true,
                    Ok(count) => result.extend_from_slice(&bytes[..count]),
                    Err(error) if error.kind() == io::ErrorKind::WouldBlock => return false,
                    Err(error) => panic!("HTTP response failed: {error}"),
                }
            }
        });
        result
    }

    #[track_caller]
    fn assert_get(&mut self, key: u8, expected: &[u8]) {
        let peer = self.request("GET", key, 0, b"");
        assert_download(&self.response(peer), expected);
    }

    fn object_path(&self, key: char) -> PathBuf {
        self.fixture.directory.0.join(key.to_string().repeat(64))
    }

    #[track_caller]
    fn assert_stored(&self, key: char, body: &[u8]) {
        let file = fs::read(self.object_path(key)).unwrap();
        assert_body_bytes("stored PUT", &file[48..], body);
    }

    fn private_files(&self) -> impl Iterator<Item = PathBuf> {
        fs::read_dir(&self.fixture.directory.0)
            .unwrap()
            .filter_map(|entry| {
                let entry = entry.unwrap();
                entry
                    .file_name()
                    .to_str()
                    .unwrap()
                    .starts_with(".upload-")
                    .then(|| entry.path())
            })
    }

    fn settled(&self, stored_bytes: u64) -> Result<(), &'static str> {
        let server = &self.fixture.server;
        let operations = server.engine.operations();
        let core = server.engine.inspect(0);
        let private_count = self.private_files().count();
        if operations.available == 8
            && operations.buffers_available == 8
            && operations.namespace_owners.iter().all(Option::is_none)
            && server.engine.uploads().next().is_none()
            && server.engine.admission_owner().is_none()
            && server.engine.readers().next().is_none()
            && core.reserved_bytes == 0
            && core.stored_bytes == stored_bytes
            && private_count == 0
            && server.pending.iter().all(Option::is_none)
            && !server.has_close_debt()
        {
            Ok(())
        } else {
            Err("temporary owners or physical private files remain")
        }
    }
}

fn phase(connection: &Connection) -> Option<&Phase> {
    Some(&connection.request.as_ref()?.phase)
}

#[track_caller]
fn assert_no_reply(peer: &mut impl io::Read) {
    assert_eq!(
        peer.read(&mut [0]).unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
}

fn wait_for_input(request: &Request) {
    let mut fds = [PollFd::new(&request.socket, PollFlags::IN)];
    assert_eq!(poll(&mut fds, Some(&WAIT.try_into().unwrap())).unwrap(), 1);
}

fn sample_poll(poller: &mut PollFixture, slot: usize, omit_read_interest: bool) -> PollSample {
    poller.fixture.server.poll_probe = Some(PollProbe {
        slot,
        omit_read_interest,
        before_first_wait: None,
        resume_ms: None,
        requested: PollFlags::empty(),
        last: None,
    });
    poller.turn();
    let probe = poller.fixture.server.poll_probe.take().unwrap();
    probe.last.expect("interrupted poll: no readiness sample")
}

impl Drop for PollFixture {
    fn drop(&mut self) {
        // Tests release every gate before here. Joining is an observation, not a cancellation API.
        if !std::thread::panicking() {
            self.fixture.server.drain(&mut self.connections);
        } else {
            for connection in &mut self.connections {
                #[expect(
                    clippy::let_underscore_must_use,
                    reason = "During assertion unwinding, attempt every close without triggering a second panic"
                )]
                let _ = self.fixture.server.close_connection(connection);
            }
            let executor = &mut self.fixture.server.executor;
            executor.stop();
            let deadline = Instant::now() + WAIT;
            while Instant::now() < deadline {
                while matches!(executor.try_next(), Ok(Some(_))) {}
                if !matches!(executor.join_if_drained(), Ok(false)) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(1));
            }
        }
    }
}

#[test]
#[ignore = "real workers and HTTP: cargo xtask native"]
fn native_worker_fenced_get_serves_open_and_half_closed_clients_and_retires_waiters() {
    enum Waiter {
        Open,
        WriteClosed,
        Dropped,
        Expired,
    }
    for state in [Waiter::Open, Waiter::WriteClosed, Waiter::Dropped, Waiter::Expired] {
        let mut fixture = Fixture::new(4096);
        fixture.put(b"old");
        let (mut poller, target, gate) = PollFixture::paused(fixture, Pause::BeforeIo);
        target.select_key(&mut poller, OperationKind::ReadOpen, key());
        let first = poller.request("GET", b'a', 0, b"");
        poller.until(|_| gate.0.entered());
        let waiting = poller.request("GET", b'a', 0, b"");
        let slot = poller.wait_for_phase(|phase| matches!(phase, Phase::OpeningRead(_)));
        assert_eq!(poller.fixture.server.engine.operations().available, 7);
        assert_eq!(poller.fixture.server.engine.readers().count(), 1);
        assert_eq!(poller.fixture.server.engine.inspect(0).stored_bytes, 51);
        let request = poller.connections[slot].request.as_mut().unwrap();
        let deadline = request.deadline_ms;
        let surviving = match state {
            Waiter::Open => Some(waiting),
            Waiter::WriteClosed => {
                waiting.shutdown(Shutdown::Write).unwrap();
                wait_for_input(request);
                assert_eq!(request.socket.peek(&mut [0; 1]).unwrap(), 0);
                Some(waiting)
            }
            Waiter::Dropped => {
                drop(waiting);
                None
            }
            Waiter::Expired => {
                request.deadline_ms = 0;
                assert!(poller.response(waiting).is_empty());
                assert!(poller.connections[slot].request.is_none());
                None
            }
        };

        let unrelated = poller.request("GET", b'b', 0, b"");
        assert!(poller.response(unrelated).starts_with(b"HTTP/1.1 404 "));
        assert_eq!(poller.fixture.server.engine.operations().available, 7);
        assert_eq!(poller.fixture.server.engine.readers().count(), 1);
        if surviving.is_some() {
            assert_eq!(poller.active(slot).deadline_ms, deadline);
        }
        drop(gate);

        assert_download(&poller.response(first), b"old");
        if let Some(peer) = surviving {
            assert_download(&poller.response(peer), b"old");
        }
        poller.until(|poller| {
            poller.connections.iter().all(|c| c.request.is_none()) && poller.settled(51).is_ok()
        });
        poller.assert_stored('a', b"old");
    }
}

fn held_partial_put() -> (PollFixture, TcpStream, Release) {
    let (mut poller, target, release) = PollFixture::paused(Fixture::new(4096), Pause::BeforeIo);
    target.select_key(&mut poller, OperationKind::Setup, key());
    let peer = poller.request("PUT", b'a', 100, b"part");
    poller.until(|_| release.0.entered());
    (poller, peer, release)
}

#[test]
#[ignore = "real workers and HTTP: cargo xtask native"]
fn native_worker_held_setup_allows_other_http_then_disconnect_settles_without_traffic() {
    let (mut poller, a, release) = held_partial_put();
    assert_eq!(poller.fixture.server.engine.inspect(0).reserved_bytes, 148);
    assert_eq!(poller.fixture.server.engine.operations().available, 7);

    let b = poller.request("PUT", b'b', 7, b"healthy");
    assert!(poller.response(b).starts_with(b"HTTP/1.1 201 "));
    poller.assert_get(b'b', b"healthy");
    assert!(!*release.0.released.lock().unwrap());

    drop(a);
    poller.until(|poller| poller.fixture.server.engine.uploads().next().is_none());
    assert_eq!(poller.fixture.server.engine.inspect(0).stored_bytes, 203);
    assert_eq!(poller.fixture.server.engine.operations().available, 7);
    drop(release);

    // No more HTTP requests. Actual poll-loop maintenance must close and unlink A's file.
    poller.until(|poller| poller.settled(55).is_ok());
    assert_eq!(poller.fixture.server.io_failure_count, 0);
    poller.assert_stored('b', b"healthy");
    let a = poller.request("PUT", b'a', 6, b"suffix");
    assert!(poller.response(a).starts_with(b"HTTP/1.1 201 "));
    poller.assert_get(b'a', b"suffix");
    poller.until(|poller| poller.settled(109).is_ok());
}

#[test]
#[ignore = "real workers and reused HTTP ownership: cargo xtask native"]
fn native_worker_late_setup_cannot_deliver_into_a_reused_connection_and_upload_slot() {
    let (mut poller, mut a, release) = held_partial_put();
    let slot = poller
        .connections
        .iter()
        .position(|connection| connection.request.is_some())
        .unwrap();
    poller.fixture.server.started -= Duration::from_millis(1500);
    a.write_all(b"obsolete").unwrap();
    poller.until(|p| p.active(slot).suffix.len() >= 8);
    let old = poller.view(slot).upload.unwrap();
    drop(a);
    poller.until(|poller| poller.connections[slot].request.is_none());

    let mut c = poller.request("PUT", b'c', 20, b"fresh");
    poller.until(|poller| {
        matches!(phase(&poller.connections[slot]),
            Some(Phase::Upload(upload)) if upload.progress.written_bytes == 5)
    });
    let Phase::Upload(upload) = &poller.active(slot).phase else {
        panic!("replacement request must own its private file")
    };
    let replacement = upload.progress.id;
    assert_eq!(old.slot(), replacement.slot());
    assert_ne!(old.generation(), replacement.generation());
    let private = poller.fixture.private_path(upload.progress.entry);
    let descriptor = DescriptorObservation::new(upload.file.file(), &private);
    drop(release);
    poller.until(|poller| {
        poller.fixture.server.engine.operations().available == 8
            && poller.fixture.server.engine.inspect(0).stored_bytes == 0
    });

    // No client traffic follows release until the obsolete completion has fully settled.
    descriptor.assert_open();
    let view = poller.view(slot);
    assert_eq!(view.upload, Some(replacement));
    assert_eq!(view.transferred_bytes, 5);
    let engine = &poller.fixture.server.engine;
    assert_eq!(engine.upload(replacement).unwrap().written_bytes(), 5);
    assert_eq!(engine.inspect(0).reserved_bytes, 68);
    assert_eq!(&fs::read(&private).unwrap()[48..], b"fresh");
    assert_eq!(
        fs::read_dir(&poller.fixture.directory.0).unwrap().count(),
        2
    );
    c.write_all(b"0123456789abcde").unwrap();
    assert!(poller.response(c).starts_with(b"HTTP/1.1 201 "));
    poller.assert_get(b'c', b"fresh0123456789abcde");
    poller.until(|poller| poller.settled(68).is_ok());
}

#[test]
#[ignore = "real worker publication and reused HTTP slot: cargo xtask native"]
fn native_worker_late_publication_settles_without_responding_to_the_reused_slot() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let (mut poller, target, gate) = PollFixture::paused(fixture, Pause::BeforeReturn);
    let reader = poller.fixture.open_read();
    let (upload, file) = poller.fixture.written_upload(b"abcdefgh");
    let original = file.file().metadata().unwrap();
    let entry = poller.fixture.server.engine.upload(upload).unwrap().entry();
    let private = poller.fixture.private_path(entry);
    let descriptor = DescriptorObservation::new(file.file(), &private);
    let visible = poller.object_path('a');
    target.select(&mut poller, move |op, _| {
        op.kind == Some(OperationKind::Publish) && op.upload == Some(upload)
    });
    let (mut connection, mut peer) = connected_pair();
    let request = connection.request.as_mut().unwrap();
    request.phase = Phase::Upload(Upload {
        progress: UploadProgress {
            id: upload,
            entry,
            body_bytes: 8,
            written_bytes: 8,
            buffered_bytes: 0,
        },
        file,
    });
    poller.fixture.server.publish_upload(request).unwrap();
    poller.connections[0] = connection;
    poller.until(|_| gate.0.entered());

    // The worker renamed and closed the file, but no result has reached the driver yet.
    descriptor.assert_closed();
    assert_same_file(&original, &visible);
    assert!(!private.try_exists().unwrap());
    let bytes = fs::read(&visible).unwrap();
    assert_eq!(&bytes[..48], &COMPLETE_ENVELOPE);
    assert_eq!(&bytes[48..], b"abcdefgh");
    poller.fixture.assert_charges(56, 51);
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(old));
    let view = poller.view(0);
    assert_eq!(view.phase, ConnectionPhase::Upload);
    assert_eq!(
        (view.upload, view.reader, view.transferred_bytes),
        (None, None, 8)
    );
    peer.set_nonblocking(true).unwrap();
    assert_no_reply(&mut peer);

    drop(peer);
    poller
        .fixture
        .server
        .close_connection(&mut poller.connections[0])
        .unwrap();
    let replacement = poller.request("GET", b'a', 0, b"");
    poller.until(|p| matches!(phase(&p.connections[0]), Some(Phase::OpeningRead(_))));

    // Only the reused slot's key is fenced. Another key can publish, read and evict.
    let owner = kuna_engine::inspection::NamespaceOwner::Publication(*target.id.get().unwrap());
    namespace::progress_other_key(&mut poller.fixture, owner);
    poller.fixture.assert_charges(56, 51);
    drop(gate);
    assert_download(&poller.response(replacement), b"abcdefgh");

    let mut previous = [0; 3];
    reader
        .file()
        .unwrap()
        .read_exact_at(&mut previous, 48)
        .unwrap();
    assert_eq!(&previous, b"old");
    poller.fixture.assert_charges(0, 107);
    poller.fixture.finish_read(reader);
    poller.until(|p| p.settled(56).is_ok());
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(entry));
}

fn partial_write_faults() -> Arc<Mutex<Faults>> {
    Arc::new(Mutex::new(Faults {
        private_write_bytes_before_failure: Some(3),
        should_fail_private_unlink: true,
        ..Faults::default()
    }))
}

#[test]
#[ignore = "real workers and filesystem: cargo xtask native"]
fn native_worker_partial_failure_passive_unlink_retry_and_negative_cleanup_control() {
    let injected = partial_write_faults();
    let mut poller = PollFixture::new(Controls {
        faults: Some(Arc::clone(&injected)),
        ..Controls::default()
    });
    poller.fixture.server.fixed_now_ms = Some(0);
    let a = poller.request("PUT", b'a', 8, b"abcdefgh");
    let response = poller.response(a);
    assert!(
        response.is_empty(),
        "failed private writes cannot become successful responses"
    );
    assert_eq!(poller.fixture.server.io_failure_count, 1);
    assert_eq!(poller.fixture.server.last_io_failure, Some("Io"));
    poller.until(|p| p.fixture.server.pending.iter().all(Option::is_none));
    poller.fixture.server.fixed_now_ms = Some(100);
    poller.until(|poller| poller.fixture.server.io_failure_count == 2);
    let private = poller.private_files().next().unwrap();
    assert_eq!(&fs::read(&private).unwrap()[48..], b"abc");
    assert_eq!(poller.fixture.server.engine.inspect(0).stored_bytes, 56);

    // Suppress the necessary maintenance after already accepted cleanup has settled. A checker
    // that trusts only returned credits would incorrectly accept this history.
    poller.until(|poller| poller.fixture.server.pending.iter().all(Option::is_none));
    let server = &mut poller.fixture.server;
    server.cleanup_cursor = server.engine.config().entries_max;
    server.cleanup_next_ms = u64::MAX;
    *injected.lock().unwrap() = Faults::default();
    for _ in 0..3 {
        poller.turn();
    }
    assert!(poller.settled(0).is_err());
    assert!(private.exists());
    let b = poller.request("PUT", b'b', 7, b"healthy");
    assert!(poller.response(b).starts_with(b"HTTP/1.1 201 "));
    assert!(
        private.exists(),
        "unrelated HTTP must not be the cleanup scheduler"
    );

    poller.fixture.server.cleanup_next_ms = 0;
    poller.until(|poller| poller.settled(55).is_ok());
    assert!(!private.exists());
    poller.assert_get(b'b', b"healthy");
    assert_eq!(poller.fixture.server.io_failure_count, 2);
}

#[test]
#[ignore = "real workers and HTTP: cargo xtask native"]
fn native_worker_checksum_failure_counts_once_even_after_disconnect_or_replacement() {
    #[derive(Debug)]
    enum Waiter {
        Connected,
        Gone,
        GoneAndValueReplaced,
    }

    for waiter in [Waiter::Connected, Waiter::Gone, Waiter::GoneAndValueReplaced] {
        let mut fixture = Fixture::new(4096);
        let old = fixture.put(b"old");
        fs::OpenOptions::new()
            .write(true)
            .open(fixture.visible_path())
            .unwrap()
            .write_all_at(b"bad", 48)
            .unwrap();
        let (mut poller, target, gate) = PollFixture::paused(fixture, Pause::BeforeReturn);
        let operator = operator::enable(&mut poller);
        target.select_key(&mut poller, OperationKind::Verify, key());
        let mut peer = poller.request("GET", b'a', 0, b"");
        poller.until(|_| gate.0.entered());
        assert_eq!(
            poller.active(0).pending_operation(),
            target.id.get().copied()
        );
        assert_no_reply(&mut peer);

        if !matches!(waiter, Waiter::Connected) {
            poller
                .fixture
                .server
                .close_connection(&mut poller.connections[0])
                .unwrap();
            assert!(poller.connections[0].request.is_none());
        }
        let replacement = if matches!(waiter, Waiter::GoneAndValueReplaced) {
            let put = poller.request("PUT", b'a', 3, b"new");
            assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
            let new = poller.fixture.server.engine.lookup(key()).unwrap();
            assert_ne!(old, new);
            poller.fixture.assert_charges(0, 102);
            Some(new)
        } else {
            assert_eq!(poller.fixture.server.engine.lookup(key()), Some(old));
            poller.fixture.assert_charges(0, 51);
            None
        };
        let server = &poller.fixture.server;
        assert_eq!(server.engine.entry(old).unwrap().reader_count(), 1);
        poller.fixture.assert_credits(7, 7);
        let before = operator::capture(&mut poller, &operator);
        assert_eq!(before["io_failure_count"], 0);
        assert_eq!(before["last_io_failure"], serde_json::Value::Null);
        drop(gate);

        poller.until(|p| p.fixture.server.engine.operations().buffers_available == 8);
        let server = &poller.fixture.server;
        assert_eq!(server.engine.lookup(key()), replacement, "{waiter:?}");
        assert_eq!(
            (server.io_failure_count, server.last_io_failure),
            (1, Some("ChecksumMismatch")),
            "{waiter:?}"
        );
        let reply = poller.response(peer);
        if matches!(waiter, Waiter::Connected) {
            assert!(reply.starts_with(b"HTTP/1.1 500 "));
            assert!(reply.ends_with(b"checksum mismatch\n"));
        } else {
            assert!(reply.is_empty());
        }
        if replacement.is_some() {
            poller.assert_get(b'a', b"new");
            poller.until(|p| p.settled(51).is_ok());
        } else {
            poller.until(|p| p.settled(0).is_ok());
            assert!(!poller.object_path('a').try_exists().unwrap());
        }
        let after = operator::capture(&mut poller, &operator);
        assert_eq!(after["readiness"], "ready");
        assert_eq!(after["io_failure_count"], 1);
        assert_eq!(after["last_io_failure"], "ChecksumMismatch");
    }
}

#[test]
#[ignore = "real workers and HTTP: cargo xtask native"]
fn native_worker_envelope_io_failure_allows_fresh_read_of_unchanged_value() {
    let mut fixture = Fixture::new(4096);
    let entry = fixture.put(b"old");
    let path = fixture.directory.0.join("a".repeat(64));
    let before = fs::read(&path).unwrap();
    let metadata = fs::metadata(&path).unwrap();
    let injected = Arc::new(Mutex::new(Faults {
        should_fail_envelope_read: true,
        ..Faults::default()
    }));
    let mut poller = PollFixture::start(
        fixture,
        Controls {
            faults: Some(Arc::clone(&injected)),
            ..Controls::default()
        },
    );

    let peer = poller.request("GET", b'a', 0, b"");
    assert_eq!(
        poller.response(peer),
        b"HTTP/1.1 500 Result\r\nContent-Length: 12\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\nread failed\n"
    );
    poller.until(|poller| poller.settled(51).is_ok());
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(entry));
    assert_eq!(fs::read(&path).unwrap(), before);
    assert_eq!(poller.fixture.server.io_failure_count, 1);

    // Cancel a second open before the next driver turn can apply its failure.
    let (mut connection, peer) = connected_pair();
    peer.set_nonblocking(true).unwrap();
    let server = &mut poller.fixture.server;
    server
        .begin_read(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
        )
        .unwrap();
    assert!(matches!(phase(&connection), Some(Phase::Pending { .. })));
    server.close_connection(&mut connection).unwrap();
    assert!(poller.response(peer).is_empty());
    poller.until(|p| p.settled(51).is_ok());
    assert_eq!(poller.fixture.server.io_failure_count, 2);
    assert_eq!(poller.fixture.server.last_io_failure, Some("Io"));

    *injected.lock().unwrap() = Faults::default();
    poller.assert_get(b'a', b"old");
    poller.until(|poller| poller.settled(51).is_ok());
    assert_eq!(poller.fixture.server.engine.lookup(key()), Some(entry));
    assert_eq!(fs::read(&path).unwrap(), before);
    let after = fs::metadata(&path).unwrap();
    assert_eq!((after.dev(), after.ino()), (metadata.dev(), metadata.ino()));
}

#[test]
#[ignore = "real workers and descriptor closure: cargo xtask native"]
fn native_worker_close_holds_pin_and_credit_before_and_after_physical_closure() {
    let before = Arc::new(Gate::default());
    let after = Arc::new(Gate::default());
    let target = OperationTarget::default();
    let mut poller = PollFixture::new(Controls {
        after_started: Some(target.hold(&before)),
        after_execute: Some(target.hold(&after)),
        ..Controls::default()
    });
    let _release_before = Release(Arc::clone(&before));
    let _release_after = Release(Arc::clone(&after));
    let a = poller.request("PUT", b'a', 3, b"old");
    assert!(poller.response(a).starts_with(b"HTTP/1.1 201 "));
    let a = poller.request("GET", b'a', 0, b"");
    let slot = poller.wait_for_phase(|phase| matches!(phase, Phase::Send(_)));
    let Phase::Send(download) = &poller.active(slot).phase else {
        unreachable!()
    };
    let read = &download.read;
    let descriptor = DescriptorObservation::new(read.file().unwrap(), &poller.object_path('a'));
    let reader = read.reader();
    target.select(&mut poller, move |op, _| {
        op.kind == Some(OperationKind::Close) && op.reader == Some(reader)
    });

    // Another close on the same entry must bypass both gates.
    let other = poller.fixture.open_read();
    let other_reader = other.reader();
    poller.fixture.server.retire(Closing::Read(other)).unwrap();
    assert!(
        target.id.get().is_none(),
        "selected the other reader's close"
    );
    assert_download(&poller.response(a), b"old");
    poller.until(|p| before.entered() && p.fixture.server.engine.reader(other_reader).is_none());
    descriptor.assert_open();
    assert_eq!(poller.fixture.server.engine.readers().count(), 1);
    assert_eq!(poller.fixture.server.engine.operations().available, 7);
    let replacement = poller.request("PUT", b'a', 5, b"newer");
    assert!(poller.response(replacement).starts_with(b"HTTP/1.1 201 "));
    assert_eq!(poller.fixture.server.engine.inspect(0).stored_bytes, 104);
    before.release();
    poller.until(|_| after.entered());
    descriptor.assert_closed();
    assert_eq!(poller.fixture.server.engine.readers().count(), 1);
    assert_eq!(poller.fixture.server.engine.operations().available, 7);
    assert_eq!(poller.fixture.server.engine.inspect(0).stored_bytes, 104);
    after.release();
    poller.until(|poller| poller.settled(53).is_ok());
    poller.assert_stored('a', b"newer");
}

#[test]
#[ignore = "real worker drain and store retention: cargo xtask native"]
fn native_worker_drain_waits_for_owned_io_then_settles_closes_and_joins() {
    check_drain(|path| {
        let mut operator = std::os::unix::net::UnixStream::connect(path).unwrap();
        operator
            .set_read_timeout(Some(Duration::from_secs(1)))
            .unwrap();
        operator
            .write_all(b"GET /_inspect HTTP/1.1\r\nHost: localhost\r\n\r\n")
            .unwrap();
        let mut bytes = Vec::new();
        operator.read_to_end(&mut bytes).unwrap();
        assert!(bytes.starts_with(b"HTTP/1.1 200 "));
        let head_bytes = protocol::complete_head_bytes(&bytes).unwrap();
        serde_json::from_slice(&bytes[head_bytes..]).unwrap()
    });
}

fn check_drain(inspect: impl FnOnce(&std::path::Path) -> serde_json::Value) {
    let gate = Arc::new(Gate::default());
    let held = Arc::clone(&gate);
    let mut poller = PollFixture::new(Controls {
        // Allow one wait for entry, one for protected inspection and one for helper cleanup.
        after_started: Some(Arc::new(move |_| held.hold_for(3 * WAIT))),
        ..Controls::default()
    });
    let release = Release(Arc::clone(&gate));
    let operator_path = operator::enable(&mut poller);
    let peer = poller.request("PUT", b'a', 100, b"part");
    poller.until(|_| gate.entered());
    drop(peer);

    let path = poller.fixture.directory.0.clone();
    let (done, received) = std::sync::mpsc::sync_channel(1);
    std::thread::scope(|scope| {
        // Release held I/O on assertion failure before the scope joins the drain thread.
        let _release = release;
        scope.spawn(|| {
            poller.fixture.server.drain(&mut poller.connections);
            done.send(()).unwrap();
        });

        assert_eq!(
            received.recv_timeout(Duration::from_millis(30)),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout)
        );
        assert!(matches!(Files::open(&path), Err(files::Error::Io)));

        let view = inspect(&operator_path);
        assert_eq!(view["readiness"], "draining");
        assert_eq!(view["data_admission_open"], false);
        assert_eq!(view["engine"]["available"], 7);

        gate.release();
        received.recv_timeout(WAIT).unwrap();
    });

    assert_eq!(poller.settled(0), Ok(()));
    assert!(poller.fixture.server.executor.join_if_drained().unwrap());
    assert_eq!(fs::read_dir(path).unwrap().count(), 2);
}

fn wait_for_child(
    mut child: std::process::Child,
    mut kill_when: impl FnMut() -> bool,
) -> std::process::ExitStatus {
    let deadline = Instant::now() + WAIT;
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            return status;
        }
        if kill_when() {
            child.kill().unwrap();
            return child.wait().unwrap();
        }
        if Instant::now() >= deadline {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("native child did not reach its expected stop");
        }
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[test]
#[ignore = "release fatal-process policy: cargo xtask native"]
fn native_worker_fatal_policy_ends_process_before_owner_unwind() {
    use std::{
        os::unix::process::ExitStatusExt as _,
        process::{Command, Stdio},
    };

    if let Ok(mode) = std::env::var("KUNA_NATIVE_FATAL_MODE") {
        run_fatal_child(&mode);
        return;
    }

    let directory = TestDirectory::new();
    for mode in ["owner", "worker", "teardown", "stopped", "eviction"] {
        let marker = directory.0.join(mode);
        let store = directory.0.join(format!("{mode}-store"));
        let child = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "server::native_tests::workers::native_worker_fatal_policy_ends_process_before_owner_unwind", "--ignored", "--nocapture"])
            .env("KUNA_NATIVE_FATAL_MODE", mode)
            .env("KUNA_NATIVE_FATAL_MARKER", &marker)
            .env("KUNA_NATIVE_FATAL_STORE", &store)
            .stdout(Stdio::null()).stderr(Stdio::null()).spawn().unwrap();

        let status = wait_for_child(child, || false);

        assert_eq!(
            status.signal(),
            Some(6),
            "{mode} must terminate, not unwind or return success"
        );
        assert_eq!(fs::read(&marker).unwrap(), b"filesystem owner reached");
        assert!(!marker.with_extension("unwound").exists());

        // Process termination retires every filesystem owner. Reclaiming this disposable lock is
        // legal now, unlike an owner-thread unwind while workers survive.
        let reopened = Files::open(&store).unwrap();
        drop(reopened);
    }
}

fn run_fatal_child(mode: &str) {
    let marker = PathBuf::from(std::env::var_os("KUNA_NATIVE_FATAL_MARKER").unwrap());
    struct UnwindMarker(PathBuf);
    impl Drop for UnwindMarker {
        fn drop(&mut self) {
            fs::write(&self.0, b"unwound").unwrap();
        }
    }
    let _unwind = UnwindMarker(marker.with_extension("unwound"));

    let gate = Arc::new(Gate::default());
    let held = Arc::clone(&gate);
    let worker_marker = marker.clone();
    let worker_panic = mode == "worker";

    let target = OperationTarget::default();
    let store = PathBuf::from(std::env::var_os("KUNA_NATIVE_FATAL_STORE").unwrap());
    fs::create_dir(&store).unwrap();
    let directory = TestDirectory::parent_owned(store);
    if mode == "eviction" {
        // Fill the store, then drive a second PUT through selection and physical unlink.
        // Keep the normal panic hook so only an explicit abort passes this case.
        let mut fixture = Fixture::in_directory(51, directory);
        fixture.put(b"old");
        let (mut connection, _peer) = connected_pair();
        fixture
            .queue_upload(&mut connection, Key::Probe, 3, b"new")
            .unwrap();
        fixture
            .server
            .step_connection(&mut connection, PollFlags::empty())
            .unwrap();
        fixture.server.executor.execute_next();
        assert!(!fixture.visible_path().try_exists().unwrap());
        jobs::apply_unrecorded_eviction(&mut fixture.server, &marker);
    }

    let fixture = Fixture::in_directory(4096, directory);
    let controls = if mode == "teardown" {
        Controls::default()
    } else {
        Controls {
            after_execute: Some(target.on_match(move |_| {
                fs::write(&worker_marker, b"filesystem owner reached").unwrap();
                if worker_panic {
                    panic!("injected worker panic after publication");
                }
                held.hold();
            })),
            ..Controls::default()
        }
    };
    let mut poller = PollFixture::start(fixture, controls);

    if mode == "stopped" {
        let server = &mut poller.fixture.server;
        let upload = server.engine.begin_upload(key(), 0).unwrap();
        let entry = server.engine.cancel_upload(upload).unwrap();
        let job = server.engine.prepare_cleanup(entry).unwrap();
        server.executor.stop();
        fs::write(&marker, b"filesystem owner reached").unwrap();
        server.enqueue(DiskJob::Cleanup(job), Continuation::Cleanup);
        std::process::exit(19);
    }
    if mode == "teardown" {
        let engine = &mut poller.fixture.server.engine;
        let upload = engine.begin_upload(key(), 0).unwrap();
        let entry = engine.upload(upload).unwrap().entry();
        engine.cancel_upload(upload).unwrap();
        let (mut connection, _peer) = connected_pair();
        connection.request.as_mut().unwrap().phase = Phase::CreatingUpload(UploadProgress {
            id: upload,
            entry,
            body_bytes: 0,
            written_bytes: 0,
            buffered_bytes: 0,
        });
        poller.connections[0] = connection;
        fs::write(&marker, b"filesystem owner reached").unwrap();

        // Normal teardown must surface the stale-owner close error. Do not install the fatal
        // panic hook here: an unrelated assertion panic must not look like the expected abort.
        drop(poller);
        return;
    }

    let kind = if worker_panic {
        OperationKind::Publish
    } else {
        OperationKind::Setup
    };
    target.select_key(&mut poller, kind, key());
    install_fatal_hook();
    let _peer = poller.request("PUT", b'a', 3, b"old");
    if worker_panic {
        loop {
            if poller
                .fixture
                .server
                .poll_turn(&poller.listener, &mut poller.connections)
                .is_err()
            {
                poller.fixture.server.drain(&mut poller.connections);
                panic!("unknown worker outcome must not return to serving");
            }
        }
    }
    poller.until(|_| gate.entered());
    panic!("injected owner invariant with surviving filesystem owner");
}
