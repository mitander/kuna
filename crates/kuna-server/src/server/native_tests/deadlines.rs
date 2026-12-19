//! Controlled disk results on either side of the poll loop's request deadline.

use kuna_engine::inspection::OperationKind;

use super::*;

fn poll_once(fixture: &mut Fixture) -> PollSample {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    listener.set_nonblocking(true).unwrap();
    fixture.server.poll_probe = Some(PollProbe {
        slot: 0,
        omit_read_interest: false,
        before_first_wait: None,
        requested: PollFlags::empty(),
        last: None,
    });
    fixture
        .server
        .poll_turn(&Listener::Tcp(listener), &mut fixture.connections)
        .unwrap();
    fixture.server.poll_probe.take().unwrap().last.unwrap()
}

fn apply_events(fixture: &mut Fixture) {
    fixture
        .server
        .progress_jobs(&mut fixture.connections)
        .unwrap();
}

fn start_put(fixture: &mut Fixture, body: &[u8]) -> TcpStream {
    let (mut connection, peer) = connected_pair();
    fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            body.len() as u64,
            body,
        )
        .unwrap();
    fixture.connections[0] = connection;
    peer
}

fn expect_only_close(fixture: &mut Fixture) {
    fixture.server.executor.observe_offer = Some(Box::new(|engine, id| {
        let op = engine
            .operations()
            .operations
            .into_iter()
            .flatten()
            .find(|op| op.operation == id)
            .unwrap();
        assert_eq!(
            op.kind,
            Some(OperationKind::Close),
            "expired PUT offered {op:?}"
        );
    }));
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_expired_final_write_cannot_publish_over_an_open_value() {
    let mut fixture = Fixture::new(4096);
    fixture.server.fixed_now_ms = Some(0);
    let old = fixture.put(b"A");
    let read = fixture.open_read();
    let visible = fixture.directory.0.join("a".repeat(64));
    let (id, file) = fixture.private_upload_for(key(), 2);
    let entry = fixture.server.engine.upload(id).unwrap().entry();
    let private = fixture.private_path(entry);
    let descriptor = DescriptorObservation::new(file.file(), &private);
    let (mut connection, mut peer) = connected_pair();
    let request = connection.request.as_mut().unwrap();
    request.phase = Phase::Upload(Upload {
        progress: UploadProgress {
            id,
            entry,
            body_bytes: 2,
            written_bytes: 0,
            buffered_bytes: 2,
        },
        file,
    });
    connection.buffer[..2].copy_from_slice(b"BB");
    fixture
        .server
        .step_connection(&mut connection, PollFlags::empty())
        .unwrap();
    fixture.connections[0] = connection;
    fixture.server.executor.execute_next();
    assert_eq!(&fs::read(&private).unwrap()[48..], b"BB");
    assert_eq!(fixture.server.engine.upload(id).unwrap().written_bytes(), 0);
    fixture.assert_charges(50, 49);
    assert_eq!(fixture.server.engine.operations().buffers_available, 7);

    expect_only_close(&mut fixture);
    fixture.server.fixed_now_ms = Some(REQUEST_LIFETIME_MS);
    poll_once(&mut fixture);
    fixture.server.executor.observe_offer = None;
    assert!(fixture.connections[0].request.is_none());
    assert_eq!(peer.read(&mut [0]).unwrap(), 0);
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));
    assert_eq!(&fs::read(&visible).unwrap()[48..], b"A");
    assert_eq!(
        fixture.server.engine.entry(entry).unwrap().state(),
        EntryState::Garbage
    );
    fixture.assert_charges(0, 99);
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.operations().buffers_available, 8);
    assert_eq!(fixture.server.engine.operations().available, 7);

    fixture.server.executor.execute_next();
    descriptor.assert_closed();
    assert!(!fixture.server.engine.can_cleanup(entry));
    assert!(private.exists());
    fixture.assert_charges(0, 99);
    apply_events(&mut fixture);
    assert_eq!(fixture.server.engine.operations().available, 8);
    fixture.cleanup_step().unwrap();
    fixture.server.executor.execute_next();
    assert!(!private.try_exists().unwrap());
    assert_eq!(fixture.server.engine.operations().available, 7);
    fixture.assert_charges(0, 99);
    apply_events(&mut fixture);
    fixture.assert_charges(0, 49);
    assert!(fixture.server.engine.entry(entry).is_none());
    assert_eq!(fixture.server.engine.operations().available, 8);
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));
    assert_eq!(
        fs::metadata(&visible).unwrap().ino(),
        read.file().unwrap().metadata().unwrap().ino()
    );
    let mut byte = [0];
    read.file().unwrap().read_exact_at(&mut byte, 48).unwrap();
    assert_eq!(&byte, b"A");
    fixture.finish_read(read);
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_expired_setup_neither_writes_a_prefix_nor_publishes_an_empty_body() {
    for body in [b"".as_slice(), b"prefix"] {
        let mut fixture = Fixture::new(4096);
        fixture.server.fixed_now_ms = Some(0);
        let mut peer = start_put(&mut fixture, body);
        let entry = fixture.server.engine.uploads().next().unwrap().entry();
        fixture.server.executor.execute_next();
        expect_only_close(&mut fixture);
        fixture.server.fixed_now_ms = Some(REQUEST_LIFETIME_MS);
        poll_once(&mut fixture);
        assert!(fixture.connections[0].request.is_none());
        assert_eq!(peer.read(&mut [0]).unwrap(), 0);
        assert_eq!(fs::metadata(fixture.private_path(entry)).unwrap().len(), 48);
        fixture.assert_charges(0, 48 + body.len() as u64);
        fixture.server.executor.observe_offer = None;
        fixture.server.executor.execute_next();
        apply_events(&mut fixture);
        fixture.cleanup_step().unwrap();
        fixture.server.executor.execute_next();
        apply_events(&mut fixture);
        fixture.assert_charges(0, 0);
        assert_eq!(fixture.server.engine.operations().available, 8);
    }
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_rejected_put_jobs_retry_only_for_a_live_request() {
    for (reject_setup, body) in [(true, b"B".as_slice()), (false, b"B"), (false, b"")] {
        for expired in [true, false] {
            let mut fixture = Fixture::new(4096);
            fixture.server.fixed_now_ms = Some(0);
            let old = fixture.put(b"A");
            let read = fixture.open_read();
            if reject_setup {
                fixture.server.executor.stop();
            }
            let mut peer = start_put(&mut fixture, body);
            if !reject_setup {
                apply_events(&mut fixture);
                fixture.server.executor.stop();
                fixture
                    .server
                    .step_connection(&mut fixture.connections[0], PollFlags::empty())
                    .unwrap();
            }
            assert_eq!(fixture.server.engine.operations().preparing, 1);
            assert!(fixture.server.executor.join_if_drained().unwrap());

            // Restore capacity before an unrelated close and the pre-poll retry scan.
            fixture.server.executor = DiskExecutor::controlled(Arc::clone(&fixture.server.storage));
            if expired {
                fixture.server.fixed_now_ms = Some(REQUEST_LIFETIME_MS);
                expect_only_close(&mut fixture);
            }
            fixture.server.retire(Closing::Read(read)).unwrap();
            poll_once(&mut fixture);
            let visible = fixture.directory.0.join("a".repeat(64));
            if expired {
                assert!(fixture.connections[0].request.is_none());
                assert_eq!(peer.read(&mut [0]).unwrap(), 0);
                assert_eq!(fixture.server.engine.lookup(key()), Some(old));
                assert_eq!(&fs::read(visible).unwrap()[48..], b"A");
                fixture.server.executor.observe_offer = None;
                fixture.cleanup_step().unwrap();
                fixture.assert_charges(0, 49);
            } else {
                if reject_setup {
                    poll_once(&mut fixture);
                }
                assert!(fixture.connections[0].buffer.starts_with(b"HTTP/1.1 201 "));
                assert_eq!(&fs::read(visible).unwrap()[48..], body);
                fixture.assert_charges(0, 48 + body.len() as u64);
            }
            let operations = fixture.server.engine.operations();
            assert_eq!((operations.available, operations.buffers_available), (8, 8));
            assert!(operations.namespace_owners.iter().all(Option::is_none));
            assert!(fixture.server.engine.uploads().next().is_none());
        }
    }
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_expired_rejected_eviction_preserves_the_pressure_victim() {
    let mut fixture = Fixture::new(49);
    fixture.server.fixed_now_ms = Some(0);
    let old = fixture.put(b"A");
    let (mut connection, mut peer) = connected_pair();
    fixture.server.executor.stop();
    fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            Key::Probe,
            1,
            b"B",
        )
        .unwrap();
    fixture
        .server
        .step_connection(&mut connection, PollFlags::empty())
        .unwrap();
    fixture.connections[0] = connection;
    assert_eq!(fixture.server.engine.operations().preparing, 1);
    assert!(fixture.server.executor.join_if_drained().unwrap());

    fixture.server.executor = DiskExecutor::controlled(Arc::clone(&fixture.server.storage));
    fixture.server.fixed_now_ms = Some(REQUEST_LIFETIME_MS);
    fixture.server.executor.observe_offer =
        Some(Box::new(|_, _| panic!("expired eviction retried")));
    poll_once(&mut fixture);
    assert!(fixture.connections[0].request.is_none());
    assert_eq!(peer.read(&mut [0]).unwrap(), 0);
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));
    assert_eq!(
        &fs::read(fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
        b"A"
    );
    fixture.assert_charges(0, 49);
    assert!(fixture.server.engine.admission_owner().is_none());
    assert_eq!(fixture.server.engine.operations().available, 8);
}

