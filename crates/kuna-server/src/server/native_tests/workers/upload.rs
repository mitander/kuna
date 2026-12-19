//! Upload setup under operation pressure and with delayed body input.

mod deferred;
mod progress;

use std::os::unix::net::UnixStream;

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

// Supply the parsed prefix directly so socket segmentation can't choose the boundary.
// Leave the first poll turn to the caller.
fn begin_unix_upload(
    poller: &mut PollFixture,
    slot: usize,
    key: Key,
    body_bytes: u64,
    prefix: &[u8],
) -> UnixStream {
    let (mut request, peer) = unix_request();
    let connection = &mut poller.connections[slot];
    assert!(connection.request.is_none());
    poller
        .fixture
        .server
        .begin_upload(
            &mut request,
            &mut connection.buffer,
            key,
            body_bytes,
            prefix,
        )
        .unwrap();
    connection.request = Some(request);
    peer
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
    let mut filled = poller.connections[slot]
        .request
        .as_ref()
        .unwrap()
        .suffix
        .end;

    // Keep individual sends small enough for a local socket between poll turns.
    for chunk in bytes.chunks(4096) {
        peer.write_all(chunk).unwrap();
        filled += chunk.len();
        poller.until(|p| p.connections[slot].request.as_ref().unwrap().suffix.end == filled);
    }
}

fn assert_queued_byte(poller: &PollFixture, slot: usize, expected: u8) {
    let request = poller.connections[slot].request.as_ref().unwrap();
    let mut next = [0];
    assert_eq!(request.socket.peek(&mut next).unwrap(), 1);
    assert_eq!(next, [expected]);
}

fn sample_poll(poller: &mut PollFixture, slot: usize, omit_read_interest: bool) -> PollSample {
    poller.fixture.server.poll_probe = Some(PollProbe {
        slot,
        omit_read_interest,
        before_first_wait: None,
        requested: PollFlags::empty(),
        last: None,
    });
    poller.turn();
    let probe = poller.fixture.server.poll_probe.take().unwrap();
    probe.last.expect("interrupted poll: no readiness sample")
}

fn assert_backpressure(poller: &mut PollFixture, slot: usize, expected: u8) -> PollSample {
    let sample = sample_poll(poller, slot, false);
    assert!(sample.requested.is_empty(), "{sample:?}");
    assert_queued_byte(poller, slot, expected);
    sample
}

