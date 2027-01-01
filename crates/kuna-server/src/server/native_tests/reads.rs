//! Real-file observations at held read-open, verification and victim-unlink boundaries.

use kuna_engine::ReadCompletion;

use super::*;

impl Fixture {
    fn with_one_buffer(disk_bytes_max: u64, operations_max: usize) -> Self {
        Self::with_limits(
            disk_bytes_max,
            TestDirectory::new(),
            Limits { operations_max, buffers_max: 1 },
        )
    }

    #[track_caller]
    fn assert_pinned(&self, entry: EntryId, readers: u32, stored_bytes: u64) {
        assert_eq!(
            self.server.engine.entry(entry).unwrap().reader_count(),
            readers
        );
        self.assert_charges(0, stored_bytes);
    }

    #[track_caller]
    fn apply_read(
        &mut self,
        completion: ReadCompletion<fs::File>,
        read_bytes: usize,
        failure: Option<ReadFailure>,
    ) -> PinnedRead<fs::File> {
        let applied = self.server.engine.apply_read(completion, &mut []).unwrap();
        assert_eq!(applied.outcome.read_bytes(), read_bytes);
        assert_eq!(applied.outcome.failure(), failure);
        applied.read
    }

    /// Check both sides of notification while the retired file's last close is unapplied.
    fn close_retired_read(
        &mut self,
        read: PinnedRead<fs::File>,
        descriptor: &DescriptorObservation,
        old: EntryId,
        stored_bytes: u64,
        replacement_bytes: u64,
    ) {
        let job = self
            .server
            .engine
            .prepare_close(Closing::Read(read))
            .unwrap()
            .unwrap();
        let job = issue_job(&mut self.server.engine, job);
        descriptor.assert_open();
        let completion = job.close();
        descriptor.assert_closed();
        self.assert_pinned(old, 1, stored_bytes);
        self.assert_credits(7, 8);

        self.notify(completion.receipt());
        self.assert_pinned(old, 1, stored_bytes);
        self.assert_credits(7, 8);

        self.server.engine.apply_close(completion).unwrap();
        assert!(self.server.engine.entry(old).is_none());
        self.assert_charges(0, replacement_bytes);
        self.assert_credits(8, 8);
    }
}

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
    fixture.assert_credits(7, 8);

    fixture.notify(open_completion.receipt());
    fixture.assert_namespace_fenced();

    let read = fixture.apply_read(open_completion, 0, None);
    let file = read.file().unwrap();
    let original = file.metadata().unwrap();
    let descriptor = DescriptorObservation::new(file, &fixture.visible_path());

    fixture.put(b"next");
    let named = fs::metadata(fixture.visible_path()).unwrap();
    assert_ne!(original.ino(), named.ino());
    descriptor.assert_open();
    fixture.assert_pinned(old_entry, 1, 103);

    let job = fixture.server.engine.prepare_verification(read).unwrap();
    let job = issue_job(&mut fixture.server.engine, job);
    let completion = job.read(|file, bytes, offset| files::read_at(file, bytes, offset));
    let receipt = completion.receipt();

    fixture.server.engine.cancel_read(reader).unwrap();
    fixture.notify(receipt);
    descriptor.assert_open();
    fixture.assert_pinned(old_entry, 1, 103);
    assert_eq!(fixture.server.engine.operations().buffers_available, 7);

    let read = fixture.apply_read(completion, 3, None);
    descriptor.assert_open();
    fixture.assert_pinned(old_entry, 1, 103);
    fixture.assert_credits(8, 8);

    fixture.close_retired_read(read, &descriptor, old_entry, 103, 52);
    assert!(!fixture.server.engine.finished(receipt).unwrap());

    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_envelope_failures_preserve_classification_and_ownership_until_close_application() {
    use kuna_engine::{OpenResult, ReadFailure};

    for failure in [ReadFailure::Io, ReadFailure::Corrupt] {
        let mut fixture = Fixture::new(4096);
        let entry = fixture.put(b"old");
        let path = fixture.visible_path();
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
        fixture.notify(completion.receipt());
        descriptor.assert_open();
        fixture.assert_pinned(entry, 1, 51);

        let read = fixture.apply_read(completion, 0, Some(failure));
        assert!(!read.is_verified());
        descriptor.assert_open();
        fixture.assert_pinned(entry, 1, 51);

        // Replacing the name makes the old charge depend on this failed reader's closure.
        fixture.put(b"newer");
        fixture.assert_pinned(entry, 1, 104);
        fixture.close_retired_read(read, &descriptor, entry, 104, 53);

        // The independent hard link retains the failed file's bytes, not its descriptor or pin.
        assert_eq!(
            fs::read(descriptor._inode.0.join("observed")).unwrap(),
            before
        );
    }
}