fn assert_immediate(sample: PollSample) {
    assert_eq!(sample.ready, 0, "{sample:?}");
    assert_eq!(sample.timeout, Timespec { tv_sec: 0, tv_nsec: 0 });
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_empty_put_waits_for_close_to_return_the_only_credit() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 1, buffers_max: 1 },
    )
    .unwrap();
    fixture.server.fixed_now_ms = Some(0);
    fixture.put(b"A");
    let read = fixture.open_read();
    let _peer = start_put(&mut fixture, b"");
    fixture.server.retire(Closing::Read(read)).unwrap();
    assert!(fixture.server.has_close_debt());
    fixture.server.executor.execute_next();
    assert_eq!(
        poll_once(&mut fixture).timeout.tv_nsec,
        POLL_IDLE_TIMEOUT_NS
    );
    assert_eq!(
        fixture.server.engine.operations().operations[0]
            .unwrap()
            .kind,
        Some(OperationKind::Close)
    );
    assert_eq!(fixture.server.engine.operations().available, 0);
    fixture.assert_charges(48, 49);
    fixture.server.executor.execute_next();
    assert_immediate(poll_once(&mut fixture));
    assert_eq!(
        fixture.server.engine.operations().operations[0]
            .unwrap()
            .kind,
        Some(OperationKind::Publish)
    );
    fixture.server.executor.execute_next();
    apply_events(&mut fixture);
    assert_eq!(
        fs::metadata(fixture.directory.0.join("a".repeat(64)))
            .unwrap()
            .len(),
        48
    );
    fixture.assert_charges(0, 48);
    assert_eq!(fixture.server.engine.operations().available, 1);
}

