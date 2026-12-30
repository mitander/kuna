//! Upload setup under operation pressure and with delayed body input.

mod deferred;
mod progress;

use std::{ops::Range, os::unix::net::UnixStream};

use super::*;
use kuna_engine::inspection::OperationKind;

const CREATED: &[u8] = b"HTTP/1.1 201 Result\r\nContent-Length: 0\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n";

fn unix_request() -> (Request, UnixStream) {
    let (socket, peer) = UnixStream::pair().unwrap();
    socket.set_nonblocking(true).unwrap();
    peer.set_read_timeout(Some(WAIT)).unwrap();
    peer.set_write_timeout(Some(WAIT)).unwrap();
    (Request::new(socket, REQUEST_LIFETIME_MS), peer)
}

// Supply a parsed prefix directly so socket segmentation can't choose the boundary.
// Leave the first poll turn to the caller.
fn begin_unix_upload(
    server: &mut Server,
    connection: &mut Connection,
    key: Key,
    body_bytes: u64,
) -> UnixStream {
    let (mut request, peer) = unix_request();
    assert!(connection.request.is_none());
    server
        .begin_upload(
            &mut request,
            &mut connection.buffer,
            key,
            body_bytes,
            b"abc",
        )
        .unwrap();
    connection.request = Some(request);
    peer
}

fn begin_tcp_upload(poller: &mut PollFixture, body_bytes: u64, prefix: &[u8]) -> TcpStream {
    let (mut connection, peer) = connected_pair();
    peer.set_nonblocking(true).unwrap();
    let request = connection.request.as_mut().unwrap();
    poller
        .fixture
        .server
        .begin_upload(request, &mut connection.buffer, key(), body_bytes, prefix)
        .unwrap();
    poller.connections[0] = connection;
    peer
}

fn concurrent_uploads(disk_bytes_max: u64, uploads_max: usize, entries_max: usize) -> Fixture {
    let mut fixture = Fixture::new(disk_bytes_max);
    let config = Config {
        uploads_max,
        entries_max,
        ..fixture.server.engine.config()
    };
    fixture.server.engine = Engine::new(config, Limits::default()).unwrap();
    fixture
}

fn single_credit_fixture(disk_bytes_max: u64) -> Fixture {
    let mut fixture = Fixture::new(disk_bytes_max);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 1, buffers_max: 1 },
    )
    .unwrap();
    fixture
}

// Count starts, not offers. Hold the two groups regardless of job kind so the tests can
// independently check which jobs actually claimed the credits.
fn hold_starts(
    fixture: Fixture,
    settings: Settings,
    first: Range<usize>,
    second: Range<usize>,
) -> (PollFixture, Arc<AtomicUsize>, Release, Release) {
    let count = Arc::new(AtomicUsize::new(0));
    let started = Arc::clone(&count);
    let first_gate = Arc::new(Gate::default());
    let second_gate = Arc::new(Gate::default());
    let held_first = Arc::clone(&first_gate);
    let held_second = Arc::clone(&second_gate);
    let controls = Controls {
        after_started: Some(Arc::new(move |_| {
            let index = started.fetch_add(1, Ordering::Relaxed);
            if first.contains(&index) {
                held_first.hold();
            } else if second.contains(&index) {
                held_second.hold();
            }
        })),
        ..Controls::default()
    };
    let poller = PollFixture::start_settings(fixture, settings, controls);
    (poller, count, Release(first_gate), Release(second_gate))
}

fn settle_after_cancellation(poller: &mut PollFixture, stored_bytes: u64) {
    // Let issued I/O and closes finish before advancing to the next passive cleanup sweep.
    poller.until(|p| p.fixture.server.engine.operations().available == 8);
    let server = &mut poller.fixture.server;
    server.fixed_now_ms = Some(server.now_ms() + 100);
    poller.until(|p| p.settled(stored_bytes).is_ok());
}