#[test]
#[ignore = "real workers and descriptor closure: cargo xtask native"]
fn native_worker_waiting_close_claims_the_setup_credit_before_a_buffered_write() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 1, buffers_max: 1 },
    )
    .unwrap();
    let old = fixture.put(b"old");
    let setup = Arc::new(Gate::default());
    let next = Arc::new(Gate::default());
    let held_setup = Arc::clone(&setup);
    let held_next = Arc::clone(&next);
    let count = AtomicUsize::new(0);
    let mut poller = PollFixture::start_settings(
        fixture,
        Settings {
            queue_max: 1,
            workers_max: 1,
            ..Settings::default()
        },
        Controls {
            after_started: Some(Arc::new(move |_| {
                // Hold the next job regardless of kind: this history tests which job wins the credit.
                match count.fetch_add(1, Ordering::Relaxed) {
                    0 => held_setup.hold(),
                    1 => held_next.hold(),
                    _ => {}
                }
            })),
            ..Controls::default()
        },
    );
    let _release_setup = Release(Arc::clone(&setup));
    let _release_next = Release(Arc::clone(&next));
    poller.fixture.server.fixed_now_ms = Some(0);
    let read = poller.fixture.open_read();
    let reader = read.reader();
    let path = poller.fixture.directory.0.join("a".repeat(64));
    let descriptor = DescriptorObservation::new(read.file().unwrap(), &path);

    // Supply an already-parsed prefix so TCP segmentation cannot choose the competing job.
    let (mut connection, peer) = connected_pair();
    peer.set_nonblocking(true).unwrap();
    poller
        .fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            5,
            b"newer",
        )
        .unwrap();
    poller.connections[0] = connection;
    poller.until(|p| setup.entered() && p.fixture.server.engine.operations().executing == 1);
    poller.fixture.server.fixed_now_ms = Some(2000);
    let newcomer = poller.request("PUT", b'b', 1, b"y");
    poller.until(|p| {
        matches!(
            p.connections[1].request.as_ref().map(|r| &r.phase),
            Some(Phase::Admitting(_))
        )
    });
    poller.fixture.assert_charges(53, 51);
    let server = &mut poller.fixture.server;
    let setup_op = server.engine.operations().operations[0].unwrap();
    assert_eq!(setup_op.kind, Some(OperationKind::Setup));
    server.retire(Closing::Read(read)).unwrap();
    assert!(server.has_close_debt());
    assert_eq!(server.engine.operations().available, 0);
    setup.release();

    // Once close claims the only credit, the newcomer can reserve but cannot issue setup.
    poller.until(|p| {
        next.entered()
            && matches!(
                p.connections[1].request.as_ref().map(|r| &r.phase),
                Some(Phase::CreatingUpload(_))
            )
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
    assert_eq!(
        server
            .engine
            .upload(setup_op.upload.unwrap())
            .unwrap()
            .written_bytes(),
        0
    );
    assert!(
        matches!(&poller.connections[0].request.as_ref().unwrap().phase,
        Phase::Upload(Upload { progress, .. }) if progress.buffered_bytes == 5 && progress.written_bytes == 0)
    );

    next.release();
    assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    assert!(poller.response(newcomer).starts_with(b"HTTP/1.1 201 "));
    descriptor.assert_closed();
    assert_eq!(&fs::read(&path).unwrap()[48..], b"newer");
    let peer = poller.request("GET", b'a', 0, b"");
    assert!(poller.response(peer).ends_with(b"\r\n\r\nnewer"));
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
        let partial = Arc::new(Mutex::new(Faults {
            private_write_bytes_before_failure: Some(3),
            should_fail_private_unlink: true,
            ..Faults::default()
        }));
        let mut poller = PollFixture::new(Controls {
            after_started: Some(target.hold(&gate)),
            faults: (outcome == Outcome::PartialWrite).then(|| Arc::clone(&partial)),
            ..Controls::default()
        });
        let _release = Release(Arc::clone(&gate));
        poller.fixture.server.fixed_now_ms = Some(0);
        target.select_key(&mut poller, OperationKind::Setup, key());
        let (mut connection, mut peer) = connected_pair();
        peer.set_nonblocking(true).unwrap();
        poller
            .fixture
            .server
            .begin_upload(
                connection.request.as_mut().unwrap(),
                &mut connection.buffer,
                key(),
                8,
                b"abc",
            )
            .unwrap();
        poller.connections[0] = connection;
        poller.until(|_| gate.entered());
        let entry = poller
            .fixture
            .server
            .engine
            .uploads()
            .next()
            .unwrap()
            .entry();
        let deadline = poller.connections[0].request.as_ref().unwrap().deadline_ms;
        let suffix = if outcome == Outcome::EarlyEof {
            &b"defg"[..]
        } else {
            &b"defgh"[..]
        };
        peer.write_all(suffix).unwrap();
        poller.fixture.server.fixed_now_ms = Some(1500);
        poller.until(|p| p.connections[0].request.as_ref().unwrap().suffix.len() == suffix.len());
        let request = poller.connections[0].request.as_ref().unwrap();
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
        let visible = poller.fixture.directory.0.join("a".repeat(64));
        if outcome == Outcome::Complete {
            assert!(reply.starts_with(b"HTTP/1.1 201 "));
            assert_eq!(&fs::read(visible).unwrap()[48..], b"abcdefgh");
            poller.until(|p| p.settled(56).is_ok());
        } else {
            assert!(reply.is_empty());
            if outcome == Outcome::PartialWrite {
                let private = poller.fixture.private_path(entry);
                assert_eq!(&fs::read(private).unwrap()[48..], b"abcdef");
                *partial.lock().unwrap() = Faults::default();
            }
            settle_after_cancellation(&mut poller, 0);
            assert!(!visible.try_exists().unwrap());
        }
    }
}

