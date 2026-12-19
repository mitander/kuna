//! Real-file observations at held read-open, verification and victim-unlink boundaries.

use super::*;

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_owned_read_keeps_open_fence_and_cancelled_verification_descriptor_until_application() {
    let mut fixture = Fixture::new(4096);
    let old_entry = fixture.put(b"old");
    let open_job = fixture.server.engine.prepare_read(key()).unwrap().unwrap();
    let reader = open_job.reader();
    let open_job = issue_job(&mut fixture.server.engine, open_job);

    let open_completion = open_job.open(|value| fixture.server.storage.open_value(value));
    fixture.assert_namespace_fenced();
    assert_eq!(fixture.server.engine.operations().available, 7);
    assert_eq!(fixture.server.engine.operations().buffers_available, 8);

    fixture
        .server
        .engine
        .finished(open_completion.receipt())
        .unwrap();
    fixture.assert_namespace_fenced();

    let read = fixture
        .server
        .engine
        .apply_read(open_completion, &mut [])
        .unwrap()
        .read;
    let original = read.file().unwrap().metadata().unwrap();
    let descriptor = DescriptorObservation::new(
        read.file().unwrap(),
        &fixture.directory.0.join("a".repeat(64)),
    );

    fixture.put(b"next");
    let named = fs::metadata(fixture.directory.0.join("a".repeat(64))).unwrap();
    assert_ne!(original.ino(), named.ino());
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);

    let verification_job = fixture.server.engine.prepare_verification(read).unwrap();
    let verification_job = issue_job(&mut fixture.server.engine, verification_job);
    let verification_completion = verification_job
        .read(|file, bytes, offset_bytes| files::read_at(file, bytes, offset_bytes));
    let verification_receipt = verification_completion.receipt();

    fixture.server.engine.cancel_read(reader).unwrap();
    fixture
        .server
        .engine
        .finished(verification_receipt)
        .unwrap();
    descriptor.assert_open();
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
        .apply_read(verification_completion, &mut [])
        .unwrap();
    let read = applied.read;
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);
    assert_eq!(fixture.server.engine.operations().available, 8);
    assert_eq!(applied.outcome.read_bytes(), 3);
    assert_eq!(applied.outcome.failure(), None);

    let close_job = fixture
        .server
        .engine
        .prepare_close(Closing::Read(read))
        .unwrap()
        .unwrap();
    let close_job = issue_job(&mut fixture.server.engine, close_job);
    let close_completion = close_job.close();
    descriptor.assert_closed();
    assert_eq!(
        fixture
            .server
            .engine
            .entry(old_entry)
            .unwrap()
            .reader_count(),
        1
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);
    assert_eq!(fixture.server.engine.operations().available, 7);

    fixture
        .server
        .engine
        .finished(close_completion.receipt())
        .unwrap();
    assert_eq!(
        fixture
            .server
            .engine
            .entry(old_entry)
            .unwrap()
            .reader_count(),
        1
    );
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 103);
    assert_eq!(fixture.server.engine.operations().available, 7);

    fixture.server.engine.apply_close(close_completion).unwrap();
    assert!(fixture.server.engine.entry(old_entry).is_none());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 52);
    assert_eq!(fixture.server.engine.operations().buffers_available, 8);
    assert!(
        !fixture
            .server
            .engine
            .finished(verification_receipt)
            .unwrap()
    );

    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_envelope_failures_preserve_classification_and_ownership_until_close_application() {
    use kuna_engine::{OpenResult, ReadFailure};

    for failure in [ReadFailure::Io, ReadFailure::Corrupt] {
        let mut fixture = Fixture::new(4096);
        let entry = fixture.put(b"old");
        let path = fixture.directory.0.join("a".repeat(64));
        if failure == ReadFailure::Corrupt {
            // Literal malformed bytes must not be repaired by the production envelope encoder.
            fs::write(&path, b"broken").unwrap();
        }
        let before = fs::read(&path).unwrap();
        let job = fixture.server.engine.prepare_read(key()).unwrap().unwrap();
        let job = issue_job(&mut fixture.server.engine, job);
        let fault = faults::install(Faults {
            should_fail_envelope_read: failure == ReadFailure::Io,
            ..Faults::default()
        });
        let mut descriptor = None;
        let completion = job.open(|value| {
            let result = fixture.server.storage.open_value(value);
            let OpenResult::Failed { file: Some(file), failure: observed } = &result else {
                panic!("an envelope failure must return the opened descriptor");
            };
            assert_eq!(*observed, failure);
            descriptor = Some(DescriptorObservation::new(file, &path));
            result
        });
        drop(fault);
        let descriptor = descriptor.unwrap();
        descriptor.assert_open();
        fixture.assert_namespace_fenced();
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap();
        descriptor.assert_open();
        assert_eq!(
            fixture.server.engine.entry(entry).unwrap().reader_count(),
            1
        );
        fixture.assert_charges(0, 51);

        let applied = fixture
            .server
            .engine
            .apply_read(completion, &mut [])
            .unwrap();
        assert_eq!(applied.outcome.failure(), Some(failure));
        assert_eq!(applied.outcome.read_bytes(), 0);
        let read = applied.read;
        assert!(!read.is_verified());
        descriptor.assert_open();
        assert_eq!(
            fixture.server.engine.entry(entry).unwrap().reader_count(),
            1
        );
        fixture.assert_charges(0, 51);

        // Replacing the name makes the old charge depend on this failed reader's closure.
        fixture.put(b"newer");
        assert_eq!(
            fixture.server.engine.entry(entry).unwrap().reader_count(),
            1
        );
        fixture.assert_charges(0, 104);
        let job = fixture
            .server
            .engine
            .prepare_close(Closing::Read(read))
            .unwrap()
            .unwrap();
        let job = issue_job(&mut fixture.server.engine, job);
        descriptor.assert_open();
        let completion = job.close();
        descriptor.assert_closed();
        assert_eq!(
            fixture.server.engine.entry(entry).unwrap().reader_count(),
            1
        );
        fixture.assert_charges(0, 104);
        fixture
            .server
            .engine
            .finished(completion.receipt())
            .unwrap();
        assert_eq!(
            fixture.server.engine.entry(entry).unwrap().reader_count(),
            1
        );
        fixture.assert_charges(0, 104);
        fixture.server.engine.apply_close(completion).unwrap();
        assert!(fixture.server.engine.entry(entry).is_none());
        fixture.assert_charges(0, 53);
        assert_eq!(fixture.server.engine.operations().available, 8);

        // The independent hard link retains the failed file's bytes, not its descriptor or pin.
        assert_eq!(
            fs::read(descriptor._inode.0.join("observed")).unwrap(),
            before
        );
    }
}

