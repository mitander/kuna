//! Real-file observations at held read-open, verification and victim-unlink boundaries.

use std::os::fd::AsRawFd as _;

use super::*;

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

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_owned_read_keeps_open_fence_and_cancelled_verification_descriptor_until_application() {
    let mut fixture = Fixture::new(4096);
    let old_entry = fixture.put(b"old");
    let job = fixture.server.engine.prepare_read(key()).unwrap().unwrap();
    let reader = job.reader();
    let job = issue_job(&mut fixture.server.engine, job);

    let completion = job.open(|value| fixture.server.storage.open_value(value));
    assert_eq!(
        fixture.server.engine.begin_upload(Key::Probe, 1),
        Err(Failure::Busy)
    );
    assert_eq!(
        fixture.server.engine.prepare_eviction(4).err(),
        Some(OperationError::Core(Failure::Busy))
    );
    assert_eq!(fixture.server.engine.operations().available, 7);
    assert_eq!(fixture.server.engine.operations().buffers_available, 8);
    fixture
        .server
        .engine
        .finished(completion.receipt())
        .unwrap();
    assert_eq!(
        fixture.server.engine.prepare_read::<fs::File>(key()).err(),
        Some(OperationError::Core(Failure::Busy))
    );

    let read = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap()
        .read
        .unwrap();
    let descriptor_path = PathBuf::from(format!("/dev/fd/{}", read.file().unwrap().as_raw_fd()));
    let original = fs::metadata(&descriptor_path).unwrap();
    // Other native tests can reuse a closed descriptor number. An observer-owned link outside the
    // store keeps the original inode allocated, preventing a reused descriptor from matching it.
    let observer_directory = OwnedDirectory::new();
    fs::hard_link(
        fixture.directory.0.join("a".repeat(64)),
        observer_directory.0.join("original"),
    )
    .unwrap();

    fixture.put(b"next");
    let named = fs::metadata(fixture.directory.0.join("a".repeat(64))).unwrap();
    assert_ne!(original.ino(), named.ino());
    assert_eq!(
        fs::metadata(&descriptor_path).unwrap().ino(),
        original.ino()
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);

    let job = fixture.server.engine.prepare_verification(read).unwrap();
    let job = issue_job(&mut fixture.server.engine, job);
    let completion =
        job.read(|file, bytes, offset_bytes| files::read_at(file, bytes, offset_bytes));
    let receipt = completion.receipt();
    fixture.server.engine.cancel_read(reader).unwrap();
    fixture.server.engine.finished(receipt).unwrap();
    let held = fs::metadata(&descriptor_path).unwrap();
    assert_eq!((held.dev(), held.ino()), (original.dev(), original.ino()));
    assert_eq!(
        fixture
            .server
            .engine
            .entry(old_entry)
            .unwrap()
            .reader_count(),
        1
    );
    assert_eq!(fixture.server.engine.operations().buffers_available, 7);

    let applied = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap();
    assert!(applied.read.is_none());
    assert_eq!(applied.outcome.read_bytes(), 3);
    assert_eq!(applied.outcome.failure(), None);
    let remaining = fs::metadata(&descriptor_path)
        .ok()
        .map(|file| (file.dev(), file.ino()));
    assert_ne!(remaining, Some((original.dev(), original.ino())));
    assert!(fixture.server.engine.entry(old_entry).is_none());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 52);
    assert_eq!(fixture.server.engine.operations().buffers_available, 8);
    assert!(!fixture.server.engine.finished(receipt).unwrap());
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_owned_eviction_keeps_charge_and_fence_after_unlink_and_observed_failure() {
    for succeeds in [false, true] {
        let mut fixture = Fixture::new(4096);
        let old_entry = fixture.put(b"old");
        let path = fixture.directory.0.join("a".repeat(64));
        let preserved = fixture.directory.0.join("preserved-fixture");
        if !succeeds {
            fs::rename(&path, &preserved).unwrap();
            fs::create_dir(&path).unwrap();
        }
        let job = fixture.server.engine.prepare_eviction(4).unwrap().unwrap();
        let job = issue_job(&mut fixture.server.engine, job);

        let completion = job.evict(|value| fixture.server.storage.evict(value.key()).is_ok());
        assert_eq!(path.exists(), !succeeds);
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
        assert_eq!(fixture.server.engine.lookup(key()), Some(old_entry));
        assert_eq!(
            fixture.server.engine.prepare_read::<fs::File>(key()).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap();
        assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
        assert_eq!(
            fixture.server.engine.begin_upload(Key::Probe, 1),
            Err(Failure::Busy)
        );

        assert_eq!(
            fixture.server.engine.apply_eviction(completion).unwrap(),
            succeeds
        );
        assert_eq!(
            fixture.server.engine.inspect(0).stored_bytes,
            if succeeds { 0 } else { 51 }
        );
        if !succeeds {
            fs::remove_dir(&path).unwrap();
            fs::rename(&preserved, &path).unwrap();
            assert_eq!(fs::read(&path).unwrap()[48..], *b"old");

            let job = fixture.server.engine.prepare_eviction(4).unwrap().unwrap();
            let completion = fixture
                .server
                .execute_job(job, |job, storage| {
                    job.evict(|value| storage.evict(value.key()).is_ok())
                })
                .unwrap();
            assert!(fixture.server.engine.apply_eviction(completion).unwrap());
        }

        let mut recovered = Engine::new(fixture.server.engine.config(), Limits::default()).unwrap();
        fixture.server.storage.recover(&mut recovered).unwrap();
        assert_eq!(recovered.inspect(0).stored_bytes, 0);
        fixture.server.engine = recovered;
        fixture.put(b"healthy");
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_operation_pressure_rejects_requests_and_defers_cleanup() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 1, buffers_max: 1 },
    )
    .unwrap();
    fixture.put(b"old");
    let upload = fixture.server.engine.begin_upload(Key::Probe, 1).unwrap();
    let held_setup = fixture
        .server
        .engine
        .prepare_setup::<fs::File>(upload)
        .unwrap();

    let (mut connection, _peer) = connected_pair();
    fixture
        .server
        .begin_read(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
        )
        .unwrap();
    assert!(connection.buffer.starts_with(b"HTTP/1.1 503 "));
    assert_eq!(fixture.server.engine.readers().count(), 0);
    fixture.server.close_connection(&mut connection).unwrap();

    let (mut connection, _peer) = connected_pair();
    fixture
        .server
        .begin_upload(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
            1,
            b"x",
        )
        .unwrap();
    assert!(connection.buffer.starts_with(b"HTTP/1.1 507 "));
    fixture.server.close_connection(&mut connection).unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 100);
    fixture.server.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 100);

    fixture
        .server
        .engine
        .rollback_lifecycle(held_setup)
        .unwrap();
    fixture.server.engine.cancel_upload(upload).unwrap();
    fixture.server.cleanup_step().unwrap();
    fixture.server.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_buffer_pressure_rejects_verification_without_losing_pins() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 2, buffers_max: 1 },
    )
    .unwrap();
    fixture.put(b"old");
    let read = fixture.open_read();
    let held_verification = fixture.server.engine.prepare_verification(read).unwrap();

    let (mut connection, _peer) = connected_pair();
    fixture
        .server
        .begin_read(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
        )
        .unwrap();
    fixture
        .server
        .step_connection(
            &mut connection,
            PollFlags::empty(),
            &[None; CONNECTION_COUNT],
        )
        .unwrap();
    assert!(connection.buffer.starts_with(b"HTTP/1.1 503 "));
    assert_eq!(fixture.server.engine.readers().count(), 2);
    fixture.server.close_connection(&mut connection).unwrap();
    assert_eq!(fixture.server.engine.readers().count(), 1);

    let read = fixture
        .server
        .engine
        .rollback_read(held_verification)
        .unwrap()
        .unwrap();
    fixture.server.engine.close_read(read).unwrap();
    assert_eq!(fixture.server.engine.readers().count(), 0);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_stream_buffer_exhaustion_retains_file_and_retired_charge_until_close() {
    let mut fixture = Fixture::new(4096);
    fixture.server.engine = Engine::new(
        fixture.server.engine.config(),
        Limits { operations_max: 2, buffers_max: 1 },
    )
    .unwrap();
    let old = fixture.put(b"old");
    let path = fixture.directory.0.join("a".repeat(64));
    let old_metadata = fs::metadata(&path).unwrap();
    let (mut connection, mut peer) = connected_pair();
    peer.set_read_timeout(Some(std::time::Duration::from_secs(2)))
        .unwrap();
    fixture
        .server
        .begin_read(
            connection.request.as_mut().unwrap(),
            &mut connection.buffer,
            key(),
        )
        .unwrap();
    fixture
        .server
        .step_connection(
            &mut connection,
            PollFlags::empty(),
            &[None; CONNECTION_COUNT],
        )
        .unwrap();
    for _ in 0..16 {
        let Phase::Send(download) = &connection.request.as_ref().unwrap().phase else {
            panic!("verification must prepare a download");
        };
        if download.output.sent_bytes == download.output.used_bytes {
            break;
        }
        fixture
            .server
            .step_connection(&mut connection, PollFlags::OUT, &[None; CONNECTION_COUNT])
            .unwrap();
    }
    let Phase::Send(download) = &connection.request.as_ref().unwrap().phase else {
        panic!("headers must leave the download owned by the connection");
    };
    assert_eq!(download.output.sent_bytes, download.output.used_bytes);
    let reader = download.read.reader();

    // Exhaust the buffer only after verification and headers, before the first body chunk.
    let read = fixture.open_read();
    let held_verification = fixture.server.engine.prepare_verification(read).unwrap();
    assert!(matches!(
        fixture
            .server
            .step_connection(&mut connection, PollFlags::OUT, &[None; CONNECTION_COUNT],),
        Err(Error::Io)
    ));
    let Phase::Send(download) = &connection.request.as_ref().unwrap().phase else {
        panic!("stream preparation failure must restore the download owner");
    };
    assert_eq!(download.read.reader(), reader);
    assert_eq!(download.read.streamed_bytes(), 0);
    let file = download.read.file().unwrap();
    let metadata = file.metadata().unwrap();
    assert_eq!(
        (metadata.dev(), metadata.ino()),
        (old_metadata.dev(), old_metadata.ino())
    );
    let mut body = [0; 3];
    file.read_exact_at(&mut body, 48).unwrap();
    assert_eq!(&body, b"old");

    let read = fixture
        .server
        .engine
        .rollback_read(held_verification)
        .unwrap()
        .unwrap();
    fixture.put(b"newer");
    assert_eq!(
        fixture.server.engine.entry(old).unwrap().state(),
        EntryState::Retired
    );
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 2);
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 104);
    fixture.server.close_connection(&mut connection).unwrap();
    let mut received = Vec::new();
    peer.read_to_end(&mut received).unwrap();
    assert_eq!(
        received,
        b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n"
    );
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 104);

    fixture.server.engine.close_read(read).unwrap();
    assert!(fixture.server.engine.entry(old).is_none());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 53);
    assert_eq!(&fs::read(path).unwrap()[48..], b"newer");
    fixture.put(b"healthy");
}