fn assert_created(peer: &mut UnixStream) {
    let mut reply = Vec::new();
    peer.read_to_end(&mut reply).unwrap();
    assert_eq!(reply, CREATED);
}

fn fill_window(poller: &mut PollFixture, slot: usize, peer: &mut UnixStream, bytes: &[u8]) {
    let mut filled = poller.active(slot).suffix.end;

    // Keep individual sends small enough for a local socket between poll turns.
    for chunk in bytes.chunks(4096) {
        peer.write_all(chunk).unwrap();
        filled += chunk.len();
        poller.until(|p| p.active(slot).suffix.end == filled);
    }
}

fn assert_queued_byte(poller: &PollFixture, slot: usize, expected: u8) {
    let request = poller.active(slot);
    let mut next = [0];
    assert_eq!(request.socket.peek(&mut next).unwrap(), 1);
    assert_eq!(next, [expected]);
}

fn assert_backpressure(poller: &mut PollFixture, slot: usize, expected: u8) -> PollSample {
    let sample = sample_poll(poller, slot, false);
    assert!(sample.requested.is_empty(), "{sample:?}");
    assert_queued_byte(poller, slot, expected);
    sample
}

#[test]
#[ignore = "real workers and reused upload slots: cargo xtask native"]
fn native_worker_failed_private_io_counts_after_disconnect_without_advancing_reused_slot() {
    for kind in [Some(OperationKind::Setup), None] {
        let setup = kind == Some(OperationKind::Setup);
        let fault = Faults {
            initial_envelope_prefix_bytes: setup.then_some(7),
            private_write_bytes_before_failure: (!setup).then_some(3),
            ..Faults::default()
        };
        let target = OperationTarget::default();
        let gate = Arc::new(Gate::default());
        let injected = Arc::new(Mutex::new(fault));
        let mut poller = PollFixture::new(Controls {
            after_execute: Some(target.hold(&gate)),
            faults: Some(Arc::clone(&injected)),
            ..Controls::default()
        });
        let release = Release(gate);
        target.select(&mut poller, move |op, name| {
            name == key() && op.kind == kind
        });
        let peer = begin_tcp_upload(&mut poller, 8, b"abcdefgh");
        poller.until(|_| release.0.entered());
        *injected.lock().unwrap() = Faults::default();
        let old = poller.view(0).upload.unwrap();
        let private = poller.private_files().next().unwrap();
        let bytes = fs::read(&private).unwrap();
        if setup {
            assert_eq!(bytes.len(), 7);
        } else {
            assert_eq!(&bytes[48..], b"abc");
        }
        poller
            .fixture
            .server
            .close_connection(&mut poller.connections[0])
            .unwrap();
        assert!(poller.response(peer).is_empty());
        poller.fixture.assert_charges(0, 56);
        poller.fixture.assert_credits(7, if setup { 8 } else { 7 });

        let mut next = poller.request("PUT", b'b', 6, b"fresh");
        poller.until(|p| {
            matches!(phase(&p.connections[0]),
                Some(Phase::Upload(upload)) if upload.progress.written_bytes == 5)
        });
        let replacement = poller.view(0).upload.unwrap();
        assert_eq!(old.slot(), replacement.slot());
        assert_ne!(old.generation(), replacement.generation());
        poller.fixture.assert_charges(54, 56);
        assert_eq!(fs::read(&private).unwrap(), bytes);
        assert_eq!(poller.fixture.server.io_failure_count, 0);
        drop(release);

        poller.until(|p| p.fixture.server.engine.operations().available == 8);
        let server = &poller.fixture.server;
        assert_eq!(
            (server.io_failure_count, server.last_io_failure),
            (1, Some("Io")),
            "{kind:?}"
        );
        let view = poller.view(0);
        assert_eq!(view.upload, Some(replacement));
        assert_eq!(view.transferred_bytes, 5);
        assert_eq!(
            server.engine.upload(replacement).unwrap().written_bytes(),
            5
        );
        assert_no_reply(&mut next);
        next.write_all(b"!").unwrap();
        assert_eq!(poller.response(next), CREATED);
        poller.assert_get(b'b', b"fresh!");
        poller.until(|p| p.settled(54).is_ok());
        assert!(!private.try_exists().unwrap());
        assert_eq!(poller.fixture.server.io_failure_count, 1);
    }
}