fn checksum_failure(fixture: &mut Fixture) -> kuna_engine::ReadCompletion<fs::File> {
    let path = fixture.directory.0.join("a".repeat(64));
    let read = fixture.open_read();
    fs::OpenOptions::new()
        .write(true)
        .open(&path)
        .unwrap()
        .write_all_at(b"bad", 48)
        .unwrap();
    let job = fixture.server.engine.prepare_verification(read).unwrap();
    fixture
        .execute_job(job, |job, _| {
            job.read(|file, bytes, offset| files::read_at(file, bytes, offset))
        })
        .unwrap()
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_corrupt_cleanup_waits_for_unapplied_rename() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let failure = checksum_failure(&mut fixture);
    let (upload, file) = fixture.written_upload(b"next");
    let job = fixture
        .server
        .engine
        .prepare_publication(upload, file)
        .unwrap();
    let renamed = fixture
        .execute_job(job, |job, storage| {
            job.publish(|file, entry, value| storage.try_publish(file, entry, value).unwrap())
        })
        .unwrap();
    let path = fixture.directory.0.join("a".repeat(64));
    assert_eq!(&fs::read(&path).unwrap()[48..], b"next");
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));

    let applied = fixture.server.engine.apply_read(failure, &mut []).unwrap();
    assert_eq!(
        applied.outcome.failure(),
        Some(ReadFailure::ChecksumMismatch)
    );
    fixture.finish_read(applied.read);
    fixture.cleanup_step().unwrap();
    assert_eq!(
        fixture.server.engine.entry(old).unwrap().state(),
        EntryState::Corrupt
    );
    fixture.assert_charges(52, 51);
    assert_eq!(&fs::read(&path).unwrap()[48..], b"next");

    drop(
        fixture
            .server
            .engine
            .apply_publication(renamed)
            .unwrap()
            .private,
    );
    fixture.cleanup_step().unwrap();
    assert!(fixture.server.engine.entry(old).is_none());
    fixture.assert_charges(0, 52);
    let read = fixture.open_read();
    let mut bytes = [0; 4];
    read.file().unwrap().read_exact_at(&mut bytes, 48).unwrap();
    assert_eq!(&bytes, b"next");
    fixture.finish_read(read);
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_delayed_corruption_result_cannot_unlink_replacement() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let completion = checksum_failure(&mut fixture);
    let replacement = fixture.put(b"new");
    let applied = fixture
        .server
        .engine
        .apply_read(completion, &mut [])
        .unwrap();
    assert_eq!(
        applied.outcome.failure(),
        Some(ReadFailure::ChecksumMismatch)
    );
    fixture.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.lookup(key()), Some(replacement));
    assert!(
        fixture
            .server
            .engine
            .prepare_corrupt_eviction(old)
            .unwrap()
            .is_none()
    );
    fixture.assert_charges(0, 102);
    fixture.finish_read(applied.read);
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 51);
    let read = fixture.open_read();
    let mut body = [0; 3];
    read.file().unwrap().read_exact_at(&mut body, 48).unwrap();
    assert_eq!(&body, b"new");
    fixture.finish_read(read);
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_corrupt_name_stays_charged_until_cleanup_succeeds() {
    let mut fixture = Fixture::new(4096);
    let entry = fixture.put(b"old");
    let path = fixture.directory.0.join("a".repeat(64));
    fs::write(&path, b"broken").unwrap();
    let read = fixture.open_read();
    let descriptor = DescriptorObservation::new(read.file().unwrap(), &path);
    fixture.cleanup_step().unwrap();
    descriptor.assert_open();
    assert_eq!(fixture.server.engine.lookup(key()), None);
    assert_eq!(fs::read(&path).unwrap(), b"broken");
    fixture.assert_charges(0, 51);
    fixture.finish_read(read);
    descriptor.assert_closed();

    let saved = path.with_extension("saved");
    fs::rename(&path, &saved).unwrap();
    fs::create_dir(&path).unwrap();
    fixture.cleanup_step().unwrap();
    assert!(path.is_dir());
    assert_eq!(
        fixture.server.engine.entry(entry).unwrap().state(),
        EntryState::Corrupt
    );
    fixture.assert_charges(0, 51);
    fs::remove_dir(&path).unwrap();
    fs::rename(&saved, &path).unwrap();

    // Drain starts at the tail of a sweep, with no pending job. The corrupt entry alone
    // must keep it running until the next sweep can retry the unlink.
    fixture.server.cleanup_cursor = entry.slot() + 1;
    fixture.server.cleanup_remaining = 1;
    fixture.server.drain(&mut fixture.connections);
    assert!(!path.try_exists().unwrap());
    fixture.assert_charges(0, 0);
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
        let owner = kuna_engine::inspection::NamespaceOwner::Eviction(job.id());
        let job = issue_job(&mut fixture.server.engine, job);

        let completion = job.evict(|key| fixture.server.storage.evict(key).is_ok());
        namespace::progress_other_key(&mut fixture, owner);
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
            fixture.server.engine.begin_upload(key(), 1),
            Err(Failure::Busy)
        );
        namespace::progress_other_key(&mut fixture, owner);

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
                .execute_job(job, |job, storage| {
                    job.evict(|key| storage.evict(key).is_ok())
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
fn native_operation_pressure_rejects_new_reads_and_defers_setup_and_cleanup() {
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
    fixture.begin_read(&mut connection);
    assert!(connection.buffer.starts_with(b"HTTP/1.1 503 "));
    assert_eq!(fixture.server.engine.readers().count(), 0);
    fixture.close_connection(&mut connection).unwrap();

    let (mut connection, _peer) = connected_pair();
    fixture.begin_upload(&mut connection, 1, b"x").unwrap();
    assert!(matches!(
        connection.request.as_ref().unwrap().phase,
        Phase::CreatingUpload(_)
    ));
    fixture.close_connection(&mut connection).unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 100);
    fixture.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 100);

    fixture.server.engine.rollback_setup(held_setup).unwrap();
    fixture.server.engine.cancel_upload(upload).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.cleanup_step().unwrap();
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 51);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_buffer_pressure_defers_verification_without_losing_pins() {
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
    fixture.begin_read(&mut connection);
    fixture
        .step_connection(&mut connection, PollFlags::empty())
        .unwrap();
    assert!(matches!(
        connection.request.as_ref().unwrap().phase,
        Phase::Verify(_)
    ));
    assert_eq!(fixture.server.engine.readers().count(), 2);
    fixture.close_connection(&mut connection).unwrap();
    assert_eq!(fixture.server.engine.readers().count(), 1);

    let read = fixture
        .server
        .engine
        .rollback_read(held_verification)
        .unwrap()
        .unwrap();
    fixture.finish_read(read);
    assert_eq!(fixture.server.engine.readers().count(), 0);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_get_closes_on_the_last_write_without_a_close_credit() {
    for body_bytes in [0, 65_543] {
        let mut fixture = Fixture::new(1024 * 1024);
        fixture.server.engine = Engine::new(
            fixture.server.engine.config(),
            Limits { operations_max: 1, buffers_max: 1 },
        )
        .unwrap();
        fixture.server.fixed_now_ms = Some(0);
        let body: Vec<_> = (0_u8..251).cycle().take(body_bytes).collect();
        let old = fixture.put(&body);
        let (mut connection, mut peer) = connected_pair();
        fixture.begin_read(&mut connection);
        let Phase::Verify(read) = &connection.request.as_ref().unwrap().phase else {
            panic!("expected a pinned read before verification");
        };
        let reader = read.reader();
        let descriptor = DescriptorObservation::new(
            read.file().unwrap(),
            &fixture.directory.0.join("a".repeat(64)),
        );
        fixture.put(b"new");
        fixture.connections[0] = connection;

        // Drain the socket between turns, including any short writes of the first body chunk.
        // Hold the only credit once the final buffer is ready, before the next writable event.
        let mut held_open = None;
        let mut received = Vec::new();
        peer.set_nonblocking(true).unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while let Some(request) = &fixture.connections[0].request {
            assert!(Instant::now() < deadline);
            if let Phase::Send(download) = &request.phase
                && download.read.streamed_bytes() == body_bytes as u64
            {
                assert!(
                    download.output.sent_bytes < download.output.used_bytes,
                    "a drained final buffer must not need another writable event"
                );
                if held_open.is_none() {
                    held_open = fixture
                        .server
                        .engine
                        .prepare_read::<fs::File>(key())
                        .unwrap();
                    assert_eq!(fixture.server.engine.operations().available, 0);
                }
            }
            poll_once(&mut fixture);
            if let Err(error) = peer.read_to_end(&mut received) {
                assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
            }
        }
        peer.set_nonblocking(false).unwrap();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        peer.read_to_end(&mut received).unwrap();
        let head =
            format!("HTTP/1.1 200 OK\r\nContent-Length: {body_bytes}\r\nConnection: close\r\n\r\n");
        assert_eq!(received, [head.as_bytes(), &body].concat());

        assert!(fixture.server.has_close_debt());
        descriptor.assert_open();
        assert_eq!(fixture.server.engine.reader(reader).unwrap().entry(), old);
        fixture.assert_charges(0, 51 + 48 + body_bytes as u64);

        // Returning the credit lets the driver schedule close. Execution alone cannot unpin.
        let open = held_open.expect("the final write must run without a free credit");
        assert!(fixture.server.engine.rollback_read(open).unwrap().is_none());
        fixture
            .server
            .progress_jobs(&mut fixture.connections)
            .unwrap();
        assert!(!fixture.server.has_close_debt());
        fixture.server.executor.execute_next();
        descriptor.assert_closed();
        assert_eq!(fixture.server.engine.operations().available, 0);
        assert_eq!(fixture.server.engine.reader(reader).unwrap().entry(), old);
        fixture.assert_charges(0, 51 + 48 + body_bytes as u64);

        fixture
            .server
            .progress_jobs(&mut fixture.connections)
            .unwrap();
        assert!(fixture.server.engine.reader(reader).is_none());
        assert!(fixture.server.engine.entry(old).is_none());
        assert_eq!(fixture.server.engine.operations().available, 1);
        fixture.assert_charges(0, 51);
    }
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
    fixture.begin_read(&mut connection);
    fixture
        .step_connection(&mut connection, PollFlags::empty())
        .unwrap();
    for _ in 0..16 {
        let Phase::Send(download) = &connection.request.as_ref().unwrap().phase else {
            panic!("verification must prepare a download");
        };
        if download.output.sent_bytes == download.output.used_bytes {
            break;
        }
        fixture
            .step_connection(&mut connection, PollFlags::OUT)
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
    assert_eq!(
        fixture
            .step_connection(&mut connection, PollFlags::OUT)
            .unwrap(),
        ConnectionAction::KeepOpen
    );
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
    fixture.close_connection(&mut connection).unwrap();
    let mut received = Vec::new();
    peer.read_to_end(&mut received).unwrap();
    assert_eq!(
        received,
        b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n"
    );
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 104);

    fixture.finish_read(read);
    assert!(fixture.server.engine.entry(old).is_none());
    assert_eq!(fixture.server.engine.inspect(0).stored_bytes, 53);
    assert_eq!(&fs::read(path).unwrap()[48..], b"newer");
    fixture.put(b"healthy");
}
