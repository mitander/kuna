//! Pressure admission through real workers and the production poll loop.

use super::*;

fn object(byte: u8) -> Key {
    Key::object(&[byte; 64]).unwrap()
}

fn seed(fixture: &mut Fixture) {
    for byte in b'a'..=b'd' {
        let (upload, file) = fixture.written_upload_for(object(byte), &[byte]);
        let job = fixture
            .server
            .engine
            .prepare_publication(upload, file)
            .unwrap();
        let completion = fixture
            .execute_job(job, |job, storage| {
                job.publish(|file, entry, value| storage.publish(file, entry, value).is_ok())
            })
            .unwrap();
        let applied = fixture.server.engine.apply_publication(completion).unwrap();
        assert!(applied.succeeded);
        drop(applied.private);
    }
}

#[test]
#[ignore = "real pressure ownership, workers and HTTP: cargo xtask native"]
fn native_worker_pressure_admission_retains_capacity_and_cancellation_until_unlink_settles() {
    for cancelled in [false, true] {
        let mut fixture = Fixture::new(294);
        fixture.server.engine = Engine::new(
            Config {
                entries_max: 8,
                uploads_max: 2,
                readers_max: 2,
                disk_bytes_max: 294,
            },
            Limits::default(),
        )
        .unwrap();
        seed(&mut fixture);

        let before_unlink = Arc::new(Gate::default());
        let started_gate = Arc::clone(&before_unlink);
        let before_return = Arc::new(Gate::default());
        let return_gate = Arc::clone(&before_return);
        let unlink_id = Arc::new(Mutex::new(None));
        let started_unlink_id = Arc::clone(&unlink_id);
        let return_unlink_id = Arc::clone(&unlink_id);
        let armed = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let worker_armed = Arc::clone(&armed);
        let mut poller = PollFixture::start(
            fixture,
            Controls {
                after_started: Some(Arc::new(move |id| {
                    if worker_armed.swap(false, Ordering::AcqRel) {
                        *started_unlink_id.lock().unwrap() = Some(id);
                        started_gate.hold();
                    }
                })),
                after_execute: Some(Arc::new(move |id| {
                    if *return_unlink_id.lock().unwrap() == Some(id) {
                        return_gate.hold();
                    }
                })),
                ..Controls::default()
            },
        );
        let operator_path = operator::enable(&mut poller);
        let _release_before_unlink = Release(Arc::clone(&before_unlink));
        let _release_before_return = Release(Arc::clone(&before_return));

        let mut sender = poller.request("PUT", b'e', 50, b"keep");
        poller.until(|poller| {
            poller.connections.iter().any(|connection| {
                matches!(connection.request.as_ref().map(|request| &request.phase),
                Some(Phase::Upload(upload)) if upload.written_bytes == 4)
            })
        });

        // Four 49-byte complete values plus one 98-byte full reservation fill 294 bytes.
        poller.fixture.assert_charges(98, 196);

        armed.store(true, Ordering::Release);
        let payload = [b'f'; 98];
        let incoming = poller.request("PUT", b'f', 98, if cancelled { b"part" } else { &payload });
        poller.until(|_| before_unlink.entered());
        let pressure_owner = poller.fixture.server.engine.admission_owner().unwrap();
        let pending_unlink = poller
            .fixture
            .server
            .engine
            .operations()
            .pressure_admission
            .unwrap()
            .pending;
        assert!(pending_unlink.is_some());
        let view = operator::capture(&mut poller, &operator_path);
        assert!(!view["engine"]["pressure_admission"].is_null());
        assert!(
            view["engine"]["namespace_owners"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| !v.is_null())
        );
        assert_eq!(poller.fixture.server.engine.operations().available, 7);
        assert!(poller.fixture.directory.0.join("a".repeat(64)).exists());

        // The admission lease excludes newcomers, not readers or already reserved uploads.
        let read = poller.request("GET", b'd', 0, b"");
        assert!(poller.response(read).ends_with(b"\r\n\r\nd"));
        sender.write_all(&[b'e'; 46]).unwrap();
        sender.set_nonblocking(true).unwrap();
        assert!(poller.response(sender).starts_with(b"HTTP/1.1 201 "));
        poller.fixture.assert_charges(0, 294);

        let incoming = if cancelled {
            drop(incoming);
            poller.until(|poller| {
                poller
                    .fixture
                    .server
                    .engine
                    .operations()
                    .pressure_admission
                    .unwrap()
                    .is_cancelled
            });
            None
        } else {
            Some(incoming)
        };

        let competitor = poller.request("PUT", b'0', 1, b"g");
        poller.until(|poller| poller.connections.iter().any(|connection| {
            matches!(connection.request.as_ref().map(|request| &request.phase),
                Some(Phase::Admitting(admission)) if admission.key == object(b'0') && admission.pressure.is_none())
        }));
        assert_eq!(
            poller.fixture.server.engine.admission_owner(),
            Some(pressure_owner)
        );
        assert_eq!(
            poller
                .fixture
                .server
                .engine
                .operations()
                .pressure_admission
                .unwrap()
                .pending,
            pending_unlink
        );
        assert!(!poller.fixture.directory.0.join("0".repeat(64)).exists());
        assert!(!*before_unlink.released.lock().unwrap());

        before_unlink.release();
        poller.until(|poller| {
            before_return.entered() && poller.fixture.server.engine.operations().available == 7
        });

        // Physical absence is not available capacity. The return is still held on its worker.
        assert!(!poller.fixture.directory.0.join("a".repeat(64)).exists());
        poller.fixture.assert_charges(0, 294);
        assert_eq!(
            poller.fixture.server.engine.admission_owner(),
            Some(pressure_owner)
        );
        assert_eq!(
            poller
                .fixture
                .server
                .engine
                .operations()
                .pressure_admission
                .unwrap()
                .pending,
            pending_unlink
        );
        assert!(!poller.fixture.directory.0.join("0".repeat(64)).exists());
        before_return.release();

        if let Some(incoming) = incoming {
            assert!(poller.response(incoming).starts_with(b"HTTP/1.1 201 "));
            let read = poller.request("GET", b'f', 0, b"");
            assert!(poller.response(read).ends_with(&payload));
            assert_eq!(
                fs::read(poller.fixture.directory.0.join("f".repeat(64))).unwrap()[48..],
                payload
            );
        } else {
            assert!(!poller.fixture.directory.0.join("f".repeat(64)).exists());
        }
        assert!(poller.response(competitor).starts_with(b"HTTP/1.1 201 "));
        poller.until(|poller| poller.settled(if cancelled { 294 } else { 293 }).is_ok());

        let complete: Vec<_> = fs::read_dir(&poller.fixture.directory.0)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .filter(|path| path.file_name().unwrap().len() == 64)
            .collect();
        assert_eq!(complete.len(), if cancelled { 5 } else { 3 });
        assert_eq!(
            complete
                .iter()
                .map(|path| fs::metadata(path).unwrap().len())
                .sum::<u64>(),
            if cancelled { 294 } else { 293 }
        );
        let expected = [b"keep".as_slice(), &[b'e'; 46]].concat();
        assert_eq!(
            fs::read(poller.fixture.directory.0.join("e".repeat(64))).unwrap()[48..],
            expected
        );
        assert_eq!(
            fs::read(poller.fixture.directory.0.join("0".repeat(64))).unwrap()[48..],
            *b"g"
        );
        assert!(!poller.fixture.directory.0.join("a".repeat(64)).exists());
    }
}