#[test]
#[ignore = "real workers and descriptor closure: cargo xtask native"]
fn native_worker_waiting_close_claims_the_setup_credit_before_a_buffered_write() {
    let mut fixture = single_credit_fixture(4096);
    let old = fixture.put(b"old");
    let settings = Settings { workers_max: 1, ..Settings::default() };
    let (mut poller, _, setup, next) = hold_starts(fixture, settings, 0..1, 1..2);
    poller.fixture.server.fixed_now_ms = Some(0);
    let read = poller.fixture.open_read();
    let reader = read.reader();
    let path = poller.object_path('a');
    let descriptor = DescriptorObservation::new(read.file().unwrap(), &path);

    let peer = begin_tcp_upload(&mut poller, 5, b"newer");
    poller.until(|p| setup.0.entered() && p.fixture.server.engine.operations().executing == 1);
    poller.fixture.server.fixed_now_ms = Some(2000);
    let newcomer = poller.request("PUT", b'b', 1, b"y");
    poller.until(|p| matches!(phase(&p.connections[1]), Some(Phase::Admitting(_))));
    poller.fixture.assert_charges(53, 51);
    let server = &mut poller.fixture.server;
    let setup_op = server.engine.operations().operations[0].unwrap();
    assert_eq!(setup_op.kind, Some(OperationKind::Setup));
    server.retire(Closing::Read(read)).unwrap();
    assert!(server.has_close_debt());
    assert_eq!(server.engine.operations().available, 0);
    drop(setup);

    // Once close claims the only credit, the newcomer can reserve but cannot issue setup.
    poller.until(|p| {
        next.0.entered() && matches!(phase(&p.connections[1]), Some(Phase::CreatingUpload(_)))
    });
    let server = &poller.fixture.server;
    let op = server.engine.operations().operations[0].unwrap();
    assert_ne!(op.operation, setup_op.operation);
    assert_eq!(
        (op.kind, op.entry),
        (Some(OperationKind::Close), old),
        "{op:?}"
    );
    assert_eq!(op.reader, Some(reader));
    assert_eq!(server.engine.reader(reader).unwrap().entry(), old);
    descriptor.assert_open();
    poller.fixture.assert_charges(53 + 49, 51);
    assert_eq!(server.engine.operations().available, 0);
    let upload = server.engine.upload(setup_op.upload.unwrap()).unwrap();
    assert_eq!(upload.written_bytes(), 0);
    let progress = upload_progress(&poller.connections[0]).unwrap();
    assert_eq!((progress.buffered_bytes, progress.written_bytes), (5, 0));

    drop(next);
    assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    assert!(poller.response(newcomer).starts_with(b"HTTP/1.1 201 "));
    descriptor.assert_closed();
    assert_eq!(&fs::read(&path).unwrap()[48..], b"newer");
    poller.assert_get(b'a', b"newer");
    poller.until(|p| p.fixture.server.engine.operations().available == 1);
    poller.fixture.assert_charges(0, 53 + 49);
    assert_eq!(poller.fixture.server.engine.readers().count(), 0);
}