fn checksum_failure(fixture: &mut Fixture) -> ReadCompletion<fs::File> {
    let path = fixture.visible_path();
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
    let completion = checksum_failure(&mut fixture);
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
    let path = fixture.visible_path();
    assert_eq!(&fs::read(&path).unwrap()[48..], b"next");
    assert_eq!(fixture.server.engine.lookup(key()), Some(old));

    let read = fixture.apply_read(completion, 3, Some(ReadFailure::ChecksumMismatch));
    fixture.finish_read(read);
    fixture.cleanup_step().unwrap();
    assert_eq!(
        fixture.server.engine.entry(old).unwrap().state(),
        EntryState::Corrupt
    );
    fixture.assert_charges(52, 51);
    assert_eq!(&fs::read(&path).unwrap()[48..], b"next");

    assert!(fixture.server.engine.apply_publication(renamed).unwrap());
    fixture.cleanup_step().unwrap();
    assert!(fixture.server.engine.entry(old).is_none());
    fixture.assert_charges(0, 52);
    fixture.assert_read_body(b"next");
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_delayed_corruption_result_cannot_unlink_replacement() {
    let mut fixture = Fixture::new(4096);
    let old = fixture.put(b"old");
    let completion = checksum_failure(&mut fixture);
    let replacement = fixture.put(b"new");
    let read = fixture.apply_read(completion, 3, Some(ReadFailure::ChecksumMismatch));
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
    fixture.finish_read(read);
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 51);
    fixture.assert_read_body(b"new");
}

#[test]
#[ignore = "real files and idle polls: cargo xtask native"]
fn native_idle_cleanup_waits_for_credit_then_skips_a_pinned_corrupt_entry() {
    let mut fixture = Fixture::with_one_buffer(4096, 1);
    fixture.server.fixed_now_ms = Some(0);
    let old = fixture.put(b"old");
    fs::write(fixture.visible_path(), b"broken").unwrap();
    let read = fixture.open_read();
    assert_eq!(
        fixture.server.engine.entry(old).unwrap().state(),
        EntryState::Corrupt
    );

    let (upload, file) = fixture.written_upload_for(Key::Probe, b"next");
    drop(file);
    let garbage = fixture.server.engine.cancel_upload(upload).unwrap();
    assert!(old.slot() < garbage.slot());
    let path = fixture.private_path(garbage);

    // Hold the only credit across a poll. No worker can wake the driver for this unissued job.
    let pending = fixture.server.engine.begin_upload(Key::Probe, 1).unwrap();
    let setup = fixture
        .server
        .engine
        .prepare_setup::<fs::File>(pending)
        .unwrap();
    let idle = poll_once(&mut fixture);
    assert!(idle.timeout.tv_nsec > 0, "{idle:?}");
    assert_eq!(idle.ready, 0, "{idle:?}");
    assert!(path.is_file());
    fixture.assert_charges(49, 51 + 52);

    fixture.server.engine.rollback_setup(setup).unwrap();
    poll_once(&mut fixture);
    assert!(!path.try_exists().unwrap());
    assert_eq!(fs::read(fixture.visible_path()).unwrap(), b"broken");
    fixture.assert_charges(49, 51);
    assert_eq!(fixture.server.engine.entry(old).unwrap().reader_count(), 1);

    fixture.finish_read(read);
    fixture.server.engine.cancel_upload(pending).unwrap();
    fixture.server.fixed_now_ms = Some(100);
    poll_once(&mut fixture);
    poll_once(&mut fixture);
    fixture.assert_charges(0, 0);
}