#[test]
#[ignore = "real pressure submission rejection: cargo xtask native"]
fn native_worker_rejected_pressure_victim_rolls_back_without_discarding_a_value() {
    let mut fixture = Fixture::new(196);
    seed(&mut fixture);
    let held = Arc::new(Gate::default());
    let gate = Arc::clone(&held);
    let mut poller = PollFixture::start_settings(
        fixture,
        Settings {
            queue_max: 1,
            workers_max: 1,
            ..Settings::default()
        },
        Controls {
            before_dequeue: Some(Arc::new(move || gate.hold())),
            ..Controls::default()
        },
    );
    let _release = Release(Arc::clone(&held));
    poller.until(|_| held.entered());
    let job = poller
        .fixture
        .server
        .engine
        .prepare_read(object(b'a'))
        .unwrap()
        .unwrap();
    poller
        .fixture
        .server
        .enqueue(DiskJob::Open(job), Continuation::Open)
        .unwrap();
    let (mut connection, _peer) = connected_pair();
    poller
        .fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            object(b'f'),
            98,
            b"part",
        )
        .unwrap();
    poller
        .fixture
        .server
        .step_connection(
            &mut connection,
            PollFlags::empty(),
            &[None; CONNECTION_COUNT],
        )
        .unwrap();
    assert_eq!(poller.fixture.server.engine.operations().preparing, 1);
    assert_eq!(poller.fixture.server.engine.operations().queued, 1);
    assert!(poller.fixture.server.engine.admission_owner().is_some());
    poller
        .fixture
        .server
        .close_connection(&mut connection)
        .unwrap();
    assert!(poller.fixture.server.engine.admission_owner().is_none());
    assert_eq!(poller.fixture.server.engine.operations().preparing, 0);
    for byte in b'a'..=b'd' {
        let path = (byte as char).to_string().repeat(64);
        assert_eq!(
            fs::read(poller.fixture.directory.0.join(path)).unwrap()[48..],
            [byte]
        );
    }
    held.release();
    poller.until(|poller| poller.settled(196).is_ok());
}

#[test]
#[ignore = "real failed pressure unlink and retry: cargo xtask native"]
fn native_worker_failed_pressure_unlink_preserves_the_value_and_releases_the_attempt() {
    let mut fixture = Fixture::new(196);
    seed(&mut fixture);
    let path = fixture.directory.0.join("a".repeat(64));
    let retained = fs::read(&path).unwrap();
    fs::remove_file(&path).unwrap();
    fs::create_dir(&path).unwrap();
    let mut poller = PollFixture::start(fixture, Controls::default());
    let incoming = poller.request("PUT", b'f', 98, &[b'f'; 98]);
    assert!(poller.response(incoming).starts_with(b"HTTP/1.1 507 "));
    poller.until(|poller| poller.settled(196).is_ok());
    assert!(path.is_dir());
    assert_eq!(poller.fixture.server.io_failure_count, 1);
    for byte in b'b'..=b'd' {
        let name = (byte as char).to_string().repeat(64);
        assert_eq!(
            fs::read(poller.fixture.directory.0.join(name)).unwrap()[48..],
            [byte]
        );
    }
    fs::remove_dir(&path).unwrap();
    fs::write(&path, retained).unwrap();
    let incoming = poller.request("PUT", b'f', 98, &[b'f'; 98]);
    assert!(poller.response(incoming).starts_with(b"HTTP/1.1 201 "));
    let read = poller.request("GET", b'f', 0, b"");
    assert!(poller.response(read).ends_with(&[b'f'; 98]));
    poller.until(|poller| poller.settled(195).is_ok());
}
