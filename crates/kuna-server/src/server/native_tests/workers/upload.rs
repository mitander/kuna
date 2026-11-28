//! Upload setup under operation pressure and with delayed body input.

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
        Phase::Upload(upload) if upload.buffered_bytes == 5 && upload.written_bytes == 0)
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