#[test]
#[ignore = "real filesystem and descriptors: cargo xtask native"]
fn native_corrupt_name_stays_charged_until_cleanup_succeeds() {
    let mut fixture = Fixture::new(4096);
    let entry = fixture.put(b"old");
    let path = fixture.visible_path();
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
    fixture.server.cleanup_cursor = fixture.server.engine.config().entries_max - 1;
    assert!(entry.slot() < fixture.server.cleanup_cursor);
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
        let path = fixture.visible_path();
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
        fixture.assert_charges(0, 51);
        assert_eq!(fixture.server.engine.lookup(key()), Some(old_entry));
        assert_eq!(
            fixture.server.engine.prepare_read::<fs::File>(key()).err(),
            Some(OperationError::Core(Failure::Busy))
        );
        fixture.notify(completion.receipt());
        fixture.assert_charges(0, 51);
        assert_eq!(
            fixture.server.engine.begin_upload(key(), 1),
            Err(Failure::Busy)
        );
        namespace::progress_other_key(&mut fixture, owner);

        assert_eq!(
            fixture.server.engine.apply_eviction(completion).unwrap(),
            succeeds
        );
        fixture.assert_charges(0, if succeeds { 0 } else { 51 });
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
    let mut fixture = Fixture::with_one_buffer(4096, 1);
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
    fixture.assert_charges(49, 100);
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(49, 100);

    fixture.server.engine.rollback_setup(held_setup).unwrap();
    fixture.server.engine.cancel_upload(upload).unwrap();
    fixture.cleanup_step().unwrap();
    fixture.cleanup_step().unwrap();
    fixture.assert_charges(0, 51);
    fixture.put(b"healthy");
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_buffer_pressure_defers_verification_without_losing_pins() {
    let mut fixture = Fixture::with_one_buffer(4096, 2);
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
        let mut fixture = Fixture::with_one_buffer(1024 * 1024, 1);
        fixture.server.fixed_now_ms = Some(0);
        let body: Vec<_> = (0_u8..251).cycle().take(body_bytes).collect();
        let old = fixture.put(&body);
        let (mut connection, mut peer) = connected_pair();
        fixture.begin_read(&mut connection);
        let Phase::Verify(read) = &connection.request.as_ref().unwrap().phase else {
            panic!("expected a pinned read before verification");
        };
        let reader = read.reader();
        let descriptor = DescriptorObservation::new(read.file().unwrap(), &fixture.visible_path());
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
        assert_download(&received, &body);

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
fn native_stream_eof_counts_once_with_or_without_a_waiter_after_headers() {
    for disconnect in [false, true] {
        let mut fixture = Fixture::new(4096);
        let entry = fixture.put(b"old");
        let (mut connection, mut peer) = connected_pair();
        peer.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        fixture.begin_read(&mut connection);
        fixture
            .step_connection(&mut connection, PollFlags::empty())
            .unwrap();

        // Truncate only after verification. The stream can read a prefix but not the full body.
        fs::OpenOptions::new()
            .write(true)
            .open(fixture.visible_path())
            .unwrap()
            .set_len(49)
            .unwrap();
        let head = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n";
        for _ in 0..=head.len() {
            fixture
                .server
                .step_connection(&mut connection, PollFlags::OUT)
                .unwrap();
            if matches!(
                connection.request.as_ref().unwrap().phase,
                Phase::Pending { .. }
            ) {
                break;
            }
        }
        fixture.server.executor.execute_next();
        if disconnect {
            fixture.server.close_connection(&mut connection).unwrap();
        }
        fixture.assert_credits(7, 7);
        fixture.assert_pinned(entry, 1, 51);
        assert_eq!(fixture.server.io_failure_count, 0);
        fixture.progress_connection(&mut connection).unwrap();
        assert!(connection.request.is_none());
        assert_eq!(
            fixture.server.io_failure_count, 1,
            "disconnect={disconnect}"
        );
        assert_eq!(fixture.server.last_io_failure, Some("UnexpectedEof"));
        assert_eq!(fixture.server.engine.lookup(key()), None);
        fixture.assert_credits(7, 8);
        fixture.assert_pinned(entry, 1, 51);
        let mut reply = Vec::new();
        peer.read_to_end(&mut reply).unwrap();
        assert_eq!(reply, head);

        fixture.server.executor.execute_next();
        fixture.progress_connection(&mut connection).unwrap();
        fixture.assert_pinned(entry, 0, 51);
        fixture.cleanup_step().unwrap();
        fixture.server.executor.execute_next();
        fixture.progress_connection(&mut connection).unwrap();
        fixture.assert_charges(0, 0);
        fixture.assert_credits(8, 8);
        assert!(!fixture.visible_path().try_exists().unwrap());
        assert_eq!(fixture.server.io_failure_count, 1);
    }
}

#[test]
#[ignore = "real filesystem and sockets: cargo xtask native"]
fn native_stream_buffer_exhaustion_retains_file_and_retired_charge_until_close() {
    let mut fixture = Fixture::with_one_buffer(4096, 2);
    let old = fixture.put(b"old");
    let path = fixture.visible_path();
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
    fixture.assert_pinned(old, 2, 104);
    fixture.close_connection(&mut connection).unwrap();
    let mut received = Vec::new();
    peer.read_to_end(&mut received).unwrap();
    assert_eq!(
        received,
        b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n"
    );
    fixture.assert_pinned(old, 1, 104);

    fixture.finish_read(read);
    assert!(fixture.server.engine.entry(old).is_none());
    fixture.assert_charges(0, 53);
    assert_eq!(&fs::read(path).unwrap()[48..], b"newer");
    fixture.put(b"healthy");
}