#[test]
#[ignore = "real setup, EOF and private write failures: cargo xtask native"]
fn native_stalled_setup_retains_prefix_and_suffix_until_application_or_cancellation() {
    #[derive(Clone, Copy, PartialEq)]
    enum Outcome {
        Complete,
        EarlyEof,
        Deadline,
        PartialWrite,
    }
    for outcome in [Outcome::Complete, Outcome::EarlyEof, Outcome::Deadline, Outcome::PartialWrite]
    {
        let target = OperationTarget::default();
        let gate = Arc::new(Gate::default());
        // Each job gets a fresh allowance. The prefix fits, the five-byte suffix does not.
        let partial = partial_write_faults();
        let mut poller = PollFixture::new(Controls {
            after_started: Some(target.hold(&gate)),
            faults: (outcome == Outcome::PartialWrite).then(|| Arc::clone(&partial)),
            ..Controls::default()
        });
        let _release = Release(Arc::clone(&gate));
        poller.fixture.server.fixed_now_ms = Some(0);
        target.select_key(&mut poller, OperationKind::Setup, key());
        let mut peer = begin_tcp_upload(&mut poller, 8, b"abc");
        poller.until(|_| gate.entered());
        let upload = poller.fixture.server.engine.uploads().next().unwrap();
        let deadline = poller.active(0).deadline_ms;
        let suffix = if outcome == Outcome::EarlyEof {
            &b"defg"[..]
        } else {
            &b"defgh"[..]
        };
        peer.write_all(suffix).unwrap();
        poller.fixture.server.fixed_now_ms = Some(1500);
        poller.until(|p| p.active(0).suffix.len() == suffix.len());
        let request = poller.active(0);
        assert_eq!(request.deadline_ms, deadline);
        assert_eq!(poller.fixture.server.engine.operations().available, 7);
        poller.fixture.assert_charges(56, 0);
        peer.shutdown(Shutdown::Write).unwrap();

        if outcome == Outcome::Deadline {
            poller.fixture.server.fixed_now_ms = Some(10_000);
        }
        if matches!(outcome, Outcome::Deadline | Outcome::EarlyEof) {
            poller.until(|p| p.connections[0].request.is_none());
            poller.fixture.assert_charges(0, 56);
            assert_eq!(poller.fixture.server.engine.operations().available, 7);
        } else {
            poller.turn();
            assert!(poller.connections[0].request.is_some());
        }
        gate.release();
        let reply = poller.response(peer);
        let visible = poller.object_path('a');
        if outcome == Outcome::Complete {
            assert!(reply.starts_with(b"HTTP/1.1 201 "));
            assert_eq!(&fs::read(visible).unwrap()[48..], b"abcdefgh");
            poller.until(|p| p.settled(56).is_ok());
        } else {
            assert!(reply.is_empty());
            if outcome == Outcome::PartialWrite {
                let private = poller.fixture.private_path(upload.entry());
                assert_eq!(&fs::read(private).unwrap()[48..], b"abcdef");
                *partial.lock().unwrap() = Faults::default();
            }
            settle_after_cancellation(&mut poller, 0);
            assert!(!visible.try_exists().unwrap());
        }
    }
}

fn upload_progress(connection: &Connection) -> Option<UploadProgress> {
    match phase(connection)? {
        Phase::Upload(upload) => Some(upload.progress),
        _ => None,
    }
}

fn wait_for_upload_prefix(poller: &mut PollFixture, expected: &[u8]) -> PathBuf {
    poller.until(|p| {
        upload_progress(&p.connections[0])
            .is_some_and(|upload| upload.written_bytes == expected.len() as u64)
    });
    let upload = poller.fixture.server.engine.uploads().next().unwrap();
    let private = poller.fixture.private_path(upload.entry());
    assert_eq!(&fs::read(&private).unwrap()[48..], expected);
    private
}