fn wait_for_upload_prefix(poller: &mut PollFixture, expected: &[u8]) -> PathBuf {
    poller.until(|p| {
        matches!(p.connections[0].request.as_ref().map(|r| &r.phase),
            Some(Phase::Upload(upload)) if upload.progress.written_bytes == expected.len() as u64)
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
    assert_eq!(
        poller.connections[0].request.as_ref().unwrap().deadline_ms,
        10_000
    );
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
    let get = poller.request("GET", b'a', 0, b"");
    assert_eq!(
        poller.response(get),
        b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nfresh"
    );
    poller.until(|p| p.settled(53).is_ok());
}

#[test]
#[ignore = "real worker and half-closed HTTP upload: cargo xtask native"]
fn native_worker_pending_write_counts_received_bytes_for_eof_but_only_applied_bytes_for_progress() {
    for declared in [4, 8] {
        let gate = Arc::new(Gate::default());
        let target = OperationTarget::default();
        let mut poller = PollFixture::new(Controls {
            after_execute: Some(target.hold(&gate)),
            ..Controls::default()
        });
        let _release = Release(Arc::clone(&gate));
        let mut peer = poller.request("PUT", b'a', declared, b"abc");
        let private = wait_for_upload_prefix(&mut poller, b"abc");
        let upload = poller.fixture.server.engine.uploads().next().unwrap();

        target.select_write(&mut poller, upload.id(), 3);
        peer.write_all(b"d").unwrap();
        poller.until(|_| gate.entered());
        let view = poller
            .fixture
            .server
            .connection_view(0, &poller.connections[0])
            .unwrap();
        assert_eq!(view.upload, Some(upload.id()));
        assert_eq!(view.transferred_bytes, 3);
        assert_eq!(&fs::read(&private).unwrap()[48..], b"abcd");
        peer.shutdown(Shutdown::Write).unwrap();

        if declared == 4 {
            // Drive a turn with EOF visible while the final byte is still awaiting application.
            let request = poller.connections[0].request.as_ref().unwrap();
            let mut fds = [PollFd::new(&request.socket, PollFlags::IN)];
            assert_eq!(poll(&mut fds, Some(&WAIT.try_into().unwrap())).unwrap(), 1);
            assert_eq!(request.socket.peek(&mut [0; 1]).unwrap(), 0);
            poller.turn();
            assert_eq!(
                peer.read(&mut [0]).unwrap_err().kind(),
                io::ErrorKind::WouldBlock
            );
            gate.release();
            assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
            let read = poller.request("GET", b'a', 0, b"");
            assert!(poller.response(read).ends_with(b"\r\n\r\nabcd"));
            poller.until(|p| p.settled(52).is_ok());
        } else {
            assert!(poller.response(peer).is_empty());
            poller.fixture.assert_charges(0, 56);
            assert!(private.exists());
            gate.release();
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
    poller.until(|p| {
        matches!(
            p.connections[0].request.as_ref().map(|r| &r.phase),
            Some(Phase::Upload(_))
        )
    });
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
    assert_eq!(
        &fs::read(poller.fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
        b"x"
    );
    poller.until(|p| p.settled(49).is_ok());

    let peer = poller.request("PUT", b'a', 0, b"");
    assert!(poller.response(peer).starts_with(b"HTTP/1.1 201 "));
    assert_eq!(
        count.load(Ordering::Relaxed),
        5,
        "empty replacement needs only setup and publication"
    );
    poller.until(|p| p.settled(48).is_ok());
    assert_eq!(
        fs::metadata(poller.fixture.directory.0.join("a".repeat(64)))
            .unwrap()
            .len(),
        48
    );
}