#[test]
#[ignore = "controlled executor with real files and sockets: cargo xtask native"]
fn native_quiet_put_and_waiting_get_resume_on_the_first_unfenced_poll() {
    let mut fixture = Fixture::new(4096);
    fixture.server.fixed_now_ms = Some(0);
    let old = fixture.put(b"A");
    let mut sender = start_put(&mut fixture, b"BB");
    fixture.server.executor.execute_next();
    assert_immediate(poll_once(&mut fixture));
    let open = fixture
        .server
        .engine
        .prepare_read::<fs::File>(key())
        .unwrap()
        .unwrap();
    fixture.server.executor.execute_next();
    assert_eq!(
        poll_once(&mut fixture).timeout.tv_nsec,
        POLL_IDLE_TIMEOUT_NS
    );
    assert_eq!(
        fixture
            .server
            .engine
            .uploads()
            .next()
            .unwrap()
            .written_bytes(),
        2
    );
    assert_eq!(fixture.server.engine.operations().available, 7);
    assert!(fixture.server.engine.rollback_read(open).unwrap().is_none());
    assert_immediate(poll_once(&mut fixture));
    assert_eq!(
        fixture.server.engine.uploads().next().unwrap().state(),
        kuna_core::UploadState::Publishing
    );

    // Disconnect after acceptance. The next occupant waits on the publication fence alone.
    fixture
        .server
        .close_connection(&mut fixture.connections[0])
        .unwrap();
    assert_eq!(sender.read(&mut [0]).unwrap(), 0);
    let (mut get, mut peer) = connected_pair();
    fixture
        .server
        .begin_read(get.request.as_mut().unwrap(), &mut get.buffer, key())
        .unwrap();
    fixture.connections[0] = get;
    assert_eq!(
        poll_once(&mut fixture).timeout.tv_nsec,
        POLL_IDLE_TIMEOUT_NS
    );
    assert!(matches!(
        fixture.connections[0].request.as_ref().unwrap().phase,
        Phase::OpeningRead(_)
    ));
    fixture.server.executor.execute_next();
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));
    assert_immediate(poll_once(&mut fixture));
    let entry = fixture.server.engine.lookup(key()).unwrap();
    assert_ne!(entry, old);
    assert_eq!(
        fixture.server.engine.entry(entry).unwrap().reader_count(),
        1
    );
    assert_eq!(fixture.server.engine.operations().queued, 1);
    assert_eq!(
        &fs::read(fixture.directory.0.join("a".repeat(64))).unwrap()[48..],
        b"BB"
    );

    // Open, verify and stream B. Only the GET response may reach this socket.
    for _ in 0..16 {
        if fixture.connections[0].request.is_none() {
            break;
        }
        if fixture.server.engine.operations().queued > 0 {
            fixture.server.executor.execute_next();
        }
        poll_once(&mut fixture);
    }
    assert!(fixture.connections[0].request.is_none());
    let mut reply = Vec::new();
    peer.read_to_end(&mut reply).unwrap();
    assert_eq!(
        reply,
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nBB"
    );
    fixture.server.executor.execute_next();
    apply_events(&mut fixture);
    fixture.assert_charges(0, 50);
    assert_eq!(fixture.server.engine.operations().available, 8);
}