#[test]
#[ignore = "real workers and HTTP upload deadline: cargo xtask native"]
fn native_upload_progress_does_not_extend_the_request_deadline() {
    let mut poller = PollFixture::new(Controls::default());
    poller.fixture.server.fixed_now_ms = Some(0);
    let mut peer = poller.request("PUT", b'a', 8, b"abc");
    poller.turn();
    assert_eq!(poller.active(0).deadline_ms, 10_000);
    wait_for_upload_prefix(&mut poller, b"abc");

    // Move server time, not the request's deadline. Keep the sender open throughout.
    poller.fixture.server.fixed_now_ms = Some(9000);
    peer.write_all(b"de").unwrap();
    wait_for_upload_prefix(&mut poller, b"abcde");

    poller.fixture.server.fixed_now_ms = Some(10_000);
    poller.turn();
    assert!(poller.connections[0].request.is_none());
    assert!(poller.response(peer).is_empty());
    settle_after_cancellation(&mut poller, 0);
    let miss = poller.request("GET", b'a', 0, b"");
    assert!(poller.response(miss).starts_with(b"HTTP/1.1 404 "));

    let put = poller.request("PUT", b'a', 5, b"fresh");
    assert!(poller.response(put).starts_with(b"HTTP/1.1 201 "));
    poller.assert_get(b'a', b"fresh");
    poller.until(|p| p.settled(53).is_ok());
}

#[test]
#[ignore = "real worker and half-closed HTTP upload: cargo xtask native"]
fn native_worker_pending_write_counts_received_bytes_for_eof_but_only_applied_bytes_for_progress() {
    for declared in [4, 8] {
        let (mut poller, target, gate) =
            PollFixture::paused(Fixture::new(4096), Pause::BeforeReturn);
        let mut peer = poller.request("PUT", b'a', declared, b"abc");
        let private = wait_for_upload_prefix(&mut poller, b"abc");
        let upload = poller.fixture.server.engine.uploads().next().unwrap();

        target.select_write(&mut poller, upload.id(), 3);
        peer.write_all(b"d").unwrap();
        poller.until(|_| gate.0.entered());
        let view = poller.view(0);
        assert_eq!(view.upload, Some(upload.id()));
        assert_eq!(view.transferred_bytes, 3);
        assert_eq!(&fs::read(&private).unwrap()[48..], b"abcd");
        peer.shutdown(Shutdown::Write).unwrap();

        if declared == 4 {
            // Drive a turn with EOF visible while the final byte is still awaiting application.
            let request = poller.active(0);
            wait_for_input(request);
            assert_eq!(request.socket.peek(&mut [0; 1]).unwrap(), 0);
            poller.turn();
            assert_no_reply(&mut peer);
            drop(gate);
            assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
            poller.assert_get(b'a', b"abcd");
            poller.until(|p| p.settled(52).is_ok());
        } else {
            assert!(poller.response(peer).is_empty());
            poller.fixture.assert_charges(0, 56);
            assert!(private.exists());
            drop(gate);
            poller.until(|p| p.settled(0).is_ok());
        }
    }
}

#[test]
#[ignore = "real workers and delayed HTTP body: cargo xtask native"]
fn native_worker_header_only_put_issues_no_empty_write() {
    let count = Arc::new(AtomicUsize::new(0));
    let started = Arc::clone(&count);
    let mut poller = PollFixture::new(Controls {
        after_started: Some(Arc::new(move |_| {
            started.fetch_add(1, Ordering::Relaxed);
        })),
        ..Controls::default()
    });
    let mut peer = poller.request("PUT", b'a', 1, b"");
    poller.until(|p| matches!(phase(&p.connections[0]), Some(Phase::Upload(_))));
    assert_eq!(count.load(Ordering::Relaxed), 1, "only private setup ran");
    poller.fixture.assert_charges(49, 0);
    assert_eq!(poller.fixture.server.engine.operations().available, 8);
    peer.write_all(b"x").unwrap();
    assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    assert_eq!(
        count.load(Ordering::Relaxed),
        3,
        "one body write and publication"
    );
    poller.assert_stored('a', b"x");
    poller.until(|p| p.settled(49).is_ok());

    let peer = poller.request("PUT", b'a', 0, b"");
    assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    assert_eq!(
        count.load(Ordering::Relaxed),
        5,
        "empty replacement needs only setup and publication"
    );
    poller.until(|p| p.settled(48).is_ok());
    assert_eq!(fs::metadata(poller.object_path('a')).unwrap().len(), 48);
}
