//! Upload setup under operation pressure and with delayed body input.

mod progress;

use super::*;
use kuna_engine::inspection::OperationKind;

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
    poller.until(|_| setup.entered());
    let server = &mut poller.fixture.server;
    let setup_op = server.engine.operations().operations[0].unwrap();
    assert_eq!(setup_op.kind, Some(OperationKind::Setup));
    server.retire(Closing::Read(read)).unwrap();
    assert!(server.has_close_debt());
    assert_eq!(server.engine.operations().available, 0);
    setup.release();

    poller.until(|_| next.entered());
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
    poller.fixture.assert_charges(53, 51);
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
    descriptor.assert_closed();
    assert_eq!(&fs::read(&path).unwrap()[48..], b"newer");
    let peer = poller.request("GET", b'a', 0, b"");
    assert!(poller.response(peer).ends_with(b"\r\n\r\nnewer"));
    poller.until(|p| p.fixture.server.engine.operations().available == 1);
    poller.fixture.assert_charges(0, 53);
    assert_eq!(poller.fixture.server.engine.readers().count(), 0);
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
    let mut peer = poller.request("PUT", b'a', 8, b"abc");
    poller.turn();
    assert!(poller.connections[0].request.is_some());
    let accepted = poller.fixture.server.started.elapsed();
    wait_for_upload_prefix(&mut poller, b"abc");

    // Move elapsed server time, not the request's deadline. Keep the sender open throughout.
    let origin_at_age = |age| Instant::now().checked_sub(accepted + age).unwrap();
    poller.fixture.server.started = origin_at_age(Duration::from_secs(9));
    peer.write_all(b"de").unwrap();
    wait_for_upload_prefix(&mut poller, b"abcde");

    poller.fixture.server.started = origin_at_age(Duration::from_millis(10_001));
    poller.turn();
    assert!(poller.connections[0].request.is_none());
    assert!(poller.response(peer).is_empty());
    poller.until(|p| p.settled(0).is_ok());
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
        let held = Arc::clone(&gate);
        let armed = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let hold_next = Arc::clone(&armed);
        let mut poller = PollFixture::new(Controls {
            after_execute: Some(Arc::new(move |_| {
                if hold_next.swap(false, Ordering::AcqRel) {
                    held.hold();
                }
            })),
            ..Controls::default()
        });
        let _release = Release(Arc::clone(&gate));
        let mut peer = poller.request("PUT", b'a', declared, b"abc");
        let private = wait_for_upload_prefix(&mut poller, b"abc");
        let upload = poller.fixture.server.engine.uploads().next().unwrap();

        armed.store(true, Ordering::Release);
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
